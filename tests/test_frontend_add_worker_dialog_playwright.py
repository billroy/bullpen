"""Browser regression for Add Worker entry points, dismissal, and Shell presets."""

import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest


pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect, sync_playwright  # noqa: E402

_BROWSER_CACHE = Path("/Users/bill/Library/Caches/ms-playwright")
if _BROWSER_CACHE.exists() and not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(_BROWSER_CACHE)


def _free_port():
    while True:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", 0))
            except PermissionError:
                pytest.skip("local port binding is not permitted in this sandbox")
            port = sock.getsockname()[1]
        if port != 5050:
            return port


def _wait_for_server(url, timeout=10.0):
    import urllib.request

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=0.5) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.05)
    raise RuntimeError(f"server did not start: {url}")


def _start_server(workspace, port):
    env = os.environ.copy()
    env["HOME"] = os.path.join(workspace, "home")
    os.makedirs(env["HOME"], exist_ok=True)
    return subprocess.Popen(
        [
            sys.executable,
            "bullpen.py",
            "--workspace",
            workspace,
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--no-browser",
        ],
        cwd=os.path.dirname(os.path.dirname(__file__)),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def test_add_worker_dialog_with_playwright():
    with tempfile.TemporaryDirectory(prefix="bullpen_wlib_pw_") as workspace:
        port = _free_port()
        proc = _start_server(workspace, port)
        try:
            base_url = f"http://127.0.0.1:{port}"
            _wait_for_server(base_url)

            with sync_playwright() as p:
                try:
                    browser = p.chromium.launch()
                except Exception as exc:
                    if "Executable doesn't exist" in str(exc):
                        pytest.skip("Playwright browser binaries are not installed")
                    raise
                page = browser.new_page()
                page.goto(base_url)

                page.get_by_role("button", name="Tickets", exact=True).click()
                roster_header = page.locator(".left-pane .section-header").filter(
                    has=page.get_by_role("heading", name="Workers", exact=True)
                )
                add_from_sidebar = roster_header.get_by_role("button", name="Add a Worker", exact=True)
                roster = page.locator(".worker-roster")
                toolbar = page.locator("#worker-tab-toolbar-slot")
                add_from_toolbar = toolbar.get_by_role("button", name="Add a Worker", exact=True)
                viewport = page.locator(".worker-grid-viewport")

                def open_add_worker():
                    viewport.focus()
                    viewport.press("Enter")
                    page.get_by_role("button", name="Add Worker", exact=True).click()

                expect(roster.get_by_text("No workers configured")).to_be_visible()
                expect(viewport).to_have_count(0)
                add_from_sidebar.click()
                expect(viewport).to_be_visible()
                dialog = page.get_by_role("dialog", name="Add Worker")
                expect(dialog.get_by_text("Destination A1", exact=True)).to_be_visible()
                expect(dialog).to_have_accessible_description("Destination A1")
                worker_type = dialog.get_by_label("Worker type")
                start_from = dialog.get_by_label("Start from")
                add_button = dialog.get_by_role("button", name="Add", exact=True)
                expect(worker_type).to_be_focused()
                expect(worker_type).to_have_value("ai")
                expect(worker_type.locator("option")).to_have_text(
                    ["AI", "Shell", "Service", "Marker", "Notification", "Value"]
                )
                expect(start_from).to_have_count(0)

                worker_type.press("Shift+Tab")
                expect(add_button).to_be_focused()
                add_button.press("Tab")
                expect(worker_type).to_be_focused()

                worker_type.select_option("shell")
                expect(start_from).to_have_value("")
                start_from.select_option("tag-router")
                expect(dialog.get_by_text("Pass bug tickets", exact=False)).to_be_visible()
                dialog.get_by_role("button", name="Cancel").click()
                expect(dialog).to_be_hidden()
                expect(viewport).to_be_focused()
                expect(page.locator(".worker-card")).to_have_count(0)

                viewport.press("ArrowRight")
                open_add_worker()
                expect(dialog.get_by_text("Destination B1", exact=True)).to_be_visible()
                expect(worker_type).to_have_value("ai")
                worker_type.press("Escape")
                expect(dialog).to_be_hidden()
                expect(viewport).to_be_focused()

                viewport.dispatch_event("wheel", {"deltaX": 3000, "deltaY": 3000})
                expect(viewport).not_to_have_attribute("aria-label", "Worker grid at column 0, row 0")
                add_from_toolbar.click()
                expect(viewport).to_have_attribute("aria-label", "Worker grid at column 0, row 0")
                expect(dialog.get_by_text("Destination A1", exact=True)).to_be_visible()
                worker_type.select_option("shell")
                expect(start_from).to_have_value("")
                start_from.select_option("tag-router")
                add_button.click()
                expect(dialog).to_be_hidden()
                config = page.locator(".modal.modal-wide")
                expect(config.get_by_role("textbox", name="Name", exact=True)).to_have_value("Tag router")
                expect(config.get_by_placeholder("python3 scripts/check_ticket.py")).to_have_value(
                    "python3 -c 'import json,sys; t=json.load(sys.stdin); "
                    "sys.exit(0 if \"bug\" in t.get(\"tags\", []) else 78)'"
                )
                expect(viewport.get_by_label("Worker Tag router at column 0, row 0", exact=True)).to_be_visible()
                expect(roster.get_by_text("Tag router", exact=True)).to_be_visible()
                config.get_by_role("button", name="Cancel", exact=True).click()

                add_from_sidebar.click()
                expect(dialog.get_by_text("Destination B1", exact=True)).to_be_visible()
                dialog.get_by_role("button", name="Cancel", exact=True).click()

                add_from_toolbar.click()
                expect(dialog.get_by_text("Destination B1", exact=True)).to_be_visible()
                expect(worker_type).to_have_value("ai")
                worker_type.select_option("marker")
                add_button.click()
                expect(config.get_by_role("textbox", name="Name", exact=True)).to_have_value("Marker")
                expect(viewport.get_by_label("Worker Marker at column 1, row 0", exact=True)).to_be_visible()
                expect(viewport.get_by_label("Worker Tag router at column 0, row 0", exact=True)).to_be_visible()

                browser.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
