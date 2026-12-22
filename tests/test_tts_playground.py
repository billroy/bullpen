"""Exercise the playground's real local models without external requests."""

from pathlib import Path
from urllib.parse import urlsplit

from server.worker_types import NOTIFICATION_PARADEE_VOICES

import pytest

playwright = pytest.importorskip("playwright.sync_api")
STATIC = Path(__file__).resolve().parents[1] / "static"


@pytest.mark.parametrize("engine", ["chromium", "webkit", "firefox"])
def test_paradee_comparison_offline(engine):
    external = []
    offline = False

    def serve(route):
        url = urlsplit(route.request.url)
        if url.hostname != "localhost":
            external.append(route.request.url)
            route.abort()
            return
        if offline:
            route.abort()
            return
        path = (STATIC / url.path.lstrip("/")).resolve()
        if not path.is_relative_to(STATIC) or not path.is_file():
            route.fulfill(status=404)
        else:
            route.fulfill(path=path)

    with playwright.sync_playwright() as runtime:
        try:
            browser = getattr(runtime, engine).launch(timeout=15000)
        except playwright.Error as error:
            if "Executable doesn't exist" in str(error):
                pytest.skip(f"Playwright {engine} is not installed")
            if engine == "firefox" and "sandbox_extension_issue_file_to_process failed" in str(error):
                pytest.skip("Firefox could not start its macOS sandboxed child process")
            raise
        try:
            page = browser.new_page()
            page.set_default_timeout(10000)
            page.route("http://**/*", serve)
            page.route("https://**/*", serve)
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
            assert not external

            # Load through the worker, then disconnect from Bullpen as well.
            page.add_script_tag(url="/notification-worker.js")
            page.evaluate("NotificationWorkers.loadParadee('heart_v3').then(() => true)")
            offline = True
            page.context.set_offline(True)
            page.evaluate("""() => {
                const play = document.createElement('button');
                play.id = 'test-worker';
                play.textContent = 'Play worker speech';
                play.onclick = () => {
                    NotificationWorkers.speak(
                        {engine: 'paradee', voice: 'heart_v3', text: 'Ready for review.'}, {slot: 1}
                    ).catch(err => { window.playError = String(err); });
                };
                document.body.prepend(play);
            }""")
            page.click("#test-worker")
            page.wait_for_function("window.playError || !!NotificationWorkers._activeSpeech?.stopPlayback")
            page.wait_for_function("!NotificationWorkers._speaking")
            assert not page.evaluate("window.playError")
            page.click("#test-worker")
            page.wait_for_function("!!NotificationWorkers._activeSpeech?.stopPlayback")
            page.evaluate("NotificationWorkers.stopSpeech()")
            page.wait_for_function("!NotificationWorkers._speaking")
            assert page.evaluate("!NotificationWorkers._speaking && !NotificationWorkers._currentAudio")
            with pytest.raises(playwright.Error):
                page.evaluate("NotificationWorkers.loadParadee('heart_v4').then(() => true)")
            page.context.set_offline(False)
            offline = False
            assert page.evaluate("NotificationWorkers.loadParadee('heart_v4').then(() => true)")
            assert not external
        finally:
            browser.close()
