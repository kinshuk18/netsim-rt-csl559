#!/usr/bin/env python3
"""BookSim UI Smoke Test using Playwright."""
import json
import os
import socket
import subprocess
import sys
import time
from urllib.request import urlopen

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

    server_proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "server.main:app", "--host", "127.0.0.1", "--port", str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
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
            page.goto(base_url, wait_until="networkidle")
            page.wait_for_timeout(600)
            banner_text = page.locator("#booking-disclaimer-banner").inner_text()
            if "Hotel Booking Demand" not in banner_text or "BookSim" not in page.title():
                print("FAIL: Missing BookSim title or persistent banner")
                return 1
            print("PASS: Initial load (BookSim title and persistent banner verified)")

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

            # Check 5: Console / page errors (allow only 503 status error if dataset is absent)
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
