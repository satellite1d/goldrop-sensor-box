"""Browser flow against the real local HTTP API with a fake commissioning worker."""

import json
from pathlib import Path
import sys
import threading
import time
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import flash_app as app


class Demo(app.Installer):
    def __init__(self):
        super().__init__()
        self.calls = []

    def work(self, config, check_only):
        self.calls.append((config, check_only))
        self.stage("Sprawdzanie środowiska" if check_only else "Wgrywanie firmware")
        time.sleep(0.3)
        result = (
            None
            if check_only
            else dict(
                mac="00:11:22:33:44:55",
                firmware="0.6.1",
                name=config.name,
                temperature_sht_c=22.4,
                humidity_rh=46.5,
                temperature_ds18_c=None,
                external_sensor="brak / niewymagany",
                management="raport potwierdzony",
                ota="automatyczne, co 900 s",
            )
        )
        with self.lock:
            self.state.update(
                running=False,
                result=result,
                stage="Sprawdzenie zakończone" if check_only else "Gotowe — odłącz płytkę",
            )


def main():
    demo = Demo()
    server = app.AppServer(0, demo)
    worker = threading.Thread(target=server.serve_forever)
    worker.start()
    build = app.ROOT / "build"
    build.mkdir(exist_ok=True)
    ports = [
        dict(
            port="/dev/test",
            label="/dev/test — Goldrop",
            serial="00:11:22:33:44:55",
            recommended=True,
        )
    ]
    try:
        with patch.object(app, "serial_ports", return_value=ports), sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = browser.new_page(viewport={"width": 1365, "height": 1000})
            page.context.grant_permissions(
                ["clipboard-read", "clipboard-write"], origin=server.origin
            )
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(server.origin + "/#" + server.token)
            expect(page.locator("#port")).to_have_value("/dev/test")
            page.locator("#port").select_option("/dev/test")
            page.locator("#ssid").fill("browser-test-network")
            page.locator("#password").fill("browser-test-password")
            page.locator("#name").fill("Magazyn <test>")
            page.locator("#check").click()
            expect(page.locator("#stage")).to_have_text("Sprawdzenie zakończone")
            assert demo.calls[0][1] is True
            page.locator("#start").click()
            page.locator("#result").get_by_text("00:11:22:33:44:55", exact=True).wait_for()
            assert demo.calls[1][0].password == "browser-test-password"
            assert demo.calls[1][0].ssid == "browser-test-network"
            assert demo.calls[1][0].flash is True
            assert demo.calls[1][0].external_sensor is False
            assert page.locator("#name").input_value() == ""
            assert page.locator("#password").input_value() == "browser-test-password"
            assert page.locator("#result").get_by_text("Magazyn <test>", exact=True).count() == 1
            assert "browser-test-password" not in page.locator("#logs").inner_text()
            page.screenshot(path=str(build / "flash-app-desktop.png"), full_page=True)
            page.set_viewport_size({"width": 390, "height": 844})
            assert not page.evaluate("document.documentElement.scrollWidth > innerWidth")
            page.screenshot(path=str(build / "flash-app-mobile.png"), full_page=True)
            page.locator("#flash").uncheck()
            page.locator("#start").click()
            expect(page.locator("#next")).to_be_visible()
            assert demo.calls[-1][0].flash is False
            # Exercise actual clipboard/selection and a scrollable log while API updates continue.
            page.locator("#log-panel > summary").click()
            with demo.lock:
                demo.state["logs"] = [f"Linia {index:03d} — wynik testu" for index in range(90)]
            demo.stage("Test automatycznego przewijania")
            expect(page.locator("#logs")).to_contain_text("Test automatycznego przewijania")
            assert page.locator("#logs").evaluate(
                "el => el.scrollHeight - el.scrollTop - el.clientHeight < 2"
            )
            page.locator("#logs").evaluate("el => { el.scrollTop = 0; }")
            demo.stage("Nowy wpis przy czytaniu historii")
            expect(page.locator("#stage")).to_have_text("Nowy wpis przy czytaniu historii")
            assert page.locator("#logs").evaluate("el => el.scrollTop") == 0
            selected = page.locator("#logs").evaluate("""el => {
                el.focus();
                const range = document.createRange();
                range.setStart(el.firstChild, 0); range.setEnd(el.firstChild, 12);
                const selection = getSelection();
                selection.removeAllRanges(); selection.addRange(range);
                return selection.toString();
            }""")
            demo.stage("Wpis podczas zaznaczania")
            expect(page.locator("#stage")).to_have_text("Wpis podczas zaznaczania")
            assert page.evaluate("getSelection().toString()") == selected
            assert "Wpis podczas zaznaczania" not in page.locator("#logs").inner_text()
            page.keyboard.press("Control+c")
            assert page.evaluate("navigator.clipboard.readText()") == selected
            page.locator("#follow-logs").click()
            expect(page.locator("#logs")).to_contain_text("Wpis podczas zaznaczania")
            assert page.locator("#logs").evaluate(
                "el => el.scrollHeight - el.scrollTop - el.clientHeight < 2"
            )
            demo.stage("Kolejny wpis na końcu")
            expect(page.locator("#logs")).to_contain_text("Kolejny wpis na końcu")
            assert page.locator("#logs").evaluate(
                "el => el.scrollHeight - el.scrollTop - el.clientHeight < 2"
            )
            page.locator("#copy-logs").click()
            expect(page.locator("#copy-status")).to_have_text("Skopiowano log.")
            assert (
                page.evaluate("navigator.clipboard.readText()")
                == page.locator("#logs").inner_text()
            )
            assert not errors, errors
            browser.close()
        print("Flash app browser: check, flash, resume, secret handling and mobile layout OK")
    finally:
        server.shutdown()
        server.server_close()
        worker.join()
        if demo.worker:
            demo.worker.join()


if __name__ == "__main__":
    main()
