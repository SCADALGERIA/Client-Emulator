"""
SCADALGERIA Client Emulator — Direct Firmware MQTTS desktop client

A small desktop tool that behaves like a Direct Firmware device / external
application. Paste the JSON produced by the platform

    Connections → (your connection) → Copy firmware configuration

supply the API-key secret separately, and the emulator will:

    1. Parse and validate the copied configuration (schema v2).
    2. List every Tag the Connection owns (Input and Output).
    3. Open MQTT 3.1.1 over TLS (MQTTS) with the copied CA certificate.
    4. Publish Input-tag telemetry (manually or on a timer, optionally simulated).
    5. Receive commands for Output tags, apply them locally, and answer with
       a command result.

Run:
    python -m pip install -r requirements.txt
    python scadalgeria_client_emulator.py

Only third-party dependencies: paho-mqtt and msgpack. The GUI is Tkinter,
which ships with the standard python.org installers for Windows and macOS
(Linux: install your distribution's python3-tk package).
"""


# ============================================================================
# STEP 1 OF 9 — IMPORTS
# ============================================================================

from __future__ import annotations

import json
import math
import os
import queue
import random
import secrets
import ssl
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from tkinter.scrolledtext import ScrolledText
except ImportError:  # pragma: no cover - depends on the local Python build
    tk = None  # The protocol core below stays importable for headless tests.

import msgpack
import paho.mqtt.client as mqtt


APP_NAME = "SCADALGERIA Client Emulator"
APP_VERSION = "1.0.0"


# ============================================================================
# STEP 2 OF 9 — COPIED CONFIGURATION (schema v2)
#
# Two copies of the same contract are accepted:
#
#   scadalgeria.direct-firmware.provisioning  v2   ("Copy firmware configuration")
#   scadalgeria.direct-firmware.connection    v2   (full firmware manifest)
#
# The copied JSON is authoritative for broker, TLS trust, MQTT username,
# topics, QoS, packet contract, telemetry policy and Tag list. The API-key
# secret is never part of it: it is typed into the emulator separately and is
# only used as the MQTT CONNECT password.
# ============================================================================

PROVISIONING_SCHEMA = "scadalgeria.direct-firmware.provisioning"
MANIFEST_SCHEMA = "scadalgeria.direct-firmware.connection"
SUPPORTED_DATA_TYPES = ("Float", "Integer", "Boolean", "String", "DateTime", "Json")
SUPPORTED_DIRECTIONS = ("Input", "Output")


class ConfigError(ValueError):
    """The pasted configuration cannot be used."""


@dataclass
class Tag:
    tag_id: str
    name: str
    address: str
    source_address: str | None
    data_type: str
    direction: str
    # Runtime state shown in the GUI
    value: Any = None
    quality: int = 192
    last_update: str = ""
    last_info: str = ""


@dataclass
class EmulatorConfig:
    schema: str
    tenant_id: str
    project_id: str
    source_id: str
    connection_id: str
    key_id: str
    host: str
    port: int
    transport: str
    ca_pem: str
    verify_hostname: bool
    username: str
    topic_telemetry: str
    topic_commands: str
    topic_command_results: str
    qos: dict
    packet_version: int
    max_packet_bytes: int
    batch_schema_version: int
    sustained_batches_per_second: float
    burst_capacity: int
    max_frames_per_batch: int
    runtime_policy: dict
    tags: list[Tag] = field(default_factory=list)
    revision: str = ""
    generated_at: str = ""
    description: str = ""
    enabled: bool | None = None

    @property
    def broker_url(self) -> str:
        return f"{self.transport}://{self.host}:{self.port}"


def _obj(value: Any, name: str) -> dict:
    if not isinstance(value, dict):
        raise ConfigError(f"'{name}' is missing or is not an object")
    return value


def _str(mapping: dict, key: str, name: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"'{name}.{key}' is missing or empty")
    return value


def _int(mapping: dict, key: str, name: str, default: int | None = None) -> int:
    value = mapping.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"'{name}.{key}' must be an integer")
    return value


def _contains_secret(value: Any) -> bool:
    """Defensive check mirroring the platform: a copy must never carry secrets."""
    if isinstance(value, list):
        return any(_contains_secret(item) for item in value)
    if not isinstance(value, dict):
        return False
    for key, child in value.items():
        lowered = key.lower()
        if lowered == "secrets":
            if isinstance(child, dict) and child.get("apiKeySecretIncluded", False) is not False:
                return True
            continue
        if lowered.endswith(("secret", "secretvalue", "privatekey", "sessionkey", "apikey", "password")):
            return True
        if _contains_secret(child):
            return True
    return False


def parse_configuration(text: str) -> EmulatorConfig:
    text = text.strip()
    if not text:
        raise ConfigError("Paste the copied firmware configuration JSON first")
    try:
        root = json.loads(text)
    except json.JSONDecodeError as error:
        raise ConfigError(f"Not valid JSON: {error.msg} (line {error.lineno}, column {error.colno})") from None
    root = _obj(root, "root")

    schema = root.get("schema")
    version = root.get("schemaVersion")
    if schema not in (PROVISIONING_SCHEMA, MANIFEST_SCHEMA):
        raise ConfigError(f"Unsupported schema '{schema}'. Expected '{PROVISIONING_SCHEMA}' or '{MANIFEST_SCHEMA}'.")
    if version == 1:
        raise ConfigError(
            "This is a legacy schemaVersion 1 configuration (plain TCP + HMAC/AES envelope). "
            "Copy the configuration again from the platform to get the current MQTTS schemaVersion 2."
        )
    if version != 2:
        raise ConfigError(f"Unsupported schemaVersion {version!r}; this emulator implements schemaVersion 2")
    if _contains_secret(root):
        raise ConfigError("The pasted JSON appears to contain secret material. Never paste API-key secrets into the configuration.")

    identity = _obj(root.get("identity"), "identity")
    mqtt_cfg = _obj(root.get("mqtt"), "mqtt")
    broker = _obj(mqtt_cfg.get("broker"), "mqtt.broker")
    tls = _obj(mqtt_cfg.get("tls"), "mqtt.tls")
    topics = _obj(mqtt_cfg.get("topics"), "mqtt.topics")
    qos = mqtt_cfg.get("qos") if isinstance(mqtt_cfg.get("qos"), dict) else {}
    authentication = _obj(root.get("authentication"), "authentication")
    packet = _obj(root.get("packet"), "packet")
    telemetry_policy = _obj(root.get("telemetryPolicy"), "telemetryPolicy")
    runtime_policy = root.get("runtimePolicy") if isinstance(root.get("runtimePolicy"), dict) else {}

    if schema == MANIFEST_SCHEMA:
        connection = _obj(root.get("connection"), "connection")
        source_id = _str(connection, "sourceId", "connection")
        connection_id = _str(connection, "connectionId", "connection")
        tag_contract = _obj(root.get("tagWireContract"), "tagWireContract")
        batch_schema_version = _int(tag_contract, "batchSchemaVersion", "tagWireContract", 1)
        description = connection.get("description") or ""
        enabled = connection.get("enabled")
        if enabled is False:
            raise ConfigError("This Connection is disabled on the platform; enable it before connecting")
    else:
        source_id = _str(identity, "sourceId", "identity")
        connection_id = _str(root, "connectionId", "root")
        batch_schema_version = _int(root, "batchSchemaVersion", "root", 1)
        description = ""
        enabled = None

    if mqtt_cfg.get("protocol") != "3.1.1" or mqtt_cfg.get("cleanSession") is not True:
        raise ConfigError("The copied contract must require MQTT 3.1.1 with cleanSession=true")
    transport = _str(broker, "transport", "mqtt.broker")
    if transport != "mqtts":
        raise ConfigError(f"Unsupported transport '{transport}'; schema v2 requires 'mqtts'")
    port = _int(broker, "port", "mqtt.broker")
    if not 1 <= port <= 65535:
        raise ConfigError("mqtt.broker.port is out of range")
    ca_pem = tls.get("caCertificatePem")
    if not isinstance(ca_pem, str) or "BEGIN CERTIFICATE" not in ca_pem:
        raise ConfigError("mqtt.tls.caCertificatePem is missing; the emulator needs the platform CA to verify the broker")
    if authentication.get("scheme") != "CONNECT-Password":
        raise ConfigError(f"Unsupported authentication scheme '{authentication.get('scheme')}'")
    if packet.get("encoding") != "MessagePack" or packet.get("schemaVersion") != 2:
        raise ConfigError("Unsupported packet contract; expected MessagePack packet schemaVersion 2")

    tags: list[Tag] = []
    seen: set[str] = set()
    raw_tags = root.get("tags")
    if not isinstance(raw_tags, list):
        raise ConfigError("'tags' must be an array")
    for index, raw in enumerate(raw_tags):
        raw = _obj(raw, f"tags[{index}]")
        address = _str(raw, "address", f"tags[{index}]")
        data_type = raw.get("dataType")
        direction = raw.get("direction")
        if data_type not in SUPPORTED_DATA_TYPES:
            raise ConfigError(f"Tag '{address}' has unsupported dataType '{data_type}'")
        if direction not in SUPPORTED_DIRECTIONS:
            raise ConfigError(f"Tag '{address}' has unsupported direction '{direction}'")
        if address in seen:
            raise ConfigError(f"Tag address '{address}' appears more than once")
        seen.add(address)
        tags.append(Tag(
            tag_id=str(raw.get("tagId") or ""),
            name=str(raw.get("name") or address),
            address=address,
            source_address=raw.get("sourceAddress"),
            data_type=data_type,
            direction=direction,
            value=default_value(data_type),
        ))

    return EmulatorConfig(
        schema=f"{schema} v{version}",
        tenant_id=_str(identity, "tenantId", "identity"),
        project_id=_str(identity, "projectId", "identity"),
        source_id=source_id,
        connection_id=connection_id,
        key_id=_str(identity, "keyId", "identity"),
        host=_str(broker, "host", "mqtt.broker"),
        port=port,
        transport=transport,
        ca_pem=ca_pem,
        verify_hostname=tls.get("verifyHostname", True) is not False,
        username=_str(mqtt_cfg, "username", "mqtt"),
        topic_telemetry=_str(topics, "telemetry", "mqtt.topics"),
        topic_commands=_str(topics, "commands", "mqtt.topics"),
        topic_command_results=_str(topics, "commandResults", "mqtt.topics"),
        qos={name: int(qos.get(name, 1)) for name in ("telemetry", "commands", "commandResults")},
        packet_version=2,
        max_packet_bytes=_int(packet, "maximumBytes", "packet", 1048576),
        batch_schema_version=batch_schema_version,
        sustained_batches_per_second=float(telemetry_policy.get("sustainedBatchesPerSecond", 1)),
        burst_capacity=int(telemetry_policy.get("burstCapacity", 1)),
        max_frames_per_batch=int(telemetry_policy.get("maxOrdinaryFramesPerBatch", 50)),
        runtime_policy=dict(runtime_policy),
        tags=tags,
        revision=str(root.get("configurationRevision", "")),
        generated_at=str(root.get("generatedAtUtc", "")),
        description=str(description),
        enabled=enabled,
    )


# ============================================================================
# STEP 3 OF 9 — TAG VALUES PER DATA TYPE
#
#   TagFrameDto = [ Address, ValNum|null, ValStr|null, TsUnixMs, Quality ]
#
#   Float     -> ValNum
#   Integer   -> ValNum (integral)
#   Boolean   -> ValNum 0 or 1
#   String    -> ValStr
#   DateTime  -> ValStr (ISO-8601 UTC timestamp)
#   Json      -> ValStr (valid JSON text)
#
# Exactly one of ValNum / ValStr is set. Quality: 192 Good, 64 Uncertain, 0 Bad.
# ============================================================================

QUALITY_GOOD, QUALITY_UNCERTAIN, QUALITY_BAD = 192, 64, 0
QUALITY_NAMES = {QUALITY_GOOD: "Good", QUALITY_UNCERTAIN: "Uncertain", QUALITY_BAD: "Bad"}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def default_value(data_type: str) -> Any:
    return {
        "Float": 0.0, "Integer": 0, "Boolean": False, "String": "",
        "DateTime": utc_now_iso(), "Json": "{}",
    }[data_type]


def coerce_value(data_type: str, raw: Any) -> Any:
    """Convert user/command input to the Python value stored for a Tag."""
    if data_type == "Boolean":
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)) and raw in (0, 1):
            return bool(raw)
        text = str(raw).strip().lower()
        if text in ("1", "true", "on", "yes"):
            return True
        if text in ("0", "false", "off", "no"):
            return False
        raise ValueError("Boolean accepts true/false or 1/0")
    if data_type == "Integer":
        if isinstance(raw, bool):
            raise ValueError("Integer expects a whole number")
        number = float(raw)
        if not math.isfinite(number) or number != int(number):
            raise ValueError("Integer expects a whole number")
        return int(number)
    if data_type == "Float":
        if isinstance(raw, bool):
            raise ValueError("Float expects a number")
        number = float(raw)
        if not math.isfinite(number):
            raise ValueError("Float must be finite")
        return number
    if data_type == "DateTime":
        if isinstance(raw, datetime):
            stamp = raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
        else:
            stamp = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    if data_type == "Json":
        text = raw if isinstance(raw, str) else json.dumps(raw, separators=(",", ":"))
        json.loads(text)  # must be valid JSON
        return text
    return str(raw)  # String


def build_tag_frame(tag: Tag) -> list:
    if tag.data_type in ("Float", "Integer", "Boolean"):
        val_num, val_str = float(tag.value), None
    else:
        val_num, val_str = None, str(tag.value)
    # TsUnixMs=0 asks the platform to stamp the capture time on admission.
    return [tag.address, val_num, val_str, 0, int(tag.quality)]


def display_value(tag: Tag) -> str:
    if tag.value is None:
        return ""
    if tag.data_type == "Boolean":
        return "1 (true)" if tag.value else "0 (false)"
    if tag.data_type == "Float":
        return f"{tag.value:.4g}"
    return str(tag.value)


class Simulator:
    """Produces plausible changing values for Input tags."""

    def __init__(self) -> None:
        self.started = time.monotonic()

    def next_value(self, tag: Tag) -> Any:
        t = time.monotonic() - self.started
        phase = (sum(map(ord, tag.address)) % 360) * math.pi / 180
        if tag.data_type == "Boolean":
            return not bool(tag.value)
        if tag.data_type == "Float":
            return round(50 + 40 * math.sin(t / 10 + phase) + random.uniform(-1, 1), 3)
        if tag.data_type == "Integer":
            return int(tag.value or 0) + 1
        if tag.data_type == "DateTime":
            return utc_now_iso()
        if tag.data_type == "Json":
            return json.dumps({"emulated": True, "t": round(t, 1)}, separators=(",", ":"))
        return f"emulated {utc_now_iso()}"


# ============================================================================
# STEP 4 OF 9 — DURABLE SEQUENCE STATE
#
# Every packet carries a device→platform Sequence that must strictly increase
# for the source, across reconnects and restarts. The emulator persists it per
# (keyId, sourceId) and never goes below the current Unix time in ms, so a
# fresh install or a second machine still moves forward.
# ============================================================================

STATE_DIR = Path.home() / ".scadalgeria-client-emulator"
STATE_FILE = STATE_DIR / "state.json"
MAX_CACHED_RESULTS = 128


class SequenceStore:
    def __init__(self, key_id: str, source_id: str) -> None:
        self.key = f"{key_id}:{source_id}"
        self.lock = threading.Lock()
        self.state = self._load()

    @staticmethod
    def _load() -> dict:
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return {}

    def _save(self) -> None:
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            temporary = STATE_FILE.with_suffix(".tmp")
            temporary.write_text(json.dumps(self.state, separators=(",", ":")), encoding="utf-8")
            os.replace(temporary, STATE_FILE)
        except OSError:
            pass  # The time floor in next() still keeps Sequence moving forward.

    def next(self) -> int:
        with self.lock:
            entry = self.state.setdefault(self.key, {})
            value = max(int(entry.get("seq", 0)) + 1, time.time_ns() // 1_000_000)
            entry["seq"] = value
            self._save()  # persist BEFORE use: skipping is safe, reusing is not
            return value

    def cached_result(self, command_id: str):
        with self.lock:
            return self.state.get(self.key, {}).get("results", {}).get(command_id)

    def remember_result(self, command_id: str, result: list) -> None:
        with self.lock:
            results = self.state.setdefault(self.key, {}).setdefault("results", {})
            results[command_id] = result
            while len(results) > MAX_CACHED_RESULTS:
                results.pop(next(iter(results)))
            self._save()


# ============================================================================
# STEP 5 OF 9 — PACKET CODEC (MessagePack, packet schemaVersion 2)
#
#   Packet = [ Version=2, Sequence:uint64, TransmitTimestampUnixMs:uint64, Body ]
#
# Body is native MessagePack (not bytes):
#   telemetry      -> TagFrameBatchDto  = [ Frames, TraceId|null, 1 ]
#   commands       -> CommandDto        = [ Id, TagAddress, Value, Timestamp,
#                                           Expiry, LeasedUntil|null, TraceId|null,
#                                           RequiresConfirmation, Confirmed, 2 ]
#   commandResults -> CommandResultDto  = [ CommandId, Success, Error|null, Data|null, 1 ]
# TLS protects the transport; the identity comes from the authenticated session.
# ============================================================================


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def encode_packet(body: list, sequence: int, max_bytes: int) -> bytes:
    payload = msgpack.packb([2, sequence, now_ms(), body], use_bin_type=True)
    if len(payload) > max_bytes:
        raise ValueError(f"Packet is {len(payload)} bytes; the copied limit is {max_bytes}")
    return payload


def decode_packet(payload: bytes, max_bytes: int) -> tuple[int, int, Any]:
    if not payload or len(payload) > max_bytes:
        raise ValueError("Packet is empty or exceeds the copied size limit")
    packet = msgpack.unpackb(payload, raw=False, timestamp=3, strict_map_key=False)
    if not isinstance(packet, list) or len(packet) != 4 or packet[0] != 2:
        raise ValueError("Unsupported packet structure or version")
    sequence, timestamp, body = packet[1], packet[2], packet[3]
    if not isinstance(sequence, int) or sequence <= 0 or not isinstance(timestamp, int) or timestamp <= 0:
        raise ValueError("Packet requires a positive Sequence and TransmitTimestampUnixMs")
    if body is None:
        raise ValueError("Packet body is missing")
    return sequence, timestamp, body


class TokenBucket:
    """Client-side respect for telemetryPolicy (sustained rate + burst)."""

    def __init__(self, rate: float, burst: int) -> None:
        self.rate = max(rate, 0.01)
        self.capacity = max(burst, 1)
        self.tokens = float(self.capacity)
        self.updated = time.monotonic()
        self.lock = threading.Lock()

    def try_take(self) -> bool:
        with self.lock:
            current = time.monotonic()
            self.tokens = min(self.capacity, self.tokens + (current - self.updated) * self.rate)
            self.updated = current
            if self.tokens >= 1:
                self.tokens -= 1
                return True
            return False


# ============================================================================
# STEP 6 OF 9 — MQTTS SESSION
#
#   MQTT 3.1.1, CleanSession=true, unique ClientId per running instance,
#   username = copied mqtt.username, password = API-key secret,
#   TLS 1.2+ verified against the copied CA with hostname verification.
#
# Paho runs its network loop on a background thread; every event is handed
# to the GUI through a queue so Tkinter is only touched from its own thread.
# ============================================================================


def create_client_id() -> str:
    return "emulator-" + secrets.token_hex(8)


def build_tls_context(config: EmulatorConfig) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = config.verify_hostname
    context.verify_mode = ssl.CERT_REQUIRED
    try:
        context.load_verify_locations(cadata=config.ca_pem)
    except ssl.SSLError as error:
        raise ConfigError(f"The copied CA certificate could not be loaded: {error}") from None
    return context


# Paho 2 reports MQTT 3.1.1 CONNACK codes using their MQTT 5 equivalents.
CONNACK_HINTS = {
    132: "unacceptable protocol version (MQTT 3.1.1 required)",
    133: "client identifier rejected",
    136: "server unavailable (maintenance or connect rate limit; retry later)",
    134: "bad username or password (check the API-key secret belongs to the copied keyId)",
    135: "not authorized (key revoked/expired, wrong source, missing scope or IP allowlist)",
}
FATAL_CONNACK = (132, 133, 134, 135)


class DeviceSession:
    def __init__(self, config: EmulatorConfig, api_key: str, events: queue.Queue) -> None:
        self.config = config
        self.events = events
        self.client_id = create_client_id()
        self.sequence = SequenceStore(config.key_id, config.source_id)
        self.bucket = TokenBucket(config.sustained_batches_per_second, config.burst_capacity)
        self.ready = threading.Event()
        self.command_mid: int | None = None
        self.auto_accept = True
        self.stopping = False

        self.client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=self.client_id,
            protocol=mqtt.MQTTv311,
            clean_session=True,
        )
        self.client.username_pw_set(config.username, password=api_key)
        self.client.tls_set_context(build_tls_context(config))
        self.client.reconnect_delay_set(min_delay=2, max_delay=60)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_subscribe = self._on_subscribe
        self.client.on_message = self._on_message

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        """Open the first connection on a worker thread so DNS/TCP/TLS errors reach the GUI."""
        self.emit("status", "connecting", f"Connecting to {self.config.broker_url} as {self.client_id}")
        threading.Thread(target=self._first_connect, daemon=True).start()

    def _first_connect(self) -> None:
        try:
            self.client.connect(self.config.host, self.config.port, keepalive=60)
        except ssl.SSLCertVerificationError as error:
            self.emit("fatal", f"TLS verification failed: {str(error.verify_message or error).rstrip('.')}. "
                               "The broker certificate does not match the copied CA/host.")
            return
        except (ssl.SSLError, OSError) as error:
            self.emit("fatal", f"Cannot reach {self.config.broker_url}: {error}")
            return
        if self.stopping:
            self.client.disconnect()
            return
        self.client.loop_start()  # also owns automatic reconnect with backoff from now on

    def stop(self) -> None:
        self.stopping = True
        self.ready.clear()
        try:
            self.client.disconnect()
        except Exception:
            pass
        finally:
            self.client.loop_stop()

    def emit(self, kind: str, *payload: Any) -> None:
        self.events.put((kind, payload))

    # -- paho callbacks (network thread) -------------------------------------

    def _on_connect(self, client, _userdata, _flags, reason_code, _properties) -> None:
        if reason_code.is_failure:
            value = int(getattr(reason_code, "value", -1))
            hint = CONNACK_HINTS.get(value, str(reason_code))
            if value in FATAL_CONNACK:
                # Credentials/identity will not fix themselves; do not hammer the broker.
                self.stopping = True
                self.emit("fatal", f"CONNECT rejected: {hint}")
                client.disconnect()
            else:
                self.emit("status", "error", f"CONNECT rejected: {hint}; retrying with backoff")
            return
        self.emit("status", "connected", "TLS + MQTT CONNECT accepted; subscribing to commands")
        result, self.command_mid = client.subscribe(self.config.topic_commands, qos=self.config.qos["commands"])
        if result != mqtt.MQTT_ERR_SUCCESS:
            self.emit("log", "error", f"Command subscription failed locally ({result})")

    def _on_subscribe(self, _client, _userdata, mid, reason_codes, _properties) -> None:
        if mid != self.command_mid:
            return
        if not reason_codes or reason_codes[0].is_failure:
            self.emit("status", "error", "Broker refused the command subscription (check the key has commands:read)")
            return
        self.ready.set()
        self.emit("status", "ready", f"Session ready — commands subscribed (QoS {int(reason_codes[0].value)})")

    def _on_disconnect(self, _client, _userdata, _flags, reason_code, _properties) -> None:
        self.ready.clear()
        if self.stopping:
            self.emit("status", "disconnected", "Disconnected")
        else:
            self.emit("status", "reconnecting", f"Connection lost ({reason_code}); reconnecting with backoff")

    def _on_message(self, client, _userdata, message) -> None:
        if message.topic != self.config.topic_commands:
            return
        try:
            self._handle_command(message.payload)
        except Exception as error:  # never let a bad packet kill the network thread
            self.emit("log", "error", f"Command packet rejected: {error}")

    # -- telemetry -----------------------------------------------------------

    def publish_tags(self, tags: list[Tag]) -> int:
        """Publish frames for the given tags, split by the copied batch limit. Returns batches sent."""
        if not self.ready.is_set():
            raise RuntimeError("Not connected")
        sent = 0
        size = max(self.config.max_frames_per_batch, 1)
        for start in range(0, len(tags), size):
            chunk = tags[start:start + size]
            if not self.bucket.try_take():
                raise RuntimeError(
                    f"Telemetry rate limit reached ({self.config.sustained_batches_per_second:g} batch/s, "
                    f"burst {self.config.burst_capacity}); {len(tags) - start} frame(s) not sent"
                )
            batch = [[build_tag_frame(tag) for tag in chunk], None, self.config.batch_schema_version]
            self._publish(self.config.topic_telemetry, batch, self.config.qos["telemetry"])
            sent += 1
        return sent

    def _publish(self, topic: str, body: list, qos: int) -> None:
        payload = encode_packet(body, self.sequence.next(), self.config.max_packet_bytes)
        info = self.client.publish(topic, payload, qos=qos, retain=False)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            raise RuntimeError(f"MQTT publish failed locally ({mqtt.error_string(info.rc)})")

    # ========================================================================
    # STEP 7 OF 9 — COMMANDS FOR OUTPUT TAGS
    #
    # Validate → deduplicate by Id → apply to the emulated Output tag →
    # publish CommandResultDto. QoS 1 means redelivery is normal: a cached
    # final result is re-sent instead of applying the command twice.
    # ========================================================================

    def _handle_command(self, payload: bytes) -> None:
        _seq, _ts, command = decode_packet(payload, self.config.max_packet_bytes)
        if not isinstance(command, list) or not command or not isinstance(command[0], str) or not command[0]:
            raise ValueError("CommandDto without a valid Id")
        command_id = command[0]

        cached = self.sequence.cached_result(command_id)
        if cached is not None:
            self.emit("log", "info", f"Redelivered command {command_id}; re-sending cached result")
            self._publish(self.config.topic_command_results, cached, self.config.qos["commandResults"])
            return

        address = command[1] if len(command) > 1 else None
        raw_value = command[2] if len(command) > 2 else None
        try:
            applied = self._validate_command(command)
            result = [command_id, True, None, json.dumps({"appliedValue": applied}), 1]
            outcome = f"applied {applied!r}"
        except Exception as error:
            applied = None
            result = [command_id, False, str(error)[:256], None, 1]
            outcome = f"rejected: {error}"

        self.sequence.remember_result(command_id, result)
        self._publish(self.config.topic_command_results, result, self.config.qos["commandResults"])
        self.emit("command", command_id, address, raw_value, result[1], outcome, applied)

    def _validate_command(self, command: list) -> Any:
        if len(command) != 10:
            raise ValueError("CommandDto must contain exactly 10 fields")
        _id, address, value, _stamp, expiry, _leased, _trace, requires_confirmation, confirmed, schema = command
        if schema != 2:
            raise ValueError(f"Unsupported CommandDto schema version {schema}")
        if not isinstance(expiry, int) or expiry <= int(time.time()):
            raise ValueError("Command expired")
        if requires_confirmation is True and confirmed is not True:
            raise ValueError("Command requires operator confirmation")
        tag = next((t for t in self.config.tags if t.address == address), None)
        if tag is None:
            raise ValueError(f"Unknown tag address '{address}'")
        if tag.direction != "Output":
            raise ValueError(f"Tag '{address}' is an Input; only Output tags accept commands")
        if not self.auto_accept:
            raise ValueError("Rejected by emulator operator (auto-accept is off)")
        return coerce_value(tag.data_type, value)


# ============================================================================
# STEP 8 OF 9 — GRAPHICAL USER INTERFACE
# ============================================================================

STATUS_COLORS = {
    "idle": "#6b7280", "connecting": "#d97706", "connected": "#d97706", "reconnecting": "#d97706",
    "ready": "#059669", "error": "#dc2626", "disconnected": "#6b7280",
}

SAMPLE_HINT = (
    "Paste the JSON from the platform here:\n"
    "  Connections → your Direct Firmware connection → Copy firmware configuration\n\n"
    "Then type the API-key secret above and click Connect.\n"
    "The secret is never stored and never written to the configuration."
)


class EmulatorApp:
    def __init__(self, root: "tk.Tk") -> None:
        self.root = root
        self.events: queue.Queue = queue.Queue()
        self.config: EmulatorConfig | None = None
        self.session: DeviceSession | None = None
        self.simulator = Simulator()
        self.auto_job: str | None = None
        self.tags_by_iid: dict[str, Tag] = {}

        root.title(f"{APP_NAME} {APP_VERSION}")
        root.geometry("1180x760")
        root.minsize(960, 600)
        self._build_ui()
        self._show_hint()
        root.after(100, self._drain_events)
        root.protocol("WM_DELETE_WINDOW", self._on_close)

    # -- layout --------------------------------------------------------------

    def _build_ui(self) -> None:
        style = ttk.Style(self.root)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("Treeview", rowheight=24)
        style.configure("Header.TLabel", font=("TkDefaultFont", 11, "bold"))

        bar = ttk.Frame(self.root, padding=(10, 8))
        bar.pack(fill="x")
        ttk.Button(bar, text="Open JSON…", command=self._open_file).pack(side="left")
        ttk.Button(bar, text="Paste", command=self._paste_clipboard).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Load configuration", command=self._load_config).pack(side="left", padx=(6, 14))

        ttk.Label(bar, text="API-key secret:").pack(side="left")
        self.api_key = tk.StringVar()
        self.key_entry = ttk.Entry(bar, textvariable=self.api_key, show="•", width=34)
        self.key_entry.pack(side="left", padx=(6, 4))
        self.show_key = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="Show", variable=self.show_key,
                        command=lambda: self.key_entry.configure(show="" if self.show_key.get() else "•")).pack(side="left")

        self.connect_btn = ttk.Button(bar, text="Connect", command=self._connect)
        self.connect_btn.pack(side="left", padx=(14, 0))
        self.disconnect_btn = ttk.Button(bar, text="Disconnect", command=self._disconnect, state="disabled")
        self.disconnect_btn.pack(side="left", padx=(6, 0))

        status = ttk.Frame(self.root, padding=(10, 0, 10, 6))
        status.pack(fill="x")
        self.status_dot = tk.Label(status, text="●", fg=STATUS_COLORS["idle"], font=("TkDefaultFont", 14))
        self.status_dot.pack(side="left", padx=(0, 4))
        self.status_text = ttk.Label(status, text="No configuration loaded")
        self.status_text.pack(side="left", fill="x", expand=True)

        paned = ttk.PanedWindow(self.root, orient="horizontal")
        paned.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        # Left: configuration text + summary
        left = ttk.Frame(paned)
        paned.add(left, weight=2)
        ttk.Label(left, text="Firmware configuration (JSON)", style="Header.TLabel").pack(anchor="w")
        self.config_text = ScrolledText(left, height=14, wrap="none", font=("TkFixedFont", 9), undo=True)
        self.config_text.pack(fill="both", expand=True, pady=(4, 8))
        ttk.Label(left, text="Connection summary", style="Header.TLabel").pack(anchor="w")
        self.summary = ttk.Treeview(left, columns=("value",), show="tree", height=12)
        self.summary.column("#0", width=150, stretch=False)
        self.summary.column("value", width=300)
        self.summary.pack(fill="both", expand=False, pady=(4, 0))

        # Right: notebook with tags / commands / log
        right = ttk.Frame(paned)
        paned.add(right, weight=3)
        notebook = ttk.Notebook(right)
        notebook.pack(fill="both", expand=True)
        notebook.add(self._build_tags_tab(notebook), text="Tags")
        notebook.add(self._build_commands_tab(notebook), text="Commands")
        notebook.add(self._build_log_tab(notebook), text="Log")

    def _build_tags_tab(self, parent) -> "ttk.Frame":
        frame = ttk.Frame(parent, padding=6)

        top = ttk.Frame(frame)
        top.pack(fill="x")
        ttk.Label(top, text="Filter:").pack(side="left")
        self.filter_var = tk.StringVar()
        self.filter_var.trace_add("write", lambda *_: self._refresh_tags())
        ttk.Entry(top, textvariable=self.filter_var, width=24).pack(side="left", padx=(4, 10))
        self.direction_filter = tk.StringVar(value="All")
        ttk.Combobox(top, textvariable=self.direction_filter, values=("All", "Input", "Output"),
                     state="readonly", width=8).pack(side="left")
        self.direction_filter.trace_add("write", lambda *_: self._refresh_tags())
        self.tag_count = ttk.Label(top, text="")
        self.tag_count.pack(side="right")

        body = ttk.Frame(frame)
        body.pack(fill="both", expand=True, pady=6)
        columns = ("name", "address", "type", "direction", "value", "quality", "updated", "info")
        self.tag_tree = ttk.Treeview(body, columns=columns, show="headings", selectmode="extended")
        for column, title, width in (
            ("name", "Name", 110), ("address", "Address", 95), ("type", "Type", 64),
            ("direction", "Direction", 70), ("value", "Value", 90), ("quality", "Quality", 64),
            ("updated", "Updated", 68), ("info", "Last event", 110),
        ):
            self.tag_tree.heading(column, text=title)
            self.tag_tree.column(column, width=width, stretch=column in ("name", "address", "value", "info"))
        self.tag_tree.tag_configure("Output", background="#eef2ff")
        scroll = ttk.Scrollbar(body, orient="vertical", command=self.tag_tree.yview)
        self.tag_tree.configure(yscrollcommand=scroll.set)
        self.tag_tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.tag_tree.bind("<<TreeviewSelect>>", lambda _e: self._on_tag_selected())

        editor = ttk.LabelFrame(frame, text="Selected Input tag", padding=6)
        editor.pack(fill="x")
        ttk.Label(editor, text="Value:").grid(row=0, column=0, sticky="w")
        self.value_var = tk.StringVar()
        ttk.Entry(editor, textvariable=self.value_var, width=30).grid(row=0, column=1, padx=4, sticky="we")
        ttk.Label(editor, text="Quality:").grid(row=0, column=2, sticky="w", padx=(8, 0))
        self.quality_var = tk.StringVar(value="Good")
        ttk.Combobox(editor, textvariable=self.quality_var, values=("Good", "Uncertain", "Bad"),
                     state="readonly", width=10).grid(row=0, column=3, padx=4)
        ttk.Button(editor, text="Set & publish selected", command=self._publish_selected).grid(row=0, column=4, padx=4)
        ttk.Button(editor, text="Publish all inputs", command=self._publish_all_inputs).grid(row=0, column=5, padx=4)
        editor.columnconfigure(1, weight=1)

        auto = ttk.Frame(editor)
        auto.grid(row=1, column=0, columnspan=6, sticky="w", pady=(6, 0))
        self.auto_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(auto, text="Auto-publish inputs every", variable=self.auto_var,
                        command=self._toggle_auto).pack(side="left")
        self.period_var = tk.StringVar(value="5")
        ttk.Spinbox(auto, from_=1, to=3600, textvariable=self.period_var, width=5).pack(side="left", padx=4)
        ttk.Label(auto, text="s").pack(side="left")
        self.simulate_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(auto, text="Simulate changing values", variable=self.simulate_var).pack(side="left", padx=(14, 0))
        return frame

    def _build_commands_tab(self, parent) -> "ttk.Frame":
        frame = ttk.Frame(parent, padding=6)
        options = ttk.Frame(frame)
        options.pack(fill="x")
        self.accept_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(options, text="Auto-accept valid commands (untick to reply with a failure result)",
                        variable=self.accept_var, command=self._sync_accept).pack(side="left")
        self.echo_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(options, text="Report applied output back as telemetry",
                        variable=self.echo_var).pack(side="left", padx=(14, 0))
        columns = ("time", "id", "address", "value", "result")
        self.command_tree = ttk.Treeview(frame, columns=columns, show="headings")
        for column, title, width in (("time", "Received", 90), ("id", "Command Id", 220), ("address", "Tag", 140),
                                     ("value", "Value", 100), ("result", "Result", 260)):
            self.command_tree.heading(column, text=title)
            self.command_tree.column(column, width=width, stretch=column in ("id", "result"))
        self.command_tree.tag_configure("fail", foreground="#b91c1c")
        self.command_tree.pack(fill="both", expand=True, pady=6)
        return frame

    def _build_log_tab(self, parent) -> "ttk.Frame":
        frame = ttk.Frame(parent, padding=6)
        self.log_text = ScrolledText(frame, height=10, wrap="word", state="disabled", font=("TkFixedFont", 9))
        self.log_text.pack(fill="both", expand=True)
        self.log_text.tag_configure("error", foreground="#b91c1c")
        self.log_text.tag_configure("ok", foreground="#047857")
        ttk.Button(frame, text="Clear log", command=self._clear_log).pack(anchor="e", pady=(6, 0))
        return frame

    # -- configuration -------------------------------------------------------

    def _show_hint(self) -> None:
        self.config_text.insert("1.0", SAMPLE_HINT)
        self.config_text.configure(foreground="#6b7280")
        self.hint_active = True

        def clear_hint(_event=None):
            if self.hint_active:
                self.config_text.delete("1.0", "end")
                self.config_text.configure(foreground="black")
                self.hint_active = False
        self.config_text.bind("<FocusIn>", clear_hint)
        self._clear_hint = clear_hint

    def _set_config_text(self, text: str) -> None:
        self._clear_hint()
        self.config_text.delete("1.0", "end")
        self.config_text.insert("1.0", text)
        self._load_config()

    def _open_file(self) -> None:
        path = filedialog.askopenfilename(title="Open firmware configuration",
                                          filetypes=(("JSON", "*.json"), ("All files", "*.*")))
        if path:
            try:
                self._set_config_text(Path(path).read_text(encoding="utf-8"))
            except OSError as error:
                messagebox.showerror(APP_NAME, f"Cannot read file: {error}")

    def _paste_clipboard(self) -> None:
        try:
            self._set_config_text(self.root.clipboard_get())
        except tk.TclError:
            messagebox.showwarning(APP_NAME, "The clipboard is empty or does not contain text")

    def _load_config(self) -> None:
        if self.session is not None:
            messagebox.showinfo(APP_NAME, "Disconnect before loading another configuration")
            return
        text = "" if self.hint_active else self.config_text.get("1.0", "end")
        try:
            config = parse_configuration(text)
        except ConfigError as error:
            self.config = None
            self._populate_summary(None)
            self._refresh_tags()
            self._set_status("error", f"Configuration rejected: {error}")
            self.log("error", f"Configuration rejected: {error}")
            return
        self.config = config
        self._populate_summary(config)
        self._refresh_tags()
        inputs = sum(1 for t in config.tags if t.direction == "Input")
        self._set_status("idle", f"Loaded '{config.source_id}' — {len(config.tags)} tag(s) "
                                 f"({inputs} input, {len(config.tags) - inputs} output). Enter the API key and Connect.")
        self.log("ok", f"Configuration loaded: {config.schema}, broker {config.broker_url}, {len(config.tags)} tag(s)")

    def _populate_summary(self, config: EmulatorConfig | None) -> None:
        self.summary.delete(*self.summary.get_children())
        if config is None:
            return
        rows = [
            ("Schema", config.schema),
            ("Broker", config.broker_url),
            ("TLS", f"TLS 1.2+, CA from copy, hostname check {'on' if config.verify_hostname else 'off'}"),
            ("Source ID", config.source_id),
            ("Connection ID", config.connection_id),
            ("Tenant / Project", f"{config.tenant_id} / {config.project_id}"),
            ("API key ID", config.key_id),
            ("MQTT username", config.username),
            ("Telemetry topic", config.topic_telemetry),
            ("Commands topic", config.topic_commands),
            ("Results topic", config.topic_command_results),
            ("Telemetry policy", f"{config.sustained_batches_per_second:g} batch/s, burst {config.burst_capacity}, "
                                 f"≤{config.max_frames_per_batch} frames/batch"),
        ]
        if config.runtime_policy:
            rows.append(("Runtime policy", ", ".join(f"{k}={v}" for k, v in config.runtime_policy.items())))
        if config.revision:
            rows.append(("Revision", config.revision))
        if config.generated_at:
            rows.append(("Generated", config.generated_at))
        for label, value in rows:
            self.summary.insert("", "end", text=label, values=(value,))

    # -- tags ----------------------------------------------------------------

    def _refresh_tags(self) -> None:
        selected = {self.tags_by_iid[i].address for i in self.tag_tree.selection() if i in self.tags_by_iid}
        self.tag_tree.delete(*self.tag_tree.get_children())
        self.tags_by_iid.clear()
        if self.config is None:
            self.tag_count.configure(text="")
            return
        needle = self.filter_var.get().strip().lower()
        direction = self.direction_filter.get()
        shown = 0
        for tag in self.config.tags:
            if direction != "All" and tag.direction != direction:
                continue
            if needle and needle not in tag.name.lower() and needle not in tag.address.lower():
                continue
            iid = self.tag_tree.insert("", "end", values=self._tag_row(tag), tags=(tag.direction,))
            self.tags_by_iid[iid] = tag
            if tag.address in selected:
                self.tag_tree.selection_add(iid)
            shown += 1
        self.tag_count.configure(text=f"{shown} of {len(self.config.tags)} tag(s)")

    @staticmethod
    def _tag_row(tag: Tag) -> tuple:
        return (tag.name, tag.address, tag.data_type, tag.direction, display_value(tag),
                QUALITY_NAMES.get(tag.quality, tag.quality), tag.last_update, tag.last_info)

    def _update_tag_rows(self, tags: list[Tag]) -> None:
        wanted = {id(tag) for tag in tags}
        for iid, tag in self.tags_by_iid.items():
            if id(tag) in wanted:
                self.tag_tree.item(iid, values=self._tag_row(tag))

    def _selected_tags(self) -> list[Tag]:
        return [self.tags_by_iid[i] for i in self.tag_tree.selection() if i in self.tags_by_iid]

    def _on_tag_selected(self) -> None:
        tags = self._selected_tags()
        if len(tags) == 1:
            tag = tags[0]
            self.value_var.set("" if tag.value is None else
                               ("1" if tag.value is True else "0" if tag.value is False else str(tag.value)))
            self.quality_var.set(QUALITY_NAMES.get(tag.quality, "Good"))

    def _publish_selected(self) -> None:
        tags = [t for t in self._selected_tags() if t.direction == "Input"]
        if not tags:
            messagebox.showinfo(APP_NAME, "Select one or more Input tags first (Output tags are driven by commands)")
            return
        quality = {v: k for k, v in QUALITY_NAMES.items()}[self.quality_var.get()]
        try:
            for tag in tags:
                tag.value = coerce_value(tag.data_type, self.value_var.get())
                tag.quality = quality
        except (ValueError, TypeError) as error:
            messagebox.showerror(APP_NAME, f"Invalid value for {tags[0].data_type}: {error}")
            return
        self._publish(tags)

    def _publish_all_inputs(self) -> None:
        if self.config:
            self._publish([t for t in self.config.tags if t.direction == "Input"])

    def _publish(self, tags: list[Tag]) -> bool:
        if not tags:
            self.log("info", "No Input tags to publish")
            return False
        if self.session is None or not self.session.ready.is_set():
            self.log("error", "Not connected — connect before publishing")
            self._set_status_flash("Not connected")
            return False
        try:
            batches = self.session.publish_tags(tags)
        except Exception as error:
            self.log("error", f"Publish failed: {error}")
            return False
        stamp = time.strftime("%H:%M:%S")
        for tag in tags:
            tag.last_update = stamp
            tag.last_info = "published"
        self._update_tag_rows(tags)
        preview = ", ".join(f"{t.address}={display_value(t)}" for t in tags[:4]) + (" …" if len(tags) > 4 else "")
        self.log("ok", f"Published {len(tags)} frame(s) in {batches} batch(es): {preview}")
        return True

    def _toggle_auto(self) -> None:
        if self.auto_job:
            self.root.after_cancel(self.auto_job)
            self.auto_job = None
        if self.auto_var.get():
            self.log("info", "Auto-publish enabled")
            self._auto_tick()
        else:
            self.log("info", "Auto-publish disabled")

    def _auto_tick(self) -> None:
        self.auto_job = None
        if not self.auto_var.get():
            return
        try:
            period = max(1.0, float(self.period_var.get()))
        except ValueError:
            period = 5.0
        if self.config and self.session and self.session.ready.is_set():
            inputs = [t for t in self.config.tags if t.direction == "Input"]
            if self.simulate_var.get():
                for tag in inputs:
                    tag.value = coerce_value(tag.data_type, self.simulator.next_value(tag))
            self._publish(inputs)
        self.auto_job = self.root.after(int(period * 1000), self._auto_tick)

    # -- connection ----------------------------------------------------------

    def _connect(self) -> None:
        if self.config is None:
            self._load_config()
            if self.config is None:
                return
        api_key = self.api_key.get().strip()
        if not api_key:
            messagebox.showwarning(APP_NAME, "Enter the API-key secret for key ID\n" + self.config.key_id)
            return
        try:
            self.session = DeviceSession(self.config, api_key, self.events)
            self.session.auto_accept = self.accept_var.get()
            self.session.start()
        except Exception as error:
            self.session = None
            self._set_status("error", f"Cannot start session: {error}")
            self.log("error", f"Cannot start session: {error}")
            return
        self.connect_btn.configure(state="disabled")
        self.disconnect_btn.configure(state="normal")

    def _disconnect(self) -> None:
        if self.session is not None:
            session, self.session = self.session, None
            threading.Thread(target=session.stop, daemon=True).start()
        self.connect_btn.configure(state="normal")
        self.disconnect_btn.configure(state="disabled")
        self._set_status("disconnected", "Disconnected")

    def _sync_accept(self) -> None:
        if self.session:
            self.session.auto_accept = self.accept_var.get()

    def _on_close(self) -> None:
        if self.session is not None:
            try:
                self.session.stop()
            except Exception:
                pass
        self.root.destroy()

    # -- events from the network thread ---------------------------------------

    def _drain_events(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "status":
                    state, text = payload
                    if self.session is None and state not in ("disconnected", "error"):
                        continue  # late event from a session that was closed
                    self._set_status(state, text)
                    self.log("error" if state == "error" else "info", text)
                elif kind == "fatal":
                    (text,) = payload
                    if self.session is not None:
                        self._disconnect()
                    self._set_status("error", text)
                    self.log("error", text)
                elif kind == "log":
                    self.log(*payload)
                elif kind == "command":
                    self._on_command(*payload)
        except queue.Empty:
            pass
        self.root.after(100, self._drain_events)

    def _on_command(self, command_id, address, raw_value, success, outcome, applied) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.command_tree.insert("", 0, values=(stamp, command_id, address, repr(raw_value), outcome),
                                 tags=() if success else ("fail",))
        self.log("ok" if success else "error", f"Command {command_id} on {address}: {outcome}")
        if not success or self.config is None:
            return
        tag = next((t for t in self.config.tags if t.address == address), None)
        if tag is None:
            return
        tag.value, tag.quality, tag.last_update, tag.last_info = applied, QUALITY_GOOD, stamp, "command applied"
        self._update_tag_rows([tag])
        if self.echo_var.get():
            self._publish([tag])

    # -- status / log ----------------------------------------------------------

    def _set_status(self, state: str, text: str) -> None:
        self.status_dot.configure(fg=STATUS_COLORS.get(state, STATUS_COLORS["idle"]))
        self.status_text.configure(text=text)

    def _set_status_flash(self, text: str) -> None:
        previous = self.status_text.cget("text")
        self.status_text.configure(text=text)
        self.root.after(1500, lambda: self.status_text.configure(text=previous))

    def log(self, level: str, text: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"{time.strftime('%H:%M:%S')}  {text}\n",
                             (level,) if level in ("error", "ok") else ())
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")


# ============================================================================
# STEP 9 OF 9 — ENTRY POINT
# ============================================================================


def main() -> None:
    if tk is None:
        raise SystemExit("Tkinter is not available in this Python. On Debian/Ubuntu: sudo apt install python3-tk")
    root = tk.Tk()
    EmulatorApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
