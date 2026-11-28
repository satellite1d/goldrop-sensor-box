"""Commissioning failure paths, secret handling, and local HTTP boundary; no real devices."""

from dataclasses import asdict, replace
import contextlib
import hashlib
import http.client
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import flash_app as app

MAC = "00:11:22:33:44:55"
CONFIG = app.Settings("/dev/fake", "test-network", "test-password")
PORT = dict(port="/dev/fake", serial="unique-board", label="ESP32-C3")


def evidence():
    return dict(
        device=dict(
            device_id=MAC,
            latest_id=2,
            timestamp_ms=1_001_000,
            received_ms=1_001_100,
            temperature_sht_c=22.0,
            humidity_rh=45.0,
            temperature_ds18_c=None,
            sht45_error="none",
            ds18b20_error="disconnected",
            status=dict(
                persistent_history=True,
                utc_synchronized=True,
                firmware_version="0.6.1",
                delivery_confirmation="backend_ack",
            ),
        ),
        management=dict(
            key_id="expected",
            last_seen=1001,
            report=dict(firmware="0.6.1", phase="idle", error="none", wifi=True, probe=True),
        ),
    )


class ValidationTests(unittest.TestCase):
    def test_timeout_diagnosis_distinguishes_wifi_tcp_management_and_sensor(self):
        diagnostic = dict(wifi="online", tcp="connected")
        good = evidence()
        self.assertIn("Wi-Fi", app.timeout_reason(good, dict(diagnostic, wifi="connecting"), False))
        self.assertIn("TCP", app.timeout_reason(good, dict(diagnostic, tcp="connecting"), False))
        no_report = dict(good, management=dict(report=None))
        self.assertIn("zarządzania HTTP", app.timeout_reason(no_report, diagnostic, False))
        self.assertIn("DS18B20", app.timeout_reason(good, diagnostic, True))

    def test_valid_form_does_not_include_password_in_repr(self):
        self.assertEqual(app.Settings.parse(asdict(CONFIG)), CONFIG)
        self.assertNotIn(CONFIG.password, repr(CONFIG))

    def test_invalid_input_before_any_io(self):
        invalid = [
            dict(tcp_port=True),
            dict(tcp_port=0),
            dict(ssid="a" * 33),
            dict(password="short"),
            dict(password="secret\n123"),
            dict(ssh_host="-oProxyCommand=whoami"),
            dict(ssh_host="user@host;id"),
            dict(host="http://host"),
            dict(management_url="http://user:pass@host"),
            dict(ota_url="http://host:0/manifest.json"),
            dict(ota_url="http://host/a\nb"),
            dict(ota_url="http://host/a#fragment"),
            dict(flash="false"),
            dict(name="a" * 81),
        ]
        for update in invalid:
            with self.subTest(update=list(update)):
                with self.assertRaises(ValueError):
                    app.Settings.parse(asdict(CONFIG) | update)

    def test_port_renumbering_keeps_identity(self):
        other = dict(PORT, port="/dev/other", serial="another-board")
        moved = dict(PORT, port="/dev/new")
        self.assertEqual(app.match_port(PORT, [other, moved]), moved)
        for ports in ([other], [moved, PORT]):
            with self.assertRaises(ValueError):
                app.match_port(PORT, ports)

    def test_requires_current_measurement_and_authenticated_report(self):
        good = evidence()

        def ready(data, external=False):
            return app.ready_device(
                data["device"], data["management"], "expected", "0.6.1", 1_000_000, 1, external
            )

        self.assertTrue(ready(good))
        self.assertFalse(ready(good, external=True))
        mutations = [
            ("device", "latest_id", 1),
            ("device", "timestamp_ms", None),
            ("device", "timestamp_ms", 1000),
            ("device", "timestamp_ms", 2_000_000),
            ("device", "received_ms", 999_000),
            ("device", "sht45_error", "crc"),
            ("device", "humidity_rh", None),
            ("management", "last_seen", 999),
            ("management", "key_id", "wrong"),
        ]
        for section, key, value in mutations:
            data = evidence()
            data[section][key] = value
            self.assertFalse(ready(data), (section, key))
        for key, value in [
            ("persistent_history", False),
            ("utc_synchronized", False),
            ("delivery_confirmation", "socket_send"),
            ("firmware_version", "0.5.1"),
        ]:
            data = evidence()
            data["device"]["status"][key] = value
            self.assertFalse(ready(data), key)
        data = evidence()
        data["device"].update(ds18b20_error="none", temperature_ds18_c=20)
        self.assertTrue(ready(data, external=True))

    def test_ssh_key_uses_stdin_and_failure_does_not_echo_it(self):
        response = subprocess.CompletedProcess([], 0, '{"key_id":"public"}', "")
        with patch.object(app.subprocess, "run", return_value=response) as run:
            self.assertEqual(
                app.Remote("user@host").call("enroll", enrollment={"key": "private-value"}),
                {"key_id": "public"},
            )
            self.assertNotIn("private-value", str(run.call_args.args))
            self.assertIn("private-value", run.call_args.kwargs["input"])
        response = subprocess.CompletedProcess([], 1, "", "private-value")
        with patch.object(app.subprocess, "run", return_value=response):
            with self.assertRaises(RuntimeError) as error:
                app.Remote("user@host").call("probe")
        self.assertNotIn("private-value", str(error.exception))


class BuildTests(unittest.TestCase):
    def make_build(self, root):
        build = root / ".pio/build/goldrop"
        build.mkdir(parents=True)
        # Real CMake metadata differs from PlatformIO outputs; it must not be used
        # as the list of files uploaded by PlatformIO.
        (build / "flasher_args.json").write_text(
            json.dumps(
                {
                    "flash_files": {
                        "0x0": "bootloader/bootloader.bin",
                        "0x8000": "partition_table/partition-table.bin",
                        "0x10000": "goldrop.bin",
                    }
                }
            )
        )
        for name in (
            "firmware.bin",
            "bootloader.bin",
            "partitions.bin",
            "ota_data_initial.bin",
            "firmware.elf",
        ):
            (build / name).write_bytes(name.encode())
        (root / "version.txt").write_text("0.6.1")
        return build

    def test_reuse_only_when_sources_and_all_flash_artifacts_match(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build = self.make_build(root)
            installer = app.Installer(root)
            with patch.object(installer, "run_pio") as run:
                installer.build()
                installer.build()
                self.assertEqual(run.call_count, 1)
                (root / "version.txt").write_text("0.6.2")
                installer.build()
                self.assertEqual(run.call_count, 2)
                (build / "firmware.bin").write_bytes(b"different firmware")
                installer.build()
                self.assertEqual(run.call_count, 3)

    def test_missing_flash_file_triggers_build_and_names_the_file_if_still_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build = self.make_build(root)
            installer = app.Installer(root)
            installer.prepared = (app.input_fingerprint(root), app.artifact_fingerprint(root))
            missing = build / "partitions.bin"
            missing.unlink()
            with patch.object(installer, "run_pio") as run:
                with self.assertRaises(FileNotFoundError) as error:
                    installer.build()
                run.assert_called_once()
                self.assertEqual(error.exception.filename, str(missing))


class UsbSessionTests(unittest.TestCase):
    def test_bootloader_hint_survives_draining_fragmented_output(self):
        class Port:
            output = bytearray(b"waiting for download\n")

            @property
            def in_waiting(self):
                return len(self.output)

            def read(self, count):
                data = bytes(self.output[:2])
                del self.output[:2]
                return data

        usb = app.UsbSession.__new__(app.UsbSession)
        usb.port = Port()
        with self.assertRaises(app.DeviceBootloaderError):
            usb.drain_output()

    def test_open_usb_keeps_bootloader_instruction_instead_of_retrying(self):
        from unittest.mock import Mock

        usb = Mock()
        usb.command.side_effect = app.DeviceBootloaderError("DOWNLOAD — naciśnij RESET/EN")
        with patch.object(app, "serial_ports", return_value=[PORT]), patch.object(
            app, "UsbSession", return_value=usb
        ), patch.object(app.time, "sleep") as sleep:
            with self.assertRaises(app.DeviceBootloaderError):
                app.Installer().open_usb(PORT)
        usb.close.assert_called_once()
        sleep.assert_not_called()

    def test_command_discards_stale_reply_before_sending_and_waits_for_fresh_reply(self):
        class Port:
            def __init__(self):
                self.output = bytearray(b"usb_config: CFG MANAGE key_id=stale\n")
                self.input = bytearray()

            @property
            def in_waiting(self):
                return len(self.output)

            def read(self, count):
                data = bytes(self.output[:count])
                del self.output[:count]
                return data

            def write(self, data):
                self.input.extend(data)
                if self.input.endswith(b"\n"):
                    self.output.extend(b"usb_config: CFG MANAGE key_id=fresh\n")

            def read_until(self, *_):
                return self.read(len(self.output))

        usb = app.UsbSession.__new__(app.UsbSession)
        usb.port = Port()
        with patch("provision_management.time.sleep"):
            self.assertIn("key_id=fresh", usb.command("manage status", "CFG MANAGE "))

    def test_log_drain_is_bounded_even_when_device_continuously_writes(self):
        class Port:
            in_waiting = 4096
            received = 0

            def read(self, count):
                self.received += count
                return b"x" * count

        usb = app.UsbSession.__new__(app.UsbSession)
        usb.port = Port()
        usb.drain_output()
        self.assertEqual(usb.port.received, 65536)

    def test_command_timeout_identifies_operation_without_leaking_its_argument(self):
        class Port:
            in_waiting = 0

            def write(self, _):
                pass

        usb = app.UsbSession.__new__(app.UsbSession)
        usb.port = Port()
        with patch("provision_management.time.sleep"), patch(
            "provision_management.time.monotonic", side_effect=[0, 11]
        ):
            with self.assertRaises(RuntimeError) as error:
                usb.command("manage key secret-test-value", "CFG OK")
        self.assertIn("manage key", str(error.exception))
        self.assertNotIn("secret-test-value", str(error.exception))


class RemoteImportTests(unittest.TestCase):
    def test_remote_import_preserves_other_devices_and_removes_private_tempfile(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            private = home / "goldrop-private"
            private.mkdir(mode=0o700)
            registry = app.Registry(private / "devices.sqlite")
            other = "02:11:22:33:44:55"
            other_key = registry.enroll(other)
            new_key = b"k" * 32

            def run(key):
                output = io.StringIO()
                request = dict(action="enroll", enrollment=dict(format=1, mac=MAC, key=key.hex()))
                with patch.object(Path, "home", return_value=home), patch.object(
                    sys, "stdin", io.StringIO(json.dumps(request))
                ), patch.object(sys, "path", list(sys.path)), contextlib.redirect_stdout(output):
                    exec(app.REMOTE, {})
                self.assertNotIn(key.hex(), output.getvalue())
                return json.loads(output.getvalue())

            self.assertEqual(run(new_key)["mac"], MAC)
            self.assertEqual(registry.key(other), other_key)
            self.assertEqual(registry.key(MAC), new_key)
            # A repeated import must preserve reports/counters; it is not a fresh enrollment.
            with registry.connect() as db:
                db.execute("UPDATE devices SET counter=7 WHERE mac=?", (MAC,))
            run(new_key)
            with registry.connect() as db:
                self.assertEqual(
                    db.execute("SELECT counter FROM devices WHERE mac=?", (MAC,)).fetchone()[0], 7
                )
            with self.assertRaises(ValueError):
                run(b"x" * 32)
            self.assertEqual(registry.key(MAC), new_key)
            self.assertFalse(list(private.glob(".enroll-*")))


class ManifestTests(unittest.TestCase):
    def setUp(self):
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        self.key = ec.generate_private_key(ec.SECP256R1())
        self.public = self.key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        self.payload = dict(
            firmware_version="0.6.1", hardware_revision=app.HARDWARE, channel="stable"
        )
        self.hashes, self.ec = hashes, ec

    def raw(self):
        payload = json.dumps(self.payload)
        signature = self.key.sign(payload.encode(), self.ec.ECDSA(self.hashes.SHA256()))
        return json.dumps(
            dict(
                signature_schema=1,
                algorithm="ecdsa-p256-sha256",
                signed_manifest=payload,
                signature_hex=signature.hex(),
            )
        ).encode()

    def read(self, raw):
        from io import BytesIO

        with patch.object(app.urllib.request.OpenerDirector, "open", return_value=BytesIO(raw)):
            return app.check_manifest("http://host/manifest.json", self.public)

    def test_verifies_signature_with_existing_public_key(self):
        self.assertEqual(self.read(self.raw())["firmware_version"], "0.6.1")

    def test_tampering_wrong_hardware_and_channel_are_rejected(self):
        from cryptography.exceptions import InvalidSignature

        raw = self.raw().replace(b"0.6.1", b"0.6.2")
        with self.assertRaises(InvalidSignature):
            self.read(raw)
        for field, value in (("hardware_revision", "different-board"), ("channel", "beta")):
            self.payload[field] = value
            with self.assertRaises(ValueError):
                self.read(self.raw())
            self.payload[field] = app.HARDWARE if field == "hardware_revision" else "stable"

    def test_redirects_are_not_followed_and_manifest_is_bounded(self):
        self.assertIsNone(
            app.NoRedirect().redirect_request(None, None, 302, "", {}, "http://other")
        )
        with self.assertRaises(ValueError):
            self.read(b" " * 8193)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "config").mkdir()
        (self.root / "config/ota_public_key.pem").write_bytes(b"test-public-key")
        (self.root / "version.txt").write_text("0.6.1")
        self.installer = app.Installer(self.root)
        self.commands = []
        self.ota_enabled = False
        self.ota_staged = {}
        self.manage_saved = False
        self.enrolled = False
        self.embedded_key = hashlib.sha256(b"test-public-key").hexdigest()
        self.closed = False
        self.imported_key = None
        self.server_ready = True
        self.fail_command = None
        self.fail_diagnostic = False
        self.fail_final_ota = False
        self.drains = 0
        self.probes = 0

    def usb_command(self, command, expected):
        self.commands.append(command)
        if self.fail_diagnostic and command == "wifi status":
            raise RuntimeError("Brak odpowiedzi USB")
        if self.fail_final_ota and command == "ota enable 1":
            raise RuntimeError("Brak odpowiedzi USB")
        if command == self.fail_command:
            raise RuntimeError("CFG ERROR STORAGE")
        if command == "ota status":
            state = "idle" if self.ota_enabled else "disabled"
            return f"CFG OTA firmware=0.6.1 hardware={app.HARDWARE} signed_http=true public_key={self.embedded_key} state={state}"
        if command == "manage status":
            key = app.key_id(self.imported_key) if self.imported_key else "other-key"
            return f"CFG MANAGE mac={MAC} enrolled={'true' if self.enrolled else 'false'} enabled={'true' if self.manage_saved else 'false'} key_id={key}"
        if command == "wifi status":
            return "CFG STATUS state=online"
        if command == "server status":
            return "CFG SERVER state=connected"
        if command.startswith(("ota url ", "ota channel ", "ota interval ", "ota enable ")):
            _, name, value = command.split(" ", 2)
            self.ota_staged[name] = value
        if command == "ota save":
            if set(self.ota_staged) != {"url", "channel", "interval", "enable"}:
                raise RuntimeError("CFG ERROR INVALID (OTA requires a newly staged URL)")
            self.ota_enabled = self.ota_staged["enable"] == "1"
            self.ota_staged.clear()
        if command == "manage save":
            self.manage_saved = True
        return expected

    def remote_call(self, action, **body):
        if not self.server_ready:
            raise RuntimeError("server unavailable")
        if action == "enroll":
            self.imported_key = bytes.fromhex(body["enrollment"]["key"])
            return dict(mac=MAC, key_id=app.key_id(self.imported_key))
        if not body.get("mac"):
            return dict(server_time_ms=1_000_000, device=None, management=None)
        self.probes += 1
        data = evidence()
        if self.probes == 1:
            data["device"]["latest_id"] = 1
        data["management"]["key_id"] = (
            app.key_id(self.imported_key) if self.imported_key else "expected"
        )
        return dict(server_time_ms=1_000_000, **data)

    def run_work(self, config=CONFIG, check=False):
        self.probes = 0
        self.installer.state.update(error=None, result=None)
        usb = type(
            "USB",
            (),
            {
                "command": lambda _, *a: self.usb_command(*a),
                "close": lambda _: setattr(self, "closed", True),
                "drain_output": lambda _: setattr(self, "drains", self.drains + 1),
            },
        )()
        remote = type("Remote", (), {"call": lambda _, *a, **kw: self.remote_call(*a, **kw)})()
        with patch.object(app, "serial_ports", return_value=[PORT]), patch.object(
            app, "check_manifest", return_value={"firmware_version": "0.6.1"}
        ), patch.object(app, "Remote", return_value=remote), patch.object(
            self.installer, "open_usb", return_value=usb
        ), patch.object(
            self.installer, "build"
        ) as build, patch.object(
            self.installer, "run_pio"
        ) as upload:
            self.installer.work(config, check)
        return self.installer.snapshot(), build, upload

    def test_full_workflow_enables_ota_after_backend_evidence(self):
        state, build, upload = self.run_work()
        self.assertIsNone(state["error"])
        self.assertEqual(state["result"]["mac"], MAC)
        self.assertTrue(self.closed)
        build.assert_called_once()
        upload.assert_called_once_with(
            "-t", "nobuild", "-t", "upload", "--upload-port", "/dev/fake"
        )
        self.assertLess(self.commands.index("ota enable 0"), self.commands.index("ota enable 1"))
        self.assertEqual(self.commands.count("ota url " + CONFIG.ota_url), 2)
        self.assertEqual(self.commands.count("ota save"), 2)
        self.assertTrue(self.manage_saved)
        self.assertGreater(self.drains, 0)
        self.assertGreaterEqual(self.probes, 2)
        text = json.dumps(state)
        for secret in (CONFIG.password, CONFIG.ssid, self.imported_key.hex()):
            self.assertNotIn(secret, text)

    def test_check_only_does_not_build_or_write_usb(self):
        state, build, upload = self.run_work(check=True)
        self.assertIsNone(state["error"])
        self.assertIsNone(state["result"])
        build.assert_not_called()
        upload.assert_not_called()
        self.assertFalse(self.commands)

    def test_resume_does_not_flash(self):
        state, build, upload = self.run_work(replace(CONFIG, flash=False))
        self.assertIsNone(state["error"])
        build.assert_not_called()
        upload.assert_not_called()

    def test_server_failure_stops_before_flashing(self):
        self.server_ready = False
        state, build, upload = self.run_work()
        self.assertIsNotNone(state["error"])
        build.assert_not_called()
        upload.assert_not_called()
        self.assertFalse(self.commands)

    def test_missing_file_error_identifies_path_and_does_not_report_success(self):
        missing = self.root / "version.txt"
        missing.unlink()
        state, build, upload = self.run_work()
        self.assertIn(str(missing), state["error"])
        self.assertIn("Nie znaleziono", state["error"])
        self.assertNotIn(CONFIG.password, json.dumps(state))
        self.assertIsNone(state["result"])
        build.assert_not_called()
        upload.assert_not_called()

    def test_wrong_embedded_key_stops_before_credentials(self):
        self.embedded_key = "wrong"
        state, _, _ = self.run_work()
        self.assertIsNotNone(state["error"])
        self.assertFalse(any(c.startswith("wifi password") for c in self.commands))
        self.assertIsNone(self.imported_key)

    def test_foreign_existing_enrollment_is_preserved(self):
        self.enrolled = True
        state, _, _ = self.run_work()
        self.assertIsNotNone(state["error"])
        self.assertIsNone(self.imported_key)
        self.assertNotIn("manage save", self.commands)

    def test_usb_failure_keeps_retry_key_but_does_not_report_success(self):
        self.fail_command = "wifi save"
        state, _, _ = self.run_work()
        self.assertIsNotNone(state["error"])
        self.assertIsNone(state["result"])
        self.assertTrue(self.closed)
        key = self.imported_key
        self.fail_command = None
        state, _, _ = self.run_work(replace(CONFIG, flash=False))
        self.assertIsNone(state["error"])
        self.assertEqual(self.imported_key, key)

    def test_timeout_never_reports_success_or_enables_ota(self):
        # A required external sensor is missing. Move the clock past the deadline.
        with patch.object(app.time, "monotonic", side_effect=[0, 181]):
            state, _, _ = self.run_work(replace(CONFIG, external_sensor=True))
        self.assertIsNotNone(state["error"])
        self.assertIsNone(state["result"])
        self.assertNotIn("ota enable 1", self.commands)

    def test_timeout_diagnostic_usb_failure_preserves_server_result(self):
        self.fail_diagnostic = True
        with patch.object(app.time, "monotonic", side_effect=[0, 181]):
            state, _, _ = self.run_work()
        self.assertIn("zarządzania HTTP", state["error"])
        self.assertNotIn("Brak odpowiedzi USB", state["error"])
        self.assertTrue(any("diagnostyka USB niedostępna" in line for line in state["logs"]))
        self.assertIsNone(state["result"])

    def test_final_ota_usb_failure_reports_successful_network_tests_but_not_full_success(self):
        self.fail_final_ota = True
        state, _, _ = self.run_work()
        self.assertIn("Testy pomiarów i zarządzania przeszły", state["error"])
        self.assertIn("OTA przez USB", state["error"])
        self.assertIsNone(state["result"])


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.installer = app.Installer()
        self.server = app.AppServer(0, self.installer)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self.close)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_api_requires_token_host_and_origin(self):
        self.assertEqual(self.request("GET", "/api/status")[0], 403)
        headers = {"X-Goldrop-Token": self.server.token}
        self.assertEqual(self.request("GET", "/api/status", headers=headers)[0], 200)
        self.assertEqual(
            self.request(
                "GET", "/api/status", headers=headers | {"Origin": "https://evil.example"}
            )[0],
            403,
        )
        self.assertEqual(
            self.request("GET", "/api/status", headers=headers | {"Host": "evil.example"})[0], 403
        )
        self.assertEqual(self.request("POST", "/api/start", "{}")[0], 403)

    def test_no_start_on_invalid_or_oversized_form(self):
        with patch.object(self.installer, "start") as start:
            headers = {"X-Goldrop-Token": self.server.token, "Origin": self.server.origin}
            self.assertEqual(self.request("POST", "/api/start", "{}", headers)[0], 400)
            self.assertEqual(self.request("POST", "/api/start", "x" * 8193, headers)[0], 400)
            start.assert_not_called()

    def test_static_assets_have_no_cache_and_no_secrets(self):
        for path in ("/", "/app.js", "/style.css"):
            status, headers, body = self.request("GET", path)
            self.assertEqual(status, 200)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
            self.assertNotIn(self.server.token.encode(), body)


if __name__ == "__main__":
    unittest.main()
