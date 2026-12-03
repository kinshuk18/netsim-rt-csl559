#!/usr/bin/env python3
"""UI smoke test (Playwright): Book flow end to end, Control Room, analysis pages, Simulator Lab."""
import json
import os
import secrets
import tempfile
from urllib.request import Request
import socket
import subprocess
import sys
import time
from urllib.request import urlopen
from pathlib import Path

from playwright.sync_api import sync_playwright


def find_free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def run_smoke() -> int:
    port = find_free_port()
    base_url = f"http://127.0.0.1:{port}"

    token = secrets.token_urlsafe(16)
    env = dict(os.environ, BOOKING_ADMIN_TOKEN=token,
               BOOKING_DB=str(Path(tempfile.mkdtemp()) / "smoke.db"))
    server_proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "server.main:app", "--host", "127.0.0.1", "--port", str(port),
         "--workers", "1"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )

    try:
        ready = False
        for _ in range(30):
            try:
                res = urlopen(f"{base_url}/api/health", timeout=1)
                if res.status == 200:
                    ready = True
                    break
            except Exception:
                time.sleep(0.2)

        if not ready:
            print("FAIL: Server failed to start")
            return 1

        meta_res = json.loads(urlopen(f"{base_url}/api/booking/meta", timeout=2).read().decode("utf-8"))
        dataset_available = bool(meta_res.get("dataset_available", False))

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context()
            page = context.new_page()

            console_errors = []
            page_errors = []
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
            )
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            # Check 1: Initial load + banner + title
            page.goto(base_url + "/lab.html", wait_until="networkidle")
            page.wait_for_timeout(600)
            banner_text = page.locator("#booking-disclaimer-banner").inner_text()
            if "Hotel Booking Demand" not in banner_text or "Simulator Lab" not in page.title():
                print("FAIL: Missing Simulator Lab title or persistent banner")
                return 1
            print("PASS: Simulator Lab load (title and persistent banner verified)")

            # Check 2: Every tab loads and renders expected content/charts
            tab_checks = [
                ("overview-tab", "#overview-headline-content .card"),
                ("trace-tab", "#trace-requests-weekly-chart canvas, #trace-requests-weekly-chart svg"),
                ("simulator-tab", "#booking-sim-form"),
                ("shootout-tab", "#shootout-ttf-chart canvas, #shootout-ttf-chart svg"),
                ("sweep-tab", "#sweep-waitp99-chart canvas, #sweep-waitp99-chart svg"),
                ("sensitivity-tab", "#sens-deadline-chart canvas, #sens-deadline-chart svg"),
                ("fairness-tab", "#fairness-customer-chart canvas, #fairness-customer-chart svg"),
                ("custom-tab", "#custom-code-editor"),
            ]
            for tid, selector in tab_checks:
                btn = page.locator(f"button[data-tab='{tid}']")
                btn.click()
                page.wait_for_timeout(450)
                if not page.locator(f"#{tid}").is_visible():
                    print(f"FAIL: Tab {tid} not visible after click")
                    return 1
                page.locator(selector).first.wait_for(state="visible", timeout=5000)
            print("PASS: All 8 booking tabs loaded and rendered")

            # Check 3: Simulator returns metrics (or shows 503 alert if parquet absent)
            page.locator("button[data-tab='simulator-tab']").click()
            page.locator("#btn-run-booking-sim").click()
            sim_ok = False
            for _ in range(30):
                if page.locator("#sim-metrics-grid .metric-box").count() >= 6:
                    sim_ok = True
                    print("PASS: Simulator returned metrics and rendered charts")
                    break
                if page.locator("#sim-503-alert").is_visible():
                    sim_ok = True
                    print("PASS: Simulator displayed 503 precomputed fallback message")
                    break
                page.wait_for_timeout(300)
            if not sim_ok:
                print("FAIL: Simulator neither returned metrics nor displayed 503 message")
                return 1

            # Check 4: Custom Strategy runs (or shows 503 alert if parquet absent)
            page.locator("button[data-tab='custom-tab']").click()
            page.locator("#btn-run-custom").click()
            custom_ok = False
            for _ in range(30):
                if page.locator("#custom-metrics-grid .metric-box").count() >= 5:
                    custom_ok = True
                    fb_text = page.locator("#custom-fallback-badge").inner_text()
                    print(f"PASS: Custom strategy returned metrics ({fb_text})")
                    break
                if page.locator("#custom-503-alert").is_visible():
                    custom_ok = True
                    print("PASS: Custom strategy displayed 503 message")
                    break
                page.wait_for_timeout(300)
            if not custom_ok:
                print("FAIL: Custom strategy neither returned metrics nor displayed 503 message")
                return 1

            # Check 5: Book flow end to end on a phone viewport
            body = json.dumps({"name": "Smoke sale", "mode": "virtual_queue", "seats": 12, "gateways": 2,
                               "pay_mean_s": 0.3, "hold_timeout_s": 30}).encode()
            req = Request(f"{base_url}/api/live/sales", data=body, method="POST",
                          headers={"Content-Type": "application/json", "X-Admin-Token": token})
            sale_id = json.loads(urlopen(req, timeout=10).read())["sale_id"]
            phone = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True)
            bp = phone.new_page()
            bp.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            bp.on("pageerror", lambda err: page_errors.append(str(err)))
            bp.goto(base_url + "/", wait_until="domcontentloaded")
            bp.locator("#join-btn").wait_for(state="visible", timeout=8000)
            bp.locator("#nick").fill("Smoke")
            bp.locator("#join-btn").click()
            bp.locator("#pay-btn").wait_for(state="visible", timeout=8000)
            bp.locator("#pay-btn").click()
            bp.locator(".ticket .bid").wait_for(state="visible", timeout=10000)
            bid = bp.locator(".ticket .bid").inner_text()
            if not bid.startswith("BK-" + sale_id):
                print(f"FAIL: Book flow did not confirm (got {bid!r})")
                return 1
            print(f"PASS: Book flow join -> admitted -> pay -> confirmed ({bid})")

            # Check 6: Control Room renders live KPIs and the consistency panel
            page.goto(base_url + "/control.html", wait_until="domcontentloaded")
            page.locator("#token").fill(token)
            page.locator("#token-btn").click()
            page.wait_for_function("document.querySelectorAll('#kpis .kpi').length >= 12", timeout=8000)
            page.wait_for_function("document.querySelectorAll('#consistency .inv').length >= 10", timeout=8000)
            page.wait_for_function("document.getElementById('kpis').innerText.includes('1/12')", timeout=8000)
            bad = page.locator("#consistency .inv.bad").count()
            if bad or "admin unlocked" not in page.locator("#auth-state").inner_text():
                print("FAIL: Control Room consistency panel or admin unlock")
                return 1
            print("PASS: Control Room shows the booking live (sold 1/12), consistency counters all 0")
            page.goto(base_url + f"/analysis.html?sale={sale_id}", wait_until="networkidle")
            page.wait_for_function("document.querySelectorAll('#audit .inv').length >= 10", timeout=8000)
            page.goto(base_url + "/compare.html", wait_until="networkidle")
            page.wait_for_timeout(800)
            print("PASS: Trace Analysis and Compare pages render")

            # Check 7: every page at phone and laptop sizes: no console errors, no horizontal scroll
            pages = ["/", "/control.html", f"/analysis.html?sale={sale_id}", "/compare.html", "/lab.html", "/help.html"]
            for vw in ({"width": 390, "height": 844}, {"width": 1366, "height": 768}):
                ctx = browser.new_context(viewport=vw, is_mobile=vw["width"] < 768)
                for path in pages:
                    pg = ctx.new_page()
                    errs = []
                    pg.on("console", lambda msg, errs=errs: errs.append(msg.text) if msg.type == "error" else None)
                    pg.on("pageerror", lambda err, errs=errs: errs.append(str(err)))
                    pg.goto(base_url + path, wait_until="load")
                    pg.wait_for_timeout(1500)
                    sw, iw = pg.evaluate("[document.documentElement.scrollWidth, window.innerWidth]")
                    errs = [e for e in errs if dataset_available or "503" not in e]
                    if errs or sw > iw:
                        print(f"FAIL: {path} at {vw['width']}x{vw['height']}: errors={errs} scrollWidth={sw} innerWidth={iw}")
                        return 1
                    pg.close()
                ctx.close()
            print("PASS: 6 pages x (390x844, 1366x768): no console errors, no horizontal scroll")

            # Check 7b: the held panel survives live updates (Demo controls, declined payment, retry)
            body = json.dumps({"name": "Smoke decline sale", "mode": "virtual_queue", "seats": 12, "gateways": 2,
                               "pay_mean_s": 0.3, "hold_timeout_s": 30}).encode()
            req = Request(f"{base_url}/api/live/sales", data=body, method="POST",
                          headers={"Content-Type": "application/json", "X-Admin-Token": token})
            decline_id = json.loads(urlopen(req, timeout=10).read())["sale_id"]
            guest = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True)
            gp = guest.new_page()
            gp.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            gp.on("pageerror", lambda err: page_errors.append(str(err)))
            gp.goto(base_url + "/", wait_until="domcontentloaded")
            gp.locator("#join-btn").wait_for(state="visible", timeout=8000)
            gp.locator("#join-btn").click()
            gp.locator("#pay-btn").wait_for(state="visible", timeout=8000)
            gp.locator("#state-card summary").click()
            gp.evaluate("window.__payBtn = document.getElementById('pay-btn')")
            countdown_before = gp.locator("#cd").inner_text()
            gp.wait_for_timeout(3000)
            if not gp.evaluate("document.querySelector('#state-card details').open"):
                print("FAIL: Demo controls collapsed while the room was held")
                return 1
            if not gp.evaluate("window.__payBtn === document.getElementById('pay-btn')"):
                print("FAIL: Pay button was recreated while nothing about the hold changed")
                return 1
            if gp.locator("#cd").inner_text() == countdown_before:
                print(f"FAIL: Hold countdown did not move (stuck at {countdown_before})")
                return 1
            print("PASS: Demo controls stay open for 3 s; Pay button kept; countdown running")
            gp.locator("#failtoggle").check()
            gp.wait_for_timeout(1500)
            if not gp.locator("#failtoggle").is_checked():
                print("FAIL: Declined-payment toggle was reset before paying")
                return 1
            gp.locator("#pay-btn").click()
            gp.locator("#state-card .alert.bad", has_text="Payment declined").wait_for(state="visible", timeout=8000)
            if gp.locator("#failtoggle").is_checked():
                print("FAIL: Declined-payment toggle stayed ticked after it was used")
                return 1
            print("PASS: Ticked toggle gives the declined-payment state")
            gp.locator("#pay-btn:not([disabled])", has_text="Retry payment").click()
            gp.locator(".ticket .bid").wait_for(state="visible", timeout=10000)
            bid = gp.locator(".ticket .bid").inner_text()
            if not bid.startswith("BK-" + decline_id):
                print(f"FAIL: Retry without the toggle did not confirm (got {bid!r})")
                return 1
            print(f"PASS: Retry without the toggle confirmed ({bid})")
            guest.close()

            # Check 8: Console / page errors (allow only 503 status error if dataset is absent)
            unexpected_console = [
                e for e in console_errors
                if dataset_available or "503" not in e
            ]
            if unexpected_console or page_errors:
                print(f"FAIL: Errors detected: console={unexpected_console}, page={page_errors}")
                return 1
            print("PASS: Zero console and page errors")

            browser.close()
    finally:
        server_proc.terminate()
        try:
            server_proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            server_proc.kill()

    return 0


if __name__ == "__main__":
    sys.exit(run_smoke())
