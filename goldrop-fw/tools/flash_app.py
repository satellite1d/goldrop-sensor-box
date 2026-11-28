#!/usr/bin/env python3
"""Local, single-board installer. Secrets travel over USB/SSH, never command arguments."""

import argparse
from dataclasses import dataclass, field
import fcntl
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit
import urllib.request
import webbrowser

from management_protocol import canonical_mac, key_id
from management_registry import Registry
from provision_management import UsbSession, management_endpoint
from provision_wifi import normalize_server_host, DeviceBootloaderError

ROOT = Path(__file__).resolve().parents[1]
HARDWARE = "goldrop-c3-v1.0"


@dataclass(frozen=True)
class Settings:
    port: str
    ssid: str
    password: str = field(repr=False)
    host: str = "r.limanowa.org"
    tcp_port: int = 54321
    management_url: str = "http://r.limanowa.org:8000"
    ota_url: str = "http://r.limanowa.org:8000/manifest.json"
    ssh_host: str = "rafal@r.limanowa.org"
    name: str = ""
    external_sensor: bool = False
    flash: bool = True

    @classmethod
    def parse(cls, body):
        if not isinstance(body, dict) or set(body) != set(cls.__dataclass_fields__):
            raise ValueError("Nieprawidłowy formularz")
        config = cls(**body)
        for field in (
            "port",
            "ssid",
            "password",
            "host",
            "management_url",
            "ota_url",
            "ssh_host",
            "name",
        ):
            value = getattr(config, field)
            if not isinstance(value, str) or any(
                ord(c) < 32 or 127 <= ord(c) <= 159 for c in value
            ):
                raise ValueError("Niedozwolone znaki w formularzu")
        if not config.port or len(config.port) > 256:
            raise ValueError("Wybierz port USB")
        if not 1 <= len(config.ssid.encode("utf-8")) <= 32:
            raise ValueError("SSID musi mieć od 1 do 32 bajtów UTF-8")
        if not 8 <= len(config.password) <= 63 or not config.password.isascii():
            raise ValueError("Hasło Wi-Fi: od 8 do 63 drukowalnych znaków ASCII")
        normalize_server_host(config.host)
        if type(config.tcp_port) is not int or not 1 <= config.tcp_port <= 65535:
            raise ValueError("Nieprawidłowy port TCP")
        management_endpoint(config.management_url, "00:11:22:33:44:55")
        url = urlsplit(config.ota_url)
        if (
            len(config.ota_url) >= 384
            or not config.ota_url.isascii()
            or not config.ota_url.startswith(("http://", "https://"))
            or not url.hostname
            or url.username
            or url.password
            or url.fragment
            or url.netloc.endswith(":")
            or any(c in config.ota_url for c in "\\@ ")
            or (url.port is not None and not 1 <= url.port <= 65535)
        ):
            raise ValueError("Nieprawidłowy URL manifestu OTA")
        normalize_server_host(url.hostname)
        if not re.fullmatch(
            r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9_.-]*", config.ssh_host
        ):
            raise ValueError(
                "SSH: podaj użytkownik@serwer (port i klucz można ustawić w ~/.ssh/config)"
            )
        if len(config.name) > 80:
            raise ValueError("Nazwa urządzenia ma maksymalnie 80 znaków")
        if type(config.flash) is not bool or type(config.external_sensor) is not bool:
            raise ValueError("Nieprawidłowe opcje")
        return config


# Executed by the existing server's interpreter. Input (including the enrollment key)
# arrives on SSH stdin; no key is put in the remote command, logs, or public OTA dir.
REMOTE = r"""
import json, os, sys, tempfile, time
from pathlib import Path
from urllib.request import urlopen
root = Path.home() / "goldrop-management"
private = Path.home() / "goldrop-private"
sys.path.insert(0, str(root))
from management_registry import Registry
from measurement_store import MeasurementStore
request = json.load(sys.stdin)
def api(path):
    with urlopen("http://127.0.0.1:8080" + path, timeout=5) as response:
        return json.load(response)
registry_path = private / "devices.sqlite"
if not registry_path.is_file():
    raise RuntimeError("Brak rejestru serwera; uruchom goldrop-client.sh start")
registry = Registry(registry_path)
if request["action"] == "enroll":
    fd, name = tempfile.mkstemp(prefix=".enroll-", suffix=".json", dir=private)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(request["enrollment"], stream)
        mac = registry.import_enrollment(name)
        print(json.dumps({"mac": mac, "key_id": registry.status(mac)[0]["key_id"]}))
    finally:
        os.unlink(name)
else:
    devices = api("/api/devices")
    if not request.get("mac") and api("/api/management").get("enabled") is not True:
        raise RuntimeError("Panel działa bez zarządzania; uruchom goldrop-client.sh restart")
    mac = request.get("mac")
    device = next((d for d in devices["devices"] if d["device_id"] == mac), None)
    if device and request.get("name"):
        MeasurementStore(private / "measurements.sqlite").name(mac, request["name"])
    rows = registry.status(mac) if mac else []
    print(json.dumps({"server_time_ms": devices["server_time_ms"], "device": device,
                      "management": rows[0] if rows else None}))
"""


class Remote:
    def __init__(self, host):
        self.host = host
        identity = hashlib.sha256(f"{host}:8080:8080".encode()).hexdigest()[:16]
        control = Path.home() / ".local/state/goldrop" / f"tunnel-{identity}.sock"
        self.options = [
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "ServerAliveInterval=10",
            "-o",
            "ServerAliveCountMax=2",
        ]
        if control.exists():
            self.options += ["-S", str(control)]

    def call(self, action, **data):
        command = shlex.join(["goldrop-management/venv/bin/python", "-c", REMOTE])
        try:
            result = subprocess.run(
                ["ssh", *self.options, self.host, command],
                input=json.dumps(dict(action=action, **data)),
                capture_output=True,
                text=True,
                timeout=40,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeError("Brak odpowiedzi SSH serwera") from error
        if result.returncode:
            # Remote tracebacks may contain a secret input. Do not forward them to the UI.
            raise RuntimeError(
                "Nie udało się wykonać operacji na serwerze. Sprawdź klucz SSH / aktywny tunel, "
                "venv, usługi i zgodność klucza płytki. Uruchom w terminalu: "
                f"./tools/goldrop-client.sh start --host {self.host}"
            )
        return json.loads(result.stdout)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Firmware also refuses HTTP redirects.


def check_manifest(url, public_key):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    request = urllib.request.Request(url, headers={"User-Agent": "Goldrop-installer"})
    with urllib.request.build_opener(NoRedirect).open(request, timeout=15) as response:
        raw = response.read(8193)
    if len(raw) > 8192:
        raise ValueError("Manifest OTA jest za duży")
    document = json.loads(raw)
    if document.get("signature_schema") != 1 or document.get("algorithm") != "ecdsa-p256-sha256":
        raise ValueError("Serwer musi udostępniać podpisany manifest OTA")
    key = serialization.load_pem_public_key(public_key)
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("Wymagany dotychczasowy klucz publiczny OTA P-256")
    key.verify(
        bytes.fromhex(document["signature_hex"]),
        document["signed_manifest"].encode(),
        ec.ECDSA(hashes.SHA256()),
    )
    manifest = json.loads(document["signed_manifest"])
    if manifest.get("hardware_revision") != HARDWARE or manifest.get("channel") != "stable":
        raise ValueError("Manifest OTA musi pasować do Goldrop v1.0 i kanału stable")
    return manifest


def fields(reply):
    return dict(item.split("=", 1) for item in reply.split() if "=" in item)


def configure_ota(usb, url, enabled):
    # ota save consumes the staged configuration. An enable-only command followed
    # by save cannot reuse a previous URL/channel/interval, even within one session.
    for command in (
        "ota url " + url,
        "ota channel stable",
        "ota interval 900",
        "ota enable " + str(int(enabled)),
    ):
        usb.command(command, "CFG OK OTA FIELD")
    usb.command("ota save", "CFG OK OTA SAVE")


def usb_status(usb):
    return dict(
        wifi=fields(usb.command("wifi status", "CFG STATUS ")).get("state", "unknown"),
        tcp=fields(usb.command("server status", "CFG SERVER ")).get("state", "unknown"),
        management=fields(usb.command("manage status", "CFG MANAGE ")),
    )


def timeout_reason(snapshot, diagnostic, external):
    wifi, tcp = diagnostic["wifi"], diagnostic["tcp"]
    if wifi not in ("online", "unknown"):
        return f"Brak połączenia Wi-Fi (stan: {wifi}). Włącz zapisaną sieć 2,4 GHz i sprawdź SSID/hasło."
    if tcp not in ("connected", "unknown"):
        return f"Brak połączenia z odbiornikiem TCP (stan: {tcp}). Sprawdź adres i port odbiornika."
    management = snapshot.get("management") or {}
    if not management.get("report"):
        return (
            "Serwer nie otrzymał raportu zarządzania HTTP. "
            "Sprawdź adres bazowy zarządzania i dostęp płytki do usługi na porcie HTTP (domyślnie 8000)."
        )
    device = snapshot.get("device") or {}
    if device.get("sht45_error") != "none":
        return "Brak poprawnego odczytu czujnika wewnętrznego. Sprawdź SHT45."
    if external and device.get("ds18b20_error") != "none":
        return "Brak poprawnego odczytu wymaganego czujnika zewnętrznego. Podłącz DS18B20 lub odznacz wymaganie."
    return "Brak świeżego potwierdzenia wszystkich testów. Sprawdź czas UTC, bufor flash i raport zarządzania."


def input_fingerprint(root):
    paths = [
        root / name
        for name in (
            "platformio.ini",
            "CMakeLists.txt",
            "version.txt",
            "sdkconfig.defaults",
            "sdkconfig.goldrop",
            "dependencies.lock",
            "tools/pio_configure.py",
        )
    ]
    for directory in ("main", "components", "boards", "config"):
        paths.extend(p for p in (root / directory).rglob("*") if p.is_file())
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(str(path.relative_to(root)).encode())
        digest.update(path.read_bytes() if path.exists() else b"<missing>")
    return digest.hexdigest()


def artifact_fingerprint(root):
    build = root / ".pio/build/goldrop"
    # flasher_args.json is generated by IDF's CMake and names goldrop.bin,
    # bootloader/bootloader.bin and partition_table/partition-table.bin.
    # PlatformIO's pinned ESP-IDF builder actually uploads the files below.
    digest = hashlib.sha256()
    for name in (
        "firmware.bin",
        "bootloader.bin",
        "partitions.bin",
        "ota_data_initial.bin",
        "firmware.elf",
    ):
        path = build / name
        digest.update(name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def serial_ports():
    from serial.tools.list_ports import comports

    ports = sorted(
        (p for p in comports() if p.vid is not None), key=lambda p: (p.vid != 0x303A, p.device)
    )
    return [
        dict(
            port=p.device,
            label=f"{p.device} — {p.description}",
            serial=p.serial_number,
            recommended=p.vid == 0x303A and p.pid == 0x1001,
        )
        for p in ports
    ]


def match_port(selected, ports):
    matches = [
        p
        for p in ports
        if (
            p["serial"] == selected["serial"]
            if selected["serial"]
            else p["port"] == selected["port"]
        )
    ]
    if len(matches) != 1:
        raise ValueError("Nie można jednoznacznie odnaleźć wybranej płytki; sprawdź porty USB")
    return matches[0]


def ready_device(device, report, key, version, since_ms, baseline_id, external):
    """Require a new durable measurement AND a fresh, authenticated management report."""
    if not device or not report:
        return False
    status = device.get("status") or {}
    state = report.get("report") or {}
    return (
        (device.get("received_ms") or 0) >= since_ms
        and device.get("latest_id") != baseline_id
        and (device.get("timestamp_ms") or 0) >= since_ms - 1000
        and abs(device["timestamp_ms"] - device["received_ms"]) <= 60_000
        and device.get("sht45_error") == "none"
        and device.get("temperature_sht_c") is not None
        and device.get("humidity_rh") is not None
        and (
            not external
            or (
                device.get("ds18b20_error") == "none"
                and device.get("temperature_ds18_c") is not None
            )
        )
        and status.get("persistent_history") is True
        and status.get("utc_synchronized") is True
        and status.get("firmware_version") == version
        and status.get("delivery_confirmation") == "backend_ack"
        and (report.get("last_seen") or 0) * 1000 >= since_ms
        and report.get("key_id") == key
        and state.get("firmware") == version
        and state.get("phase") == "idle"
        and state.get("error") == "none"
        and state.get("wifi") is True
        and state.get("probe") is True
    )


class Installer:
    def __init__(self, root=ROOT):
        self.root = root
        self.lock = threading.Lock()
        self.state = dict(running=False, stage="Gotowe do pracy", logs=[], result=None, error=None)
        self.worker = None
        self.prepared = None

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.state))

    def log(self, text):
        with self.lock:
            self.state["logs"] = (self.state["logs"] + [text])[-100:]

    def stage(self, text):
        with self.lock:
            self.state["stage"] = text
        self.log(text)

    def start(self, config, check_only=False):
        with self.lock:
            if self.state["running"]:
                raise ValueError("Trwa przygotowywanie płytki; poczekaj na zakończenie")
            self.state = dict(running=True, stage="Rozpoczynanie", logs=[], result=None, error=None)
            self.worker = threading.Thread(target=self.work, args=(config, check_only))
            self.worker.start()

    def run_pio(self, *args):
        pio = shutil.which("pio")
        if not pio:
            candidate = Path.home() / ".platformio/penv/bin/pio"
            pio = str(candidate) if candidate.is_file() else None
        if not pio:
            raise RuntimeError("Nie znaleziono PlatformIO (pio)")
        with subprocess.Popen(
            [pio, "run", "-e", "goldrop", *args],
            cwd=self.root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        ) as process:
            for line in process.stdout:
                self.log(re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line).rstrip()[:500])
            if process.wait():
                raise RuntimeError(
                    "PlatformIO zgłosiło błąd; sprawdź log powyżej i zamknij monitor USB"
                )

    def build(self):
        try:
            current = (input_fingerprint(self.root), artifact_fingerprint(self.root))
        except (OSError, ValueError, KeyError):
            current = None
        if self.prepared is None or current != self.prepared:
            self.stage("Budowanie firmware (raz dla kolejnych płytek)")
            self.run_pio()
            self.prepared = (input_fingerprint(self.root), artifact_fingerprint(self.root))
        else:
            self.log("Używam sprawdzonego obrazu z poprzedniego przebiegu; bez ponownej kompilacji")

    def open_usb(self, selected):
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            usb = None
            try:
                port = match_port(selected, serial_ports())
                usb = UsbSession(port["port"])
                usb.command("wifi status", "CFG STATUS ")
                return usb
            except DeviceBootloaderError:
                if usb:
                    usb.close()
                raise
            except (OSError, RuntimeError, ValueError):
                if usb:
                    usb.close()
            time.sleep(0.5)
        raise RuntimeError(
            "Płytka nie odpowiada po USB. Zamknij device monitor, sprawdź przewód i RESET"
        )

    def work(self, config, check_only):
        usb = None
        operation_lock = None
        key = None
        try:
            (self.root / "build").mkdir(exist_ok=True)
            descriptor = os.open(
                self.root / "build/flash-app.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
            )
            operation_lock = os.fdopen(descriptor, "w")
            try:
                fcntl.flock(operation_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError(
                    "Inna instancja aplikacji przygotowuje płytkę; poczekaj na jej zakończenie"
                ) from error
            self.stage("Sprawdzanie USB, serwera i podpisu OTA")
            selected = next((p for p in serial_ports() if p["port"] == config.port), None)
            if not selected:
                raise ValueError("Wybrany port USB nie jest dostępny; odśwież listę")
            key_path = self.root / "config/ota_public_key.pem"
            if not key_path.is_file():
                raise ValueError(
                    "Brak config/ota_public_key.pem; przywróć dotychczasowy klucz publiczny OTA"
                )
            public_key = key_path.read_bytes()
            manifest = check_manifest(config.ota_url, public_key)
            remote = Remote(config.ssh_host)
            remote.call("probe")
            version = (self.root / "version.txt").read_text().strip()
            self.log(f"Serwer dostępny; podpis manifestu {manifest['firmware_version']} poprawny")
            if check_only:
                self.stage("Sprawdzenie zakończone — można przygotować płytkę")
                return
            if config.flash:
                self.build()
                self.stage("Wgrywanie firmware — nie odłączaj USB")
                current_port = match_port(selected, serial_ports())["port"]
                self.run_pio("-t", "nobuild", "-t", "upload", "--upload-port", current_port)
            self.stage("Oczekiwanie na uruchomienie tej samej płytki")
            usb = self.open_usb(selected)
            ota = fields(usb.command("ota status", "CFG OTA "))
            if (
                ota.get("firmware") != version
                or ota.get("hardware") != HARDWARE
                or ota.get("signed_http") != "true"
                or ota.get("public_key") != hashlib.sha256(public_key).hexdigest()
            ):
                raise ValueError(
                    "Wgrany firmware, rewizja lub klucz OTA różni się od projektu; wgraj ponownie"
                )
            managed = fields(usb.command("manage status", "CFG MANAGE "))
            mac = canonical_mac(managed["mac"])
            if managed.get("phase", "idle") != "idle" or managed.get("busy") == "true":
                raise ValueError(
                    "Płytka ma trwającą lub przygotowaną zmianę ustawień; zakończ ją w panelu"
                )
            self.log(f"Płytka: {mac}; firmware {version}; klucz publiczny OTA zgodny")
            baseline = remote.call("probe", mac=mac)
            since = baseline["server_time_ms"]
            baseline_id = (baseline.get("device") or {}).get("latest_id")
            registry = Registry(self.root / "secrets/management/devices.sqlite")
            existing = registry.status(mac)
            if managed.get("enrolled") == "true":
                if not existing or existing[0]["key_id"] != managed.get("key_id"):
                    raise ValueError(
                        "Płytka ma już inny klucz zarządzania. Przywróć właściwy lokalny rejestr"
                    )
            # A key created before a failed USB write is deliberately reused on retry.
            key = registry.enroll(mac)
            self.stage("Rejestracja urządzenia na serwerze")
            imported = remote.call("enroll", enrollment=dict(format=1, mac=mac, key=key.hex()))
            if imported.get("mac") != mac or imported.get("key_id") != key_id(key):
                raise ValueError("Nie potwierdzono importu właściwego klucza na serwerze")
            self.stage("Zapisywanie konfiguracji Wi-Fi, TCP, OTA i zarządzania")
            self.log("Adres zarządzania płytki: " + management_endpoint(config.management_url, mac))
            configure_ota(usb, config.ota_url, False)
            commands = [
                ("server address " + normalize_server_host(config.host), "CFG OK SERVER ADDRESS"),
                ("server port " + str(config.tcp_port), "CFG OK SERVER PORT"),
                ("server save", "CFG OK SERVER SAVE"),
                ("wifi ssid " + config.ssid, "CFG OK SSID"),
                ("wifi password " + config.password, "CFG OK PASSWORD"),
                ("wifi save", "CFG OK SAVE"),
                (
                    "manage url " + management_endpoint(config.management_url, mac),
                    "CFG OK MANAGE FIELD",
                ),
                ("manage key " + key.hex(), "CFG OK MANAGE FIELD"),
                ("manage save", "CFG OK CONFIG"),
            ]
            for command, expected in commands:
                usb.command(command, expected)
            managed = fields(usb.command("manage status", "CFG MANAGE "))
            if managed.get("key_id") != key_id(key) or managed.get("enabled") != "true":
                raise ValueError("Nie potwierdzono zapisu zarządzania w NVS")
            self.log(
                "Zarządzanie USB: "
                + json.dumps(
                    {
                        k: managed.get(k)
                        for k in ("healthy", "busy", "enrolled", "enabled", "key_id", "phase")
                    },
                    ensure_ascii=False,
                )
            )
            self.stage("Test: świeży pomiar, czujniki, czas UTC i raport zarządzania (do 3 minut)")
            deadline = time.monotonic() + 180
            latest = None
            while time.monotonic() < deadline:
                # Keep reading the native USB console during the network test.
                # Otherwise kernel/device TX buffers fill while no command is active.
                usb.drain_output()
                latest = remote.call("probe", mac=mac)
                if ready_device(
                    latest.get("device"),
                    latest.get("management"),
                    key_id(key),
                    version,
                    since,
                    baseline_id,
                    config.external_sensor,
                ):
                    break
                time.sleep(3)
            else:
                device = (latest or {}).get("device") or {}
                status = device.get("status") or {}
                diagnostic = dict(wifi="unknown", tcp="unknown", management={})
                try:
                    diagnostic = usb_status(usb)
                except (OSError, RuntimeError):
                    self.log(
                        "Końcowa diagnostyka USB niedostępna; poniżej wynik odczytany z serwera"
                    )
                self.log(
                    "Stan testu: "
                    + json.dumps(
                        dict(
                            sht45=device.get("sht45_error"),
                            ds18b20=device.get("ds18b20_error"),
                            utc=status.get("utc_synchronized"),
                            flash=status.get("persistent_history"),
                            management_report=bool(
                                ((latest or {}).get("management") or {}).get("report")
                            ),
                            wifi=diagnostic["wifi"],
                            tcp=diagnostic["tcp"],
                        ),
                        ensure_ascii=False,
                    )
                )
                raise RuntimeError(
                    timeout_reason(latest or {}, diagnostic, config.external_sensor)
                    + " Konfiguracja jest zapisana; ponów bez wgrywania firmware."
                )
            if config.name:
                remote.call("probe", mac=mac, name=config.name)
            # Enable automatic OTA only after commissioning, so an update cannot reboot
            # the board halfway through enrollment or sensor validation.
            self.stage(
                "Testy pomiarów i zarządzania przeszły; włączanie automatycznego OTA przez USB"
            )
            try:
                configure_ota(usb, config.ota_url, True)
                ota = fields(usb.command("ota status", "CFG OTA "))
            except (OSError, RuntimeError) as error:
                raise RuntimeError(
                    "Testy pomiarów i zarządzania przeszły, ale nie potwierdzono końcowego zapisu OTA przez USB. "
                    "Sprawdź połączenie USB i ponów konfigurację bez wgrywania firmware."
                ) from error
            if ota.get("state") in ("disabled", "not_configured"):
                raise ValueError("Nie potwierdzono włączenia OTA")
            device = latest["device"]
            result = dict(
                mac=mac,
                firmware=version,
                name=config.name,
                ota="automatyczne, co 900 s",
                temperature_sht_c=device["temperature_sht_c"],
                humidity_rh=device["humidity_rh"],
                temperature_ds18_c=device["temperature_ds18_c"],
                external_sensor=(
                    "OK" if device.get("ds18b20_error") == "none" else "brak / niewymagany"
                ),
                management="raport potwierdzony",
                persistent_history=True,
                utc_synchronized=True,
            )
            with self.lock:
                self.state["result"] = result
            self.stage("Gotowe — odłącz płytkę i podłącz następną")
        except Exception as error:
            # Third-party errors (crypto/USB/SSH) must never echo credentials or key material.
            if isinstance(error, FileNotFoundError):
                missing = str(error.filename) if error.filename else "nieznana ścieżka"
                safe = f"Nie znaleziono pliku lub programu: {missing}"
            else:
                safe = (
                    str(error)
                    if isinstance(error, (ValueError, RuntimeError))
                    else type(error).__name__
                )
            for secret in (config.password, config.ssid):
                if secret:
                    safe = safe.replace(secret, "[ukryte]")
            if key:
                safe = safe.replace(key.hex(), "[ukryte]")
            with self.lock:
                self.state["error"] = safe
                self.state["stage"] = "Wymagana poprawka — przygotowanie nie zostało potwierdzone"
            self.log(safe)
        finally:
            try:
                if usb:
                    usb.close()
            except OSError:
                self.log("Port USB rozłączył się przy zamykaniu")
            if operation_lock:
                operation_lock.close()
            with self.lock:
                self.state["running"] = False


class AppServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, installer):
        super().__init__(("127.0.0.1", port), Handler)
        self.installer = installer
        self.token = secrets.token_urlsafe(32)
        self.origin = f"http://127.0.0.1:{self.server_port}"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # No request bodies, URLs, or credentials in access logs.

    def send(self, status, body, content_type="application/json; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        return (
            self.headers.get("Host") == urlsplit(self.server.origin).netloc
            and hmac.compare_digest(
                self.headers.get("X-Goldrop-Token", "").encode(), self.server.token.encode()
            )
            and self.headers.get("Origin", self.server.origin) == self.server.origin
        )

    def do_GET(self):
        if self.headers.get("Host") != urlsplit(self.server.origin).netloc:
            self.send(403, b"{}")
            return
        assets = {
            "/": ("index.html", "text/html; charset=utf-8"),
            "/app.js": ("app.js", "text/javascript; charset=utf-8"),
            "/style.css": ("style.css", "text/css; charset=utf-8"),
        }
        if self.path == "/favicon.ico":
            self.send(204, b"")
        elif self.path in assets:
            name, kind = assets[self.path]
            self.send(200, (ROOT / "tools/flash_web" / name).read_bytes(), kind)
        elif self.path in ("/api/ports", "/api/status") and self.authorized():
            try:
                data = (
                    serial_ports()
                    if self.path == "/api/ports"
                    else self.server.installer.snapshot()
                )
                self.send(200, json.dumps(data, ensure_ascii=False).encode())
            except OSError:
                self.send(500, b'{"error":"USB unavailable"}')
        else:
            self.send(403, b"{}")

    def do_POST(self):
        if not self.authorized():
            self.send(403, b"{}")
            return
        if self.path not in ("/api/start", "/api/check"):
            self.send(404, b"{}")
            return
        lengths = self.headers.get_all("Content-Length", [])
        if (
            self.headers.get("Transfer-Encoding")
            or len(lengths) != 1
            or not lengths[0].isdigit()
            or not 0 < int(lengths[0]) <= 8192
        ):
            self.send(400, b"{}")
            return
        try:
            body = json.loads(self.rfile.read(int(lengths[0])))
            config = Settings.parse(body)
            self.server.installer.start(config, self.path == "/api/check")
            self.send(202, b"{}")
        except (ValueError, TypeError, UnicodeError):
            # Validation exceptions can quote a malformed secret; keep response generic.
            self.send(
                400,
                json.dumps(
                    {"error": "Sprawdź formularz; może też trwać poprzednia operacja"}
                ).encode(),
            )


def main():
    parser = argparse.ArgumentParser(description="Lokalna aplikacja przygotowania płytek Goldrop")
    parser.add_argument(
        "--port", type=int, default=8765, help="Port lokalnej aplikacji (domyślnie 8765)"
    )
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    try:
        import serial
        import cryptography

        installer = Installer()
        server = AppServer(args.port, installer)
    except (ImportError, OSError) as error:
        print(
            f"Nie można uruchomić aplikacji: {type(error).__name__}. Sprawdź port i tools/requirements-management.txt",
            file=sys.stderr,
        )
        return 1
    address = server.origin + "/#" + server.token
    print("Otwórz aplikację: " + address, flush=True)
    print(
        "Pozostaw ten proces uruchomiony. Ctrl+C kończy aplikację po zakończeniu bieżącej operacji.",
        flush=True,
    )
    if not args.no_browser:
        threading.Timer(0.3, webbrowser.open, args=(address,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Zamykanie aplikacji; oczekiwanie na bieżącą operację…", flush=True)
    finally:
        server.server_close()
        if installer.worker:
            installer.worker.join()
    return 0


if __name__ == "__main__":
    sys.exit(main())
