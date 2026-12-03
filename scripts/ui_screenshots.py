#!/usr/bin/env python3
"""Save UI screenshots to docs/screenshots/ (Playwright, headless Chromium).

Starts its own server (temporary database, random admin token), creates a real
human sale, drives the Book page through queue -> held -> payment -> declined ->
confirmed with real API calls (other queue members are real API clients of the
same server), starts a real-trace replay for the Control Room shot, and captures
Trace Analysis, Compare and the Simulator Lab.

    python scripts/ui_screenshots.py
    python scripts/ui_screenshots.py --only book_no_sale,control_locked,help
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "screenshots"
PHONE = {"width": 390, "height": 844}
DESK = {"width": 1366, "height": 768}


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def call(base: str, path: str, body: dict | None = None, token: str | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Admin-Token"] = token
    req = Request(base + path, data=data, method="POST" if data is not None else "GET", headers=headers)
    return json.loads(urlopen(req, timeout=15).read())


ONLY: set[str] = set()   # --only a,b,c: write just these images (the flow still runs in full)
WROTE: list[str] = []


def shot(page, name: str, full_page: bool) -> None:
    """Scroll to the top first so the sticky header sits at the top of the capture."""
    if ONLY and name not in ONLY:
        return
    WROTE.append(name)
    page.evaluate("window.scrollTo(0, 0)")
    page.wait_for_timeout(250)
    page.screenshot(path=str(OUT / f"{name}.png"), full_page=full_page)


def main() -> int:
    if "--only" in sys.argv:
        ONLY.update(x for x in sys.argv[sys.argv.index("--only") + 1].split(",") if x)
    OUT.mkdir(parents=True, exist_ok=True)
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    token = secrets.token_urlsafe(16)
    env = dict(os.environ, BOOKING_ADMIN_TOKEN=token, BOOKING_DB=str(Path(tempfile.mkdtemp()) / "shots.db"))
    proc = subprocess.Popen([sys.executable, "-m", "server.live.run", "--host", "127.0.0.1", "--port", str(port)],
                            cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                urlopen(base + "/api/live/config", timeout=1)
                break
            except Exception:
                time.sleep(0.25)
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            phone = browser.new_context(viewport=PHONE, is_mobile=True, device_scale_factor=2)
            bp = phone.new_page()
            bp.goto(base + "/", wait_until="domcontentloaded")   # before any sale exists
            bp.locator("#no-sale").wait_for(state="visible", timeout=10000)
            bp.wait_for_timeout(500)
            shot(bp, "book_no_sale", True)
            desk = browser.new_context(viewport=DESK)            # fresh storage: no saved admin token
            dp = desk.new_page()
            dp.goto(base + "/control.html", wait_until="domcontentloaded")
            dp.locator("#token").wait_for(state="visible", timeout=10000)
            dp.wait_for_timeout(800)
            shot(dp, "control_locked", False)
            dp.goto(base + "/help.html", wait_until="domcontentloaded")
            dp.locator(".help-steps").wait_for(state="visible", timeout=10000)
            dp.wait_for_timeout(500)
            shot(dp, "help", False)

            sale = call(base, "/api/live/sales", {
                "name": "CSL559 live demo", "mode": "virtual_queue", "seats": 24, "gateways": 1, "pay_mean_s": 3.0,
                "pay_cv": 0.1, "hold_timeout_s": 90, "max_attempts": 3, "source": "human", "autostart": True}, token)
            sid = sale["sale_id"]
            # Three other people join first (real API clients): one holds the only gateway, two wait.
            others = [(f"u-other-{i}", call(base, f"/api/live/sales/{sid}/join",
                                            {"user_id": f"u-other-{i}", "tier": "A"})["ticket"]["ticket_id"]) for i in range(3)]

            bp.reload(wait_until="domcontentloaded")
            bp.locator("#join-btn").wait_for(state="visible", timeout=10000)
            bp.locator("#nick").fill("Prof G")
            bp.locator("#join-btn").click()
            bp.locator("#pos").wait_for(state="visible", timeout=10000)
            bp.wait_for_timeout(800)
            shot(bp, "book_queue", True)
            for uid, tid in others:                 # the others leave, so this user reaches the front
                call(base, f"/api/live/tickets/{tid}/abandon", {"user_id": uid})
            bp.locator("#pay-btn").wait_for(state="visible", timeout=10000)
            bp.wait_for_timeout(600)
            shot(bp, "book_held", True)
            bp.locator("details.disclosure summary").click()
            bp.locator("#failtoggle").check()
            bp.locator("#pay-btn").click()
            bp.wait_for_selector("#pay-btn .spinner", timeout=5000)
            shot(bp, "book_payment", True)
            bp.wait_for_selector(".alert.bad", timeout=15000)
            bp.wait_for_timeout(400)
            shot(bp, "book_declined", True)
            bp.locator("#pay-btn").click()
            bp.locator(".ticket .bid").wait_for(state="visible", timeout=15000)
            bp.wait_for_timeout(400)
            shot(bp, "book_confirmed", True)

            call(base, "/api/live/replay", {"source": "peak_day", "mode": "virtual_queue", "compress_s": 120}, token)
            for _ in range(120):                    # the replay creates its own sale and makes it current
                if call(base, "/api/live/current").get("sale_id") not in (None, sid):
                    break
                time.sleep(0.5)
            else:
                raise SystemExit("replay did not start (see data/live/replay_last.log)")
            time.sleep(25)
            dp.goto(base + "/control.html", wait_until="domcontentloaded")
            dp.locator("#token").fill(token)
            dp.locator("#token-btn").click()
            dp.wait_for_function("document.querySelectorAll('#consistency .inv').length >= 10", timeout=10000)
            dp.wait_for_timeout(2500)
            shot(dp, "control_room_during_replay", False)
            cur = call(base, "/api/live/current")
            dp.goto(base + f"/analysis.html?sale={cur['sale_id']}", wait_until="domcontentloaded")
            dp.wait_for_function("document.querySelectorAll('#audit .inv').length >= 10", timeout=15000)
            dp.wait_for_timeout(1500)
            shot(dp, "trace_analysis", False)
            dp.goto(base + "/compare.html", wait_until="domcontentloaded")
            dp.wait_for_selector("#regimes table", timeout=10000)
            dp.wait_for_timeout(1200)
            shot(dp, "compare", False)
            dp.goto(base + "/lab.html", wait_until="domcontentloaded")
            dp.wait_for_selector("#overview-headline-content .card", timeout=15000)
            dp.wait_for_timeout(1200)
            shot(dp, "lab", False)
            browser.close()
        for name in WROTE:
            f = OUT / f"{name}.png"
            print(f"wrote {f.relative_to(ROOT).as_posix()} ({f.stat().st_size} bytes)")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
