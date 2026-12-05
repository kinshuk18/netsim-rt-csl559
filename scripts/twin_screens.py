#!/usr/bin/env python3
"""Save BookSim Twin screenshots to docs/screens/ (Playwright, headless Chromium).

Starts its own server (temporary database, random admin token, one worker) and captures:
  stage_running.png    Twin Stage, our design, real peak day 4x, speed 4
  node_overloaded.png  Twin Stage, naive design, real peak day 4x: app-1 Overloaded, inspector open
  phone_failure.png    the phone page (390 px) after a ticket failed in the naive run
  ab_race.png          the A/B race page after both twins finished (naive vs our design, 4x)
and the report figure report/figures/twin_stage.png (the stage canvas of node_overloaded).
Demand is the real trace; the infrastructure and latencies on screen are modelled.

    .venv/bin/python scripts/twin_screens.py
"""
from __future__ import annotations

import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "screens"
FIG = ROOT / "report" / "figures" / "twin_stage.png"
PHONE = {"width": 390, "height": 844}
DESK = {"width": 1366, "height": 768}


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_stage(pg, base: str, token: str, preset: str, surge: str) -> None:
    pg.goto(base + "/twin.html", wait_until="domcontentloaded")
    pg.evaluate("t => localStorage.setItem('rtbs_admin', t)", token)
    pg.reload(wait_until="domcontentloaded")
    pg.locator("#tw-start:not([disabled])").wait_for(timeout=10000)
    pg.select_option("#tw-preset", preset)
    pg.select_option("#tw-trace", "peak_day")
    pg.select_option("#tw-surge", surge)
    pg.locator("#tw-speed button[data-speed='4']").click()
    pg.locator("#tw-start").click()
    pg.wait_for_function("() => Number(document.querySelector('.tw-dotcount').dataset.dots || 0) > 0", timeout=20000)


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    token = secrets.token_urlsafe(16)
    env = dict(os.environ, BOOKING_ADMIN_TOKEN=token, BOOKING_DB=str(Path(tempfile.mkdtemp()) / "screens.db"))
    srv = subprocess.Popen([sys.executable, "-m", "uvicorn", "server.main:app", "--host", "127.0.0.1",
                            "--port", str(port), "--workers", "1", "--log-level", "warning"],
                           cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                if urlopen(base + "/api/health", timeout=1).status == 200:
                    break
            except Exception:
                time.sleep(0.2)
        with sync_playwright() as p:
            br = p.chromium.launch(headless=True)
            desk = br.new_context(viewport=DESK)
            st = desk.new_page()

            # 1. our design running
            start_stage(st, base, token, "ours", "4")
            st.wait_for_timeout(9000)
            st.screenshot(path=str(OUT / "stage_running.png"))
            print("saved docs/screens/stage_running.png")

            # 2. naive design: a node overloaded, inspector open; phones join meanwhile
            start_stage(st, base, token, "naive", "4")
            st.wait_for_function("() => [...document.querySelectorAll('.tw-node')]"
                                 ".some(n => /Overloaded/.test(n.textContent))", timeout=30000)
            ph = br.new_context(viewport=PHONE, is_mobile=True).new_page()
            final = None
            for _ in range(4):
                ph.goto(base + "/twin-join.html", wait_until="domcontentloaded")
                ph.locator("#tj-join:not([disabled])").wait_for(timeout=10000)
                ph.locator("#tj-join").click()
                ph.locator("#tj-final .alert").wait_for(state="visible", timeout=90000)
                final = ph.locator("#tj-head").inner_text()
                if "failed" in final:
                    break
                ph.wait_for_timeout(11000)          # join token bucket: one join per 10 s after the burst
            ph.wait_for_timeout(400)
            ph.screenshot(path=str(OUT / "phone_failure.png"), full_page=True)
            print(f"saved docs/screens/phone_failure.png ({final})")
            st.wait_for_function("() => [...document.querySelectorAll('.tw-node')]"
                                 ".some(n => /Overloaded/.test(n.textContent))", timeout=30000)
            st.locator("#tw-stage").screenshot(path=str(FIG))
            card = st.locator(".tw-node", has_text="Overloaded").first
            card.click()
            st.wait_for_timeout(1200)
            st.screenshot(path=str(OUT / "node_overloaded.png"))
            print("saved report/figures/twin_stage.png and docs/screens/node_overloaded.png")
            st.locator("#tw-pause").click()

            # 3. A/B race (sandbox runs, speed 8), until both finished
            rp = desk.new_page()
            rp.goto(base + "/twin-race.html", wait_until="domcontentloaded")
            rp.select_option("#race-surge", "4")
            rp.locator("#race-start").click()
            rp.wait_for_function("() => document.getElementById('race-verdict').textContent.length > 0", timeout=180000)
            rp.wait_for_timeout(600)
            rp.screenshot(path=str(OUT / "ab_race.png"), full_page=True)
            print("saved docs/screens/ab_race.png")
            br.close()
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=8)
        except subprocess.TimeoutExpired:
            srv.kill()
    return 0


if __name__ == "__main__":
    sys.exit(main())
