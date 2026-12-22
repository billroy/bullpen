"""Exercise the playground's real local models without external requests."""

from pathlib import Path
from urllib.parse import urlsplit

from server.worker_types import NOTIFICATION_PARADEE_VOICES

import pytest

playwright = pytest.importorskip("playwright.sync_api")
STATIC = Path(__file__).resolve().parents[1] / "static"


def test_paradee_comparison_offline():
    def serve(route):
        url = urlsplit(route.request.url)
        if url.hostname != "localhost":
            route.abort()
            return
        path = (STATIC / url.path.lstrip("/")).resolve()
        if not path.is_relative_to(STATIC) or not path.is_file():
            route.fulfill(status=404)
        else:
            route.fulfill(path=path)

    with playwright.sync_playwright() as runtime:
        try:
            browser = runtime.chromium.launch()
        except playwright.Error as error:
            if "Executable doesn't exist" in str(error):
                pytest.skip("Playwright Chromium is not installed")
            raise
        try:
            page = browser.new_page()
            page.route("**/*", serve)
            page.goto("http://localhost/tts-playground.html")
            assert set(page.evaluate("Paradee.voices.map(v => v.value)")) == NOTIFICATION_PARADEE_VOICES
            page.click("#compare")
            page.wait_for_selector("#compare:enabled")
            assert page.locator(".status.err").count() == 0
            assert page.locator("#extra-voice option").count() == 9
            for option in page.locator("#extra-voice option").all():
                page.select_option("#extra-voice", option.get_attribute("value"))
                page.click("#extra-gen")
                page.wait_for_selector("#extra-gen:enabled")
                assert "Generated" in page.inner_text("#extra-status")
                page.wait_for_function("document.querySelector('#extra-audio').duration > 0")
            for version in ("v3", "v4"):
                audio = page.locator(f"#{version}-audio")
                page.wait_for_function("a => a.duration > 0", arg=audio.element_handle())
                assert "Synthesis" in page.inner_text(f"#{version} .timings")
                page.click(f"#{version}-gen")
                page.wait_for_function("a => a.currentTime > 0", arg=audio.element_handle())
            assert page.locator("#v3-audio").evaluate("a => a.paused")
            page.click("#stop")
            assert page.locator("#v4-audio").evaluate("a => a.paused")
            page.select_option("#sample", index=3)
            assert page.locator("audio[src]").count() == 0
            assert page.input_value("#shared-text") == "PR #142 is ready for review."
            assert page.inner_text("#spoken-text") == "Pull request one hundred forty two is ready for review."
            # A literal hash-prefixed number used to disappear from the model input.
            plans = page.evaluate("""async () => {
                const heart = await Paradee.load(Paradee.voices.find(v => v.value === 'heart_v3'));
                return Promise.all(['PR #142', 'PR #999', 'Pull request one hundred forty two']
                    .map(async line => Array.from((await heart.plan(normalizeSpeechText(line)))[0].ids)));
            }""")
            assert plans[0] == plans[2]
            assert plans[0] != plans[1]
            page.click("#v3-gen")
            page.wait_for_function("document.querySelector('#v3-audio').duration > 1")
            page.fill("#shared-text", " ")
            assert page.is_disabled("#compare")
        finally:
            browser.close()
