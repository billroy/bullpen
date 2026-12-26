"""Playwright regression: Add Worker dialog tab labels must not be clipped.

The worker-type tab strip grew to six tabs (AI, Shell, Service, Marker,
Notification, Value). In a fixed-width modal the single non-wrapping flex row
overflowed and clipped the longest label ("Notification"). The tab strip must
wrap instead of clipping, so every tab stays fully within the dialog.
"""

import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest


pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright  # noqa: E402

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


def test_worker_library_tabs_are_not_clipped_with_playwright():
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

                page.get_by_role("button", name="Workers").click()
                viewport = page.locator(".worker-grid-viewport")
                viewport.focus()
                viewport.press("Enter")
                page.get_by_role("button", name="Add Worker").click()

                tabs = page.locator(".worker-type-tabs")
                tabs.wait_for(state="visible")

                # The tab strip must not overflow horizontally: everything is
                # either on one row or wrapped, never clipped off the edge.
                overflow = tabs.evaluate(
                    "el => el.scrollWidth - el.clientWidth"
                )
                assert overflow <= 1, f"tab strip overflows horizontally by {overflow}px"

                # Every tab (notably the longest label, "Notification") must sit
                # fully inside the tab strip's content box.
                container_right = tabs.evaluate("el => el.getBoundingClientRect().right")
                for label in ["AI", "Shell", "Service", "Marker", "Notification", "Value"]:
                    tab = page.get_by_role("tab", name=label, exact=True)
                    box = tab.bounding_box()
                    assert box is not None, f"{label} tab has no layout box"
                    tab_right = box["x"] + box["width"]
                    assert tab_right <= container_right + 1, (
                        f"{label} tab is clipped: right={tab_right} "
                        f"exceeds strip right={container_right}"
                    )

                # The "Notification" label itself must render in full (no
                # text truncation inside its own button).
                notif_clip = page.get_by_role("tab", name="Notification", exact=True).evaluate(
                    "el => el.scrollWidth - el.clientWidth"
                )
                assert notif_clip <= 1, f"Notification label is truncated by {notif_clip}px"

                browser.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
