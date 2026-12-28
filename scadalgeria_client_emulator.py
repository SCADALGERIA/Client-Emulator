"""
SCADALGERIA Client Emulator: a desktop Direct Firmware device.

Load the firmware configuration file downloaded from SCADALGERIA
(Connections → your connection → Copy firmware configuration → Download JSON)
and the emulator connects on its own and behaves like a real device:

    1. Validates the file and shows the connection, project, API key and tags.
    2. Connects with MQTT 3.1.1 over TLS, trusting only the CA in the file.
    3. Publishes Input values: one at a time, all at once, or on a timer.
    4. Receives commands for Output tags and replies the way you choose:
       apply (optionally with an override value), refuse with a reason,
       or send no result.
    5. Shows live metrics: throughput, round-trip, command delivery time,
       packet sizes, totals and every connection state.

Start it with run.sh (Linux/macOS) or run.bat (Windows); see README.md.
"""


# ============================================================================
# STEP 1 OF 9: IMPORTS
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
from collections import OrderedDict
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
APP_VERSION = "3.0.0"


# ============================================================================
# STEP 2 OF 9: FIRMWARE CONFIGURATION FILE (provisioning schema v4)
#
#   Connections → your connection → Copy firmware configuration → Download JSON
#
#   {
#     "schema": "scadalgeria.direct-firmware.provisioning", "schemaVersion": 4,
#     "device": { "connectionName", "projectName", "apiKeyName" },   (display only)
#     "mqtt": { "host", "port", "caCertificatePem", "username", "password",
#               "topics": { "telemetry", "commands", "commandResults" } },
#     "telemetryPolicy": { "sustainedBatchesPerSecond", "burstCapacity",
#                          "maxOrdinaryFramesPerBatch", "heartbeatTimeoutSeconds" },
#     "tags": [ { "address", "dataType", "direction" [, "sourceAddress"] } ]
#   }
#
# mqtt.password is the API-key secret (the MQTT CONNECT password), so the file
# must be kept private. It is never shown, logged or written anywhere.
# ============================================================================

PROVISIONING_SCHEMA = "scadalgeria.direct-firmware.provisioning"
PROVISIONING_SCHEMA_VERSION = 4
SUPPORTED_DATA_TYPES = ("Boolean", "Integer", "Float", "String", "DateTime", "Json")
SUPPORTED_DIRECTIONS = ("Input", "Output")
MAX_TAGS = 5000
# SCADALGERIA API keys are 1 to 512 characters with no line breaks; the value is
# sent verbatim as the MQTT CONNECT password.
PASSWORD_MAX_CHARACTERS = 512
DOWNLOAD_AGAIN = ("Download it again in SCADALGERIA: Connections → your connection → "
                  "Copy firmware configuration → Download JSON.")


class ConfigError(ValueError):
    """The configuration file cannot be used."""


@dataclass
class Tag:
    address: str
    data_type: str
    direction: str
    source_address: str | None = None
    # Runtime state shown in the window
    value: Any = None
    quality: int = 192
    override: Any = None          # Output only: value applied instead of the commanded one
    held: bool = False            # Input only: set by hand, so the simulator leaves it alone
    last_update: str = ""
    last_info: str = ""


@dataclass
class EmulatorConfig:
    host: str
    port: int
    ca_pem: str
    username: str
    password: str = field(repr=False)
    topic_telemetry: str = ""
    topic_commands: str = ""
    topic_command_results: str = ""
    sustained_batches_per_second: float = 1.0
    burst_capacity: int = 1
    max_frames_per_batch: int = 1
    heartbeat_timeout_seconds: int = 60
    connection_name: str = ""
    project_name: str = ""
    api_key_name: str = ""
    tags: list[Tag] = field(default_factory=list)
    tags_by_address: dict[str, Tag] = field(default_factory=dict)

    @property
    def broker_url(self) -> str:
        return f"mqtts://{self.host}:{self.port}"


def _obj(value: Any, name: str) -> dict:
    if not isinstance(value, dict):
        raise ConfigError(f"'{name}' is missing or is not an object. {DOWNLOAD_AGAIN}")
    return value


def _str(mapping: dict, key: str, name: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"'{name}.{key}' is missing or empty. {DOWNLOAD_AGAIN}")
    return value


def _label(mapping: dict, key: str) -> str:
    value = mapping.get(key)
    return value.strip() if isinstance(value, str) else ""


def _positive(mapping: dict, key: str, name: str) -> int | float:
    value = mapping.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        raise ConfigError(f"'{name}.{key}' must be a positive number. {DOWNLOAD_AGAIN}")
    return value


def parse_configuration(text: str) -> EmulatorConfig:
    text = text.strip()
    if not text:
        raise ConfigError(f"The file or clipboard is empty. {DOWNLOAD_AGAIN}")
    try:
        root = json.loads(text)
    except json.JSONDecodeError as error:
        raise ConfigError(f"This is not a valid JSON file ({error.msg}, line {error.lineno}). {DOWNLOAD_AGAIN}") from None
    except (ValueError, RecursionError):  # A number with thousands of digits, or thousands of nested brackets.
        raise ConfigError(f"This is not a valid JSON file. {DOWNLOAD_AGAIN}") from None
    if not isinstance(root, dict) or root.get("schema") != PROVISIONING_SCHEMA:
        raise ConfigError(f"This is not a SCADALGERIA firmware configuration. {DOWNLOAD_AGAIN}")
    version = root.get("schemaVersion")
    if version != PROVISIONING_SCHEMA_VERSION:
        if isinstance(version, int) and not isinstance(version, bool) and version < PROVISIONING_SCHEMA_VERSION:
            raise ConfigError(f"This file uses an older format (version {version}) that does not include the API key. "
                              f"{DOWNLOAD_AGAIN}")
        raise ConfigError(f"This file uses an unsupported format (version {version!r}). "
                          "Update the emulator (git pull), or download the configuration again.")

    device = root.get("device")
    device = device if isinstance(device, dict) else {}
    broker = _obj(root.get("mqtt"), "mqtt")
    topics = _obj(broker.get("topics"), "mqtt.topics")
    policy = _obj(root.get("telemetryPolicy"), "telemetryPolicy")

    port = broker.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535 or port == 1883:
        raise ConfigError(f"mqtt.port must be the MQTTS port (never 1883). {DOWNLOAD_AGAIN}")
    ca_pem = _str(broker, "caCertificatePem", "mqtt")
    if "-----BEGIN CERTIFICATE-----" not in ca_pem:
        raise ConfigError(f"mqtt.caCertificatePem is not a PEM certificate. {DOWNLOAD_AGAIN}")
    password = broker.get("password")
    if not isinstance(password, str) or not password.strip():
        raise ConfigError(f"The API key is missing from this file (mqtt.password). {DOWNLOAD_AGAIN}")
    if len(password) > PASSWORD_MAX_CHARACTERS or any(character in password for character in "\r\n\0"):
        raise ConfigError(f"The API key in this file (mqtt.password) must be 1 to {PASSWORD_MAX_CHARACTERS} "
                          f"characters with no line breaks. {DOWNLOAD_AGAIN}")

    raw_tags = root.get("tags")
    if not isinstance(raw_tags, list) or len(raw_tags) > MAX_TAGS:
        raise ConfigError(f"'tags' must be a list of at most {MAX_TAGS} tags. {DOWNLOAD_AGAIN}")
    tags: list[Tag] = []
    by_address: dict[str, Tag] = {}
    for index, raw in enumerate(raw_tags):
        raw = _obj(raw, f"tags[{index}]")
        address = _str(raw, "address", f"tags[{index}]")
        data_type, direction = raw.get("dataType"), raw.get("direction")
        if data_type not in SUPPORTED_DATA_TYPES:
            raise ConfigError(f"Tag '{address}' has an unsupported data type '{data_type}'. {DOWNLOAD_AGAIN}")
        if direction not in SUPPORTED_DIRECTIONS:
            raise ConfigError(f"Tag '{address}' has an unsupported direction '{direction}'. {DOWNLOAD_AGAIN}")
        if address in by_address:
            raise ConfigError(f"Tag address '{address}' appears more than once. {DOWNLOAD_AGAIN}")
        source_address = raw.get("sourceAddress")
        tag = Tag(address=address, data_type=data_type, direction=direction,
                  source_address=source_address if isinstance(source_address, str) else None,
                  value=default_value(data_type))
        tags.append(tag)
        by_address[address] = tag

    return EmulatorConfig(
        host=_str(broker, "host", "mqtt"),
        port=port,
        ca_pem=ca_pem,
        username=_str(broker, "username", "mqtt"),
        password=password,
        topic_telemetry=_str(topics, "telemetry", "mqtt.topics"),
        topic_commands=_str(topics, "commands", "mqtt.topics"),
        topic_command_results=_str(topics, "commandResults", "mqtt.topics"),
        sustained_batches_per_second=float(_positive(policy, "sustainedBatchesPerSecond", "telemetryPolicy")),
        burst_capacity=int(_positive(policy, "burstCapacity", "telemetryPolicy")),
        max_frames_per_batch=int(_positive(policy, "maxOrdinaryFramesPerBatch", "telemetryPolicy")),
        heartbeat_timeout_seconds=int(_positive(policy, "heartbeatTimeoutSeconds", "telemetryPolicy")),
        connection_name=_label(device, "connectionName"),
        project_name=_label(device, "projectName"),
        api_key_name=_label(device, "apiKeyName"),
        tags=tags,
        tags_by_address=by_address,
    )


# ============================================================================
# STEP 3 OF 9: TAG VALUES PER DATA TYPE
#
#   Telemetry frame = [ Address, ValNum|null, ValStr|null, TsUnixMs, Quality ]
#
#   Boolean   -> ValNum 0 or 1
#   Integer   -> ValNum (whole number)
#   Float     -> ValNum
#   String    -> ValStr
#   DateTime  -> ValStr (ISO-8601 UTC timestamp)
#   Json      -> ValStr (valid JSON text)
#
# Exactly one of ValNum / ValStr is set. Quality: 192 Good, 64 Uncertain, 0 Bad.
# ============================================================================

QUALITY_GOOD, QUALITY_UNCERTAIN, QUALITY_BAD = 192, 64, 0
QUALITY_NAMES = {QUALITY_GOOD: "Good", QUALITY_UNCERTAIN: "Uncertain", QUALITY_BAD: "Bad"}
QUALITY_BY_NAME = {name: code for code, name in QUALITY_NAMES.items()}
# SCADALGERIA's own limits. One value outside them makes it discard the whole batch.
MAX_SAFE_INTEGER = 2 ** 53 - 1  # ValNum is a double: larger integers lose precision
MAX_TEXT = 8_192                # characters in a String, or in any text inside a Json value
MAX_JSON_BYTES, MAX_JSON_DEPTH, MAX_JSON_NODES = 65_536, 32, 4_096


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def default_value(data_type: str) -> Any:
    return {
        "Float": 0.0, "Integer": 0, "Boolean": False, "String": "",
        "DateTime": utc_now_iso(), "Json": "{}",
    }[data_type]


def _number(raw: Any, message: str) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(message) from None


def _text_length(text: str) -> int:
    """Characters as SCADALGERIA counts them (UTF-16 units: an emoji counts as two)."""
    return len(text) + sum(ord(char) > 0xFFFF for char in text)


def _unique_object(pairs: list) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Json must not repeat a property name")
    return result


def _check_json(text: str) -> None:
    """The Json rules of SCADALGERIA: an object or array, unique names, finite numbers, bounded size."""
    if len(text.encode("utf-8", "replace")) > MAX_JSON_BYTES:
        raise ValueError(f"Json is limited to {MAX_JSON_BYTES} bytes")
    try:
        root = json.loads(text, object_pairs_hook=_unique_object)
    except json.JSONDecodeError as error:
        raise ValueError(f"Json must be valid JSON text ({error.msg})") from None
    except RecursionError:
        raise ValueError(f"Json is limited to {MAX_JSON_DEPTH} levels") from None
    if not isinstance(root, (dict, list)):
        raise ValueError('Json expects an object or array, for example {"mode":"auto"}')
    nodes, pending = 0, [(root, 1)]
    while pending:
        item, depth = pending.pop()
        nodes += 1
        if nodes > MAX_JSON_NODES:
            raise ValueError(f"Json is limited to {MAX_JSON_NODES} values")
        if isinstance(item, (dict, list)):
            if depth > MAX_JSON_DEPTH:
                raise ValueError(f"Json is limited to {MAX_JSON_DEPTH} levels")
            children = item.values() if isinstance(item, dict) else item
            pending.extend((child, depth + 1) for child in children)
        elif isinstance(item, float) and not math.isfinite(item):
            raise ValueError("Json numbers must be finite")
        for name in (item if isinstance(item, dict) else [item]):
            if isinstance(name, str) and _text_length(name) > MAX_TEXT:
                raise ValueError(f"Text inside Json is limited to {MAX_TEXT} characters")


def coerce_value(data_type: str, raw: Any) -> Any:
    """Convert typed or commanded input to the Python value stored for a Tag."""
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
        message = f"Integer expects a whole number between -{MAX_SAFE_INTEGER} and {MAX_SAFE_INTEGER}"
        number = math.nan if isinstance(raw, bool) else _number(raw, message)
        if not math.isfinite(number) or number != int(number) or abs(number) > MAX_SAFE_INTEGER:
            raise ValueError(message)
        return int(number)
    if data_type == "Float":
        message = "Float expects a number with a decimal point, for example 42.5"
        number = math.nan if isinstance(raw, bool) else _number(raw, message)
        if not math.isfinite(number):
            raise ValueError(message)
        return number
    if data_type == "DateTime":
        if isinstance(raw, datetime):
            stamp = raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
        else:
            try:
                stamp = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
            except ValueError:
                raise ValueError("DateTime expects ISO-8601, for example 2026-12-21T10:00:00Z") from None
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
        try:
            return stamp.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        except OverflowError:
            raise ValueError("DateTime must be between year 1 and year 9999 in UTC") from None
    if data_type == "Json":
        text = raw if isinstance(raw, str) else json.dumps(raw, separators=(",", ":"))
        _check_json(text)
        return text
    if not isinstance(raw, str):
        raise ValueError("String expects text")
    if _text_length(raw) > MAX_TEXT:
        raise ValueError(f"String is limited to {MAX_TEXT} characters")
    return raw


def build_tag_frame(tag: Tag) -> list:
    if tag.data_type in ("Float", "Integer", "Boolean"):
        val_num, val_str = float(tag.value), None
    else:
        val_num, val_str = None, str(tag.value)
    # TsUnixMs=0 lets SCADALGERIA stamp the time it receives the value.
    return [tag.address, val_num, val_str, 0, int(tag.quality)]


def display_value(data_type: str, value: Any) -> str:
    if value is None:
        return ""
    if data_type == "Boolean":
        return "true" if value else "false"
    if data_type == "Float":
        return f"{value:.6g}"
    return str(value)


def editor_text(data_type: str, value: Any) -> str:
    """The text a value editor shows for a stored value."""
    if value is None:
        return ""
    if data_type == "Boolean":
        return "1" if value else "0"
    return repr(value) if data_type == "Float" else str(value)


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
            return (int(tag.value or 0) + 1) % 1_000_000
        if tag.data_type == "DateTime":
            return utc_now_iso()
        if tag.data_type == "Json":
            return json.dumps({"emulated": True, "t": round(t, 1)}, separators=(",", ":"))
        return f"emulated {utc_now_iso()}"


# ============================================================================
# STEP 4 OF 9: SEQUENCE + COMMAND-RESULT CACHE (O(1), bounded, no disk I/O)
#
# Every packet carries a Sequence that must keep increasing for the whole life
# of the device; SCADALGERIA discards a Sequence it has already seen. With a
# UTC-synchronized clock this needs no storage:
#
#     seq = max(lastSeq + 1, currentUnixMs)
#
# Command results are cached by command Id (64 entries, O(1) lookup and
# oldest-first eviction) so a redelivered command is answered again without
# being applied twice.
# ============================================================================

MAX_CACHED_RESULTS = 64


class SequenceAndResults:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.last = 0
        self.results: "OrderedDict[str, list]" = OrderedDict()

    def next(self) -> int:
        with self.lock:
            self.last = max(self.last + 1, time.time_ns() // 1_000_000)
            return self.last

    def cached_result(self, command_id: str):
        return self.results.get(command_id)

    def remember_result(self, command_id: str, result: list) -> None:
        self.results[command_id] = result
        if len(self.results) > MAX_CACHED_RESULTS:
            self.results.popitem(last=False)


# ============================================================================
# STEP 5 OF 9: PACKET CODEC (MessagePack, packet version 2)
#
#   Packet = [ Version=2, Sequence:uint64, TransmitTimestampUnixMs:uint64, Body ]
#
# Body is native MessagePack (not bytes):
#   telemetry      -> [ Frames, TraceId|null, 1 ]
#   commands       -> [ Id, TagAddress, Value, Timestamp, Expiry (Unix s),
#                       LeasedUntil|null, TraceId|null,
#                       RequiresConfirmation, Confirmed, 2 ]
#   commandResults -> [ CommandId, Success, Error|null, Data|null, 1 ]
# ============================================================================


MAX_PACKET_BYTES = 1_048_576


def now_ms() -> int:
    return time.time_ns() // 1_000_000


_packers = threading.local()  # one reusable Packer per thread (window and network)


def encode_packet(body: list, sequence: int, max_bytes: int) -> bytes:
    packer = getattr(_packers, "packer", None)
    if packer is None:
        packer = _packers.packer = msgpack.Packer(use_bin_type=True, autoreset=True)
    payload = packer.pack([2, sequence, now_ms(), body])
    if len(payload) > max_bytes:
        raise ValueError(f"Packet is {len(payload)} bytes; the limit is {max_bytes}")
    return payload


def decode_packet(payload: bytes, max_bytes: int) -> tuple[int, int, Any]:
    if not payload or len(payload) > max_bytes:
        raise ValueError("Packet is empty or exceeds the size limit")
    packet = msgpack.unpackb(payload, raw=False, timestamp=3, strict_map_key=False)
    if not isinstance(packet, list) or len(packet) != 4 or packet[0] != 2:
        raise ValueError("Unsupported packet structure or version")
    sequence, timestamp, body = packet[1], packet[2], packet[3]
    if not isinstance(sequence, int) or sequence <= 0 or not isinstance(timestamp, int) or timestamp <= 0:
        raise ValueError("Packet requires a positive Sequence and TransmitTimestampUnixMs")
    if body is None:
        raise ValueError("Packet body is missing")
    return sequence, timestamp, body


class RateLimited(RuntimeError):
    """The local copy of the telemetry policy has no token left. sent: values published before that."""

    def __init__(self, message: str, sent: int) -> None:
        super().__init__(message)
        self.sent = sent


class TokenBucket:
    """Client-side respect for telemetryPolicy (sustained rate + burst).

    SCADALGERIA acknowledges a batch over the limit but discards it, so its bucket must never be
    emptier than this one. Network delays vary: the refill therefore starts MARGIN seconds late.
    """

    MARGIN = 0.25

    def __init__(self, rate: float, burst: int) -> None:
        self.rate = max(rate, 0.01)
        self.capacity = max(burst, 1)
        self.tokens = float(self.capacity)
        self.updated = time.monotonic()
        self.lock = threading.Lock()

    def try_take(self) -> bool:
        with self.lock:
            current = time.monotonic()
            self.tokens = self._level(current)
            full = self.tokens >= self.capacity
            self.updated = max(self.updated, current)
            if self.tokens < 1:
                return False
            self.tokens -= 1
            if full:
                self.updated = current + self.MARGIN
            return True

    def _level(self, current: float) -> float:
        return min(self.capacity, self.tokens + max(0.0, current - self.updated) * self.rate)

    def available(self) -> float:
        with self.lock:
            return self._level(time.monotonic())


# ============================================================================
# STEP 6 OF 9: MQTTS SESSION, CONNECTION STATES AND METRICS
#
#   MQTT 3.1.1, CleanSession=true, keep-alive 60 s, unique ClientId per session,
#   username = mqtt.username, password = mqtt.password (the API-key secret),
#   TLS 1.2+ verified against the CA in the file, hostname checked, QoS 1.
#
# One network thread owns the connection. It is always in exactly one of
# these states (there is no other):
#
#   NO_CONFIG ─load file─► CONNECTING ─CONNACK 0─► SUBSCRIBING ─SUBACK QoS 1─► ONLINE
#                           │      ▲                  │                          │
#                           │      └─── RETRY_WAIT ◄──┴──── connection lost ◄────┘
#                           │          (1 s, 2 s, 4 s … 60 s, ±20 % jitter)
#                           └─ TLS / API key / authorization / subscription refusal ─► STOPPED
#   Disconnect (any state) ─► DISCONNECTED ─Connect─► CONNECTING
#   Loading another file (any state) closes the session and starts a new one.
#
# The window reads states and results through a queue, and metrics through
# plain counters, so Tkinter is only touched from its own thread.
# ============================================================================

KEEP_ALIVE_SECONDS = 60
MAX_RETRY_SECONDS = 60.0


class State:
    NO_CONFIG = "No configuration"
    DISCONNECTED = "Disconnected"
    CONNECTING = "Connecting"
    SUBSCRIBING = "Subscribing"
    ONLINE = "Online"
    RETRY_WAIT = "Waiting to reconnect"
    STOPPED = "Stopped"


STATE_COLORS = {
    State.NO_CONFIG: "#6b7280", State.DISCONNECTED: "#6b7280", State.CONNECTING: "#d97706",
    State.SUBSCRIBING: "#d97706", State.ONLINE: "#059669", State.RETRY_WAIT: "#d97706",
    State.STOPPED: "#dc2626",
}


def create_client_id() -> str:
    return "emulator-" + secrets.token_hex(8)


def build_tls_context(config: EmulatorConfig) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    try:
        context.load_verify_locations(cadata=config.ca_pem)
    except ssl.SSLError as error:
        raise ConfigError(f"The CA certificate in the file could not be loaded ({error}). {DOWNLOAD_AGAIN}") from None
    return context


# Paho 2 reports MQTT 3.1.1 CONNACK codes 1-5 as their MQTT 5 equivalents.
CONNACK_HINTS = {
    132: "the broker requires MQTT 3.1.1",
    133: "client identifier rejected (empty, longer than 128 bytes, or a persistent session was requested)",
    134: "the API key in this file was rejected (the file was edited or damaged). " + DOWNLOAD_AGAIN,
    135: "not authorized: the API key was replaced, deleted, revoked or has expired, is bound to another "
         "connection or blocked by its IP allowlist, the connection is disabled, or the workspace has no "
         "active subscription. If the key was replaced, download the file again",
    136: "service busy, or this connection is in a 60 s cooldown after exceeding the telemetry policy",
}
FATAL_CONNACK = (132, 133, 134, 135)


class RateWindow:
    """Messages and bytes per second over the last WINDOW seconds (fixed ring, O(1) updates)."""

    WINDOW = 10

    def __init__(self) -> None:
        n = self.WINDOW
        self.lock = threading.Lock()
        self.second = [-1] * n
        self.messages = [0] * n
        self.bytes = [0] * n
        self.total_messages = 0
        self.total_bytes = 0

    def add(self, size: int) -> None:
        now = int(time.monotonic())
        slot = now % self.WINDOW
        with self.lock:
            if self.second[slot] != now:
                self.second[slot], self.messages[slot], self.bytes[slot] = now, 0, 0
            self.messages[slot] += 1
            self.bytes[slot] += size
            self.total_messages += 1
            self.total_bytes += size

    def rates(self) -> tuple[float, float]:
        """(messages per second, bytes per second)."""
        now = int(time.monotonic())
        messages = size = 0
        with self.lock:
            for i in range(self.WINDOW):
                if now - self.second[i] < self.WINDOW:
                    messages += self.messages[i]
                    size += self.bytes[i]
        return messages / self.WINDOW, size / self.WINDOW


class Stat:
    """Last, average (exponential), minimum and maximum of a measurement."""

    __slots__ = ("last", "avg", "min", "max", "count")

    def __init__(self) -> None:
        self.last = self.avg = self.min = self.max = None
        self.count = 0

    def add(self, value: float) -> None:
        self.count += 1
        self.last = value
        self.min = value if self.min is None else min(self.min, value)
        self.max = value if self.max is None else max(self.max, value)
        self.avg = value if self.avg is None else self.avg * 0.9 + value * 0.1


class Metrics:
    """Counters read by the window. Every update and every read is O(1)."""

    def __init__(self) -> None:
        self.sent = RateWindow()          # every packet published (telemetry + results)
        self.received = RateWindow()      # every packet received (commands)
        self.telemetry = RateWindow()     # telemetry batches only
        self.frames = self.heartbeats = self.rate_limited = 0
        self.telemetry_size = Stat()
        self.command_size = Stat()
        self.result_size = Stat()
        self.rtt = Stat()
        self.delivery = Stat()
        self.commands = self.applied = self.overridden = self.refused = self.invalid = 0
        self.ignored = self.redelivered = self.dropped = self.results_sent = 0
        self.attempts = self.connection_losses = 0
        self.state_since = time.monotonic()
        self.online_since: float | None = None
        self.retry_at: float | None = None


# Command reply modes chosen in the Commands tab.
REPLY_APPLY, REPLY_REFUSE, REPLY_IGNORE = "apply", "refuse", "ignore"

# Command outcomes shown in the Commands tab (one per received command packet).
APPLIED, OVERRIDDEN, REFUSED, INVALID, IGNORED, REDELIVERED, DROPPED = (
    "Applied", "Applied (override)", "Refused", "Invalid", "Not answered", "Repeated", "Dropped")


@dataclass
class CommandRecord:
    command_id: str
    address: Any
    value: Any
    outcome: str
    detail: str
    applied: Any
    result_sent: bool
    delivery_ms: int | None
    bytes_in: int
    bytes_out: int


class DeviceSession:
    def __init__(self, config: EmulatorConfig, events: queue.Queue) -> None:
        self.config = config
        self.events = events
        self.client_id = create_client_id()
        self.sequence = SequenceAndResults()
        self.metrics = Metrics()
        self.bucket = TokenBucket(config.sustained_batches_per_second, config.burst_capacity)
        self.state = State.CONNECTING
        self.ready = threading.Event()
        self.stop_event = threading.Event()
        self.command_mid: int | None = None
        self.fatal: str | None = None
        self.lost_reason: str | None = None
        self.reached_online = False
        self.last_telemetry = 0.0
        # Set from the window thread; read by the network thread (plain assignments).
        self.reply_mode = REPLY_APPLY
        self.refuse_reason = "Refused by device"
        self.enforce_policy = True
        # PUBACK round-trip: publish time by packet id (bounded by the 16-bit id space).
        self._sent_at: dict[int, float] = {}
        self._acked_early: dict[int, float] = {}

        self.client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=self.client_id,
            protocol=mqtt.MQTTv311,
            clean_session=True,
        )
        self.client.username_pw_set(config.username, password=config.password)
        self.client.tls_set_context(build_tls_context(config))
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_subscribe = self._on_subscribe
        self.client.on_message = self._on_message
        self.client.on_publish = self._on_publish
        # With this callback set, publish() from the window only queues the packet and the network
        # thread writes it: two threads must never write to one TLS socket.
        self.client.on_socket_register_write = lambda *_args: None
        self.thread = threading.Thread(target=self._run, name="mqtt-session", daemon=True)

    # -- lifecycle (network thread) -----------------------------------------

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        """Blocking; the window calls it from a worker thread."""
        self.stop_event.set()
        if self.thread.is_alive() and threading.current_thread() is not self.thread:
            self.thread.join(timeout=8)

    def emit(self, kind: str, *payload: Any) -> None:
        self.events.put((self, kind, payload))

    def _set_state(self, state: str, detail: str) -> None:
        self.state = state
        self.metrics.state_since = time.monotonic()
        self.emit("state", state, detail)

    def _run(self) -> None:
        delay = 1.0
        while not self.stop_event.is_set():
            self.metrics.attempts += 1
            self.fatal = self.lost_reason = None
            self.reached_online = False
            self.metrics.retry_at = None
            self._set_state(State.CONNECTING, f"Attempt {self.metrics.attempts}: TLS and MQTT CONNECT to "
                                              f"{self.config.broker_url} as {self.client_id}")
            try:
                self.client.connect(self.config.host, self.config.port, keepalive=KEEP_ALIVE_SECONDS)
                reason = self._pump()
            except ssl.SSLCertVerificationError as error:
                self.fatal = (f"TLS verification failed ({str(error.verify_message or error).rstrip('.')}): "
                              f"the broker certificate does not match the CA or host in the file. {DOWNLOAD_AGAIN}")
                reason = self.fatal
            except (ssl.SSLError, OSError) as error:
                reason = f"Cannot reach {self.config.broker_url}: {error}"
            self._connection_closed()
            if self.stop_event.is_set():
                break
            if self.fatal:
                self._set_state(State.STOPPED, self.fatal)
                return
            if self.reached_online:
                delay = 1.0
            wait = min(delay, MAX_RETRY_SECONDS) * random.uniform(0.8, 1.2)
            self.metrics.retry_at = time.monotonic() + wait
            self._set_state(State.RETRY_WAIT, f"{reason}. Next attempt in {wait:.1f} s")
            self.stop_event.wait(wait)  # sleeps; wakes at once on Disconnect
            delay = min(delay * 2, MAX_RETRY_SECONDS)
        self._set_state(State.DISCONNECTED, "Disconnected")

    def _pump(self) -> str:
        """Run the MQTT network loop until the connection ends; return why it ended.
        client.loop() blocks in select() for up to 0.2 s, so this is not a busy loop."""
        while True:
            if self.stop_event.is_set() or self.fatal:
                try:
                    self.client.disconnect()
                    self.client.loop(timeout=0.2)
                except Exception:
                    pass
                return self.fatal or "Disconnected"
            rc = self.client.loop(timeout=0.2)
            if rc != mqtt.MQTT_ERR_SUCCESS:
                return self.fatal or self.lost_reason or f"Connection lost ({mqtt.error_string(rc)})"

    def _connection_closed(self) -> None:
        self.ready.clear()
        self.metrics.online_since = None
        self._sent_at.clear()
        self._acked_early.clear()

    # -- paho callbacks (network thread) -------------------------------------

    def _on_connect(self, client, _userdata, _flags, reason_code, _properties) -> None:
        if reason_code.is_failure:
            value = int(getattr(reason_code, "value", -1))
            text = f"Connection refused: {CONNACK_HINTS.get(value, str(reason_code))}"
            if value in FATAL_CONNACK:
                self.fatal = text  # will not fix itself: stop instead of hammering the broker
            else:
                self.lost_reason = text
            return
        # Without this, paho sends every unacknowledged batch of the old session at once, far over the
        # telemetry policy. The window sends the newest values instead. A dropped command result is not
        # lost: SCADALGERIA delivers the command again and the cached result answers it.
        unconfirmed = {frame[0]: None for message in client.drop_out_messages()
                       if message.topic == self.config.topic_telemetry
                       for frame in decode_packet(message.payload, MAX_PACKET_BYTES)[2][0]}
        if unconfirmed:
            self.emit("unconfirmed", list(unconfirmed))
        self._set_state(State.SUBSCRIBING, "Connected; subscribing to the commands topic (QoS 1)")
        result, self.command_mid = client.subscribe(self.config.topic_commands, qos=1)
        if result != mqtt.MQTT_ERR_SUCCESS:
            self.lost_reason = f"Subscribe could not be sent ({mqtt.error_string(result)})"

    def _on_subscribe(self, _client, _userdata, mid, reason_codes, _properties) -> None:
        if mid != self.command_mid:
            return
        code = reason_codes[0] if reason_codes else None
        if code is None or code.is_failure:
            self.fatal = ("Command subscription refused: the API key needs the "
                          "'Read commands' scope for this connection")
            return
        if int(code.value) != 1:
            self.fatal = f"Command subscription granted QoS {int(code.value)}; QoS 1 is required"
            return
        self.reached_online = True
        self.metrics.online_since = time.monotonic()
        self.last_telemetry = 0.0  # send a heartbeat right away so the connection shows online
        self.ready.set()
        self._set_state(State.ONLINE, "Online: telemetry and commands are live")

    def _on_disconnect(self, _client, _userdata, _flags, reason_code, _properties) -> None:
        was_online = self.ready.is_set()
        self.ready.clear()
        if self.lost_reason or self.fatal or self.stop_event.is_set():
            return
        if was_online:
            self.metrics.connection_losses += 1
            self.lost_reason = ("Connection closed by SCADALGERIA or the network (another client may be using "
                                "this connection, or a packet broke a protocol rule)")
        elif self.state == State.SUBSCRIBING:
            self.lost_reason = ("Connection closed while subscribing to commands: check that the API key has the "
                                "'Read commands' scope for this connection")
        else:
            self.lost_reason = f"Connection closed during setup ({reason_code})"

    def _on_publish(self, _client, _userdata, mid, _reason_code, _properties) -> None:
        now = time.perf_counter()
        sent = self._sent_at.pop(mid, None)
        if sent is None:
            self._acked_early[mid] = now  # PUBACK beat the publisher's bookkeeping
        else:
            self.metrics.rtt.add((now - sent) * 1000)

    def _on_message(self, _client, _userdata, message) -> None:
        if message.topic != self.config.topic_commands:
            return
        try:
            self._handle_command(message.payload)
        except Exception as error:  # never let one packet stop the network thread
            self.emit("log", "error", f"Command handling failed: {error}")

    # -- publishing (any thread) -----------------------------------------------

    def _publish(self, topic: str, body: list) -> int:
        payload = encode_packet(body, self.sequence.next(), MAX_PACKET_BYTES)
        started = time.perf_counter()
        info = self.client.publish(topic, payload, qos=1, retain=False)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            raise RuntimeError(f"MQTT publish failed locally ({mqtt.error_string(info.rc)})")
        acked = self._acked_early.pop(info.mid, None)
        if acked is not None and acked >= started:
            self.metrics.rtt.add((acked - started) * 1000)
        else:
            self._sent_at[info.mid] = started
        self.metrics.sent.add(len(payload))
        return len(payload)

    def _publish_batch(self, frames: list) -> int:
        size = self._publish(self.config.topic_telemetry, [frames, None, 1])
        m = self.metrics
        m.telemetry.add(size)
        m.telemetry_size.add(size)
        m.frames += len(frames)
        self.last_telemetry = time.monotonic()
        return size

    def publish_tags(self, tags: list[Tag]) -> tuple[int, int]:
        """Publish frames split by maxOrdinaryFramesPerBatch. Returns (batches, bytes)."""
        if not self.ready.is_set():
            raise RuntimeError("Not online")
        size = self.config.max_frames_per_batch
        batches = total = 0
        for start in range(0, len(tags), size):
            if self.enforce_policy and not self.bucket.try_take():
                self.metrics.rate_limited += 1
                raise RateLimited(f"the telemetry policy allows {self.config.sustained_batches_per_second:g} batch/s "
                                  f"(burst {self.config.burst_capacity}); {len(tags) - start} value(s) waiting", start)
            total += self._publish_batch([build_tag_frame(t) for t in tags[start:start + size]])
            batches += 1
        return batches, total

    def heartbeat_due_in(self) -> float:
        return self.config.heartbeat_timeout_seconds / 2 - (time.monotonic() - self.last_telemetry)

    def heartbeat_if_due(self) -> bool:
        """Keep the connection online: an empty batch is valid liveness telemetry."""
        if not self.ready.is_set() or self.heartbeat_due_in() > 0:
            return False
        if self.enforce_policy and not self.bucket.try_take():
            return False
        self._publish_batch([])
        self.metrics.heartbeats += 1
        return True

    # ========================================================================
    # STEP 7 OF 9: COMMANDS FOR OUTPUT TAGS
    #
    # Each received command packet ends in exactly one outcome, checked in
    # this order:
    #
    #   1. packet unreadable or without an Id  -> Dropped       (no result)
    #   2. Id already answered (redelivery)    -> Repeated      (same result re-sent, output untouched)
    #   3. fails validation                    -> Invalid       (failure result with the reason)
    #   4. reply mode "Do not reply"           -> Not answered  (no result; outcome not confirmed)
    #   5. reply mode "Refuse"                 -> Refused       (failure result with your reason)
    #   6. tag has an override value           -> Applied (override)  (override applied, success result)
    #   7. otherwise                           -> Applied       (commanded value applied, success result)
    #
    # Results of 3, 5, 6 and 7 are cached by Id (64 entries, O(1)) for step 2.
    # ========================================================================

    def _handle_command(self, payload: bytes) -> None:
        received = now_ms()
        m = self.metrics
        m.commands += 1
        m.received.add(len(payload))
        m.command_size.add(len(payload))
        try:
            _seq, sent_ms, command = decode_packet(payload, MAX_PACKET_BYTES)
            if not isinstance(command, list) or not command or not isinstance(command[0], str) or not command[0]:
                raise ValueError("no valid command Id")
        except Exception as error:
            m.dropped += 1
            self.emit("command", CommandRecord("", None, None, DROPPED, f"Unreadable packet: {error}",
                                               None, False, None, len(payload), 0))
            return
        delivery = received - sent_ms
        m.delivery.add(delivery)
        command_id = command[0]
        address = command[1] if len(command) > 1 else None
        raw_value = command[2] if len(command) > 2 else None

        cached = self.sequence.cached_result(command_id)
        if cached is not None:
            m.redelivered += 1
            sent = self._send_result(cached)
            self.emit("command", CommandRecord(command_id, address, raw_value, REDELIVERED,
                                               "Already answered; the same result was sent again",
                                               None, True, delivery, len(payload), sent))
            return

        applied = None
        try:
            tag, commanded = self._validate_command(command)
        except ValueError as error:
            outcome, result = INVALID, [command_id, False, str(error)[:256], None, 1]
            m.invalid += 1
        else:
            mode = self.reply_mode
            if mode == REPLY_IGNORE:
                m.ignored += 1
                self.emit("command", CommandRecord(command_id, address, raw_value, IGNORED,
                                                   "No result sent (reply mode: Do not reply)",
                                                   None, False, delivery, len(payload), 0))
                return
            if mode == REPLY_REFUSE:
                outcome = REFUSED
                result = [command_id, False, (self.refuse_reason.strip() or "Refused by device")[:256], None, 1]
                m.refused += 1
            else:
                override = tag.override
                applied = commanded if override is None else override
                outcome = APPLIED if override is None else OVERRIDDEN
                result = [command_id, True, None, json.dumps({"appliedValue": applied}), 1]
                m.applied += 1
                m.overridden += override is not None

        self.sequence.remember_result(command_id, result)
        sent = self._send_result(result)
        if outcome == APPLIED:
            detail = f"Set to {display_value(tag.data_type, applied)}"
        elif outcome == OVERRIDDEN:
            detail = f"Set to {display_value(tag.data_type, applied)} instead of {display_value(tag.data_type, commanded)}"
        else:
            detail = str(result[2])
        self.emit("command", CommandRecord(command_id, address, raw_value, outcome, detail,
                                           applied, True, delivery, len(payload), sent))

    def _send_result(self, result: list) -> int:
        sent = self._publish(self.config.topic_command_results, result)
        self.metrics.result_size.add(sent)
        self.metrics.results_sent += 1
        return sent

    def _validate_command(self, command: list) -> tuple[Tag, Any]:
        if len(command) != 10:
            raise ValueError("Command must contain exactly 10 fields")
        _id, address, value, _stamp, expiry, _leased, _trace, requires_confirmation, confirmed, schema = command
        if schema != 2:
            raise ValueError(f"Unsupported command schema version {schema!r}")
        if not isinstance(expiry, int) or expiry <= int(time.time()):
            raise ValueError("Command expired")
        if requires_confirmation is True and confirmed is not True:
            raise ValueError("Command requires operator confirmation")
        tag = self.config.tags_by_address.get(address) if isinstance(address, str) else None
        if tag is None:
            raise ValueError(f"Unknown tag address '{address}'")
        if tag.direction != "Output":
            raise ValueError(f"Tag '{address}' is an Input; only Output tags accept commands")
        try:
            return tag, coerce_value(tag.data_type, value)
        except (ValueError, TypeError):
            raise ValueError(f"Value {value!r} is not a valid {tag.data_type}") from None


# ============================================================================
# STEP 8 OF 9: WINDOW
#
# Rendering stays instant: rows are updated in place (address -> row id, O(1)),
# metrics refresh 4 times per second and only cells that changed are redrawn,
# and the log and command history are bounded.
# ============================================================================

CONFIG_FILE_PATTERN = "scadalgeria-firmware*.json"
LOG_MAX_LINES = 2000
COMMAND_ROWS_MAX = 500
MUTED, ERROR = "#4b5563", "#b91c1c"
MIN_PERIOD, MAX_PERIOD = 0.2, 3600.0  # auto-publish, seconds
OUTCOME_COLORS = {APPLIED: "#047857", OVERRIDDEN: "#047857", REFUSED: "#b45309", INVALID: "#b91c1c",
                  IGNORED: "#6b7280", REDELIVERED: "#1d4ed8", DROPPED: "#b91c1c"}
VALUE_HINTS = {
    "Boolean": "true or false",
    "Integer": f"Whole number (up to ±{MAX_SAFE_INTEGER})",
    "Float": "Number, for example 42.5",
    "String": "Any text",
    "DateTime": "ISO-8601 UTC, for example 2026-12-21T10:00:00.000Z",
    "Json": 'Valid JSON, for example {"mode":"auto"}',
}
SEND_HINTS = {
    "Boolean": "Click true, false or Toggle: the new value is sent at once.",
    "Json": "Click outside the field to send the new value.",
}
SEND_HINT = "Press Enter or click outside the field to send the new value."
START_HINT = ("Load the firmware configuration file: in SCADALGERIA open Connections, select your connection, "
              "click Copy firmware configuration, then Download JSON. The emulator picks up the newest "
              "scadalgeria-firmware*.json in your Downloads folder when it starts, or use Open JSON… or Paste.")


def downloads_folder() -> Path:
    return Path.home() / "Downloads"


def find_configuration_files(argv: list[str]) -> list[Path]:
    """The command-line path, else SCADALGERIA_CONFIG_FILE, else every download, newest first."""
    for arg in argv:
        if arg.lower().endswith(".json"):
            return [Path(arg).expanduser()]
    env = os.environ.get("SCADALGERIA_CONFIG_FILE")
    if env:
        return [Path(env).expanduser()]
    found: list[tuple[float, Path]] = []
    for folder in (Path.cwd(), downloads_folder()):
        try:
            found.extend((path.stat().st_mtime, path) for path in folder.glob(CONFIG_FILE_PATTERN) if path.is_file())
        except OSError:
            continue
    found.sort(key=lambda item: item[0], reverse=True)
    return [path for _mtime, path in found[:20]]


def parse_period(text: str) -> float | None:
    """The auto-publish period in seconds, or None while the field holds no valid number."""
    try:
        period = float(text)
    except ValueError:
        return None
    return period if MIN_PERIOD <= period <= MAX_PERIOD else None


def fastest_period(config: EmulatorConfig, count: int) -> float:
    """The shortest period at which the telemetry policy lets `count` values through every time."""
    batches = math.ceil(count / config.max_frames_per_batch)
    return max(MIN_PERIOD, math.ceil(batches / config.sustained_batches_per_second * 10) / 10)


def _fmt_ms(value: float | None) -> str:
    return "—" if value is None else f"{value:.0f} ms" if abs(value) >= 10 else f"{value:.1f} ms"


def _fmt_stat_ms(stat: Stat) -> str:
    if stat.last is None:
        return "—"
    return f"{_fmt_ms(stat.last)}  (avg {_fmt_ms(stat.avg)}, min {_fmt_ms(stat.min)}, max {_fmt_ms(stat.max)})"


def _fmt_bytes(value: float) -> str:
    if value < 10_240:
        return f"{value:.0f} B"
    return f"{value / 1024:.1f} KiB" if value < 10_485_760 else f"{value / 1048576:.1f} MiB"


def _fmt_size_stat(stat: Stat) -> str:
    return "—" if stat.last is None else f"last {_fmt_bytes(stat.last)}, max {_fmt_bytes(stat.max)}"


def _fmt_raw(value: Any) -> str:
    """A commanded value as JSON text (true, 72.5, "auto"), the way SCADALGERIA sent it."""
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def _fmt_duration(seconds: float) -> str:
    seconds = int(max(0.0, seconds))
    hours, rest = divmod(seconds, 3600)
    return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60}:{rest % 60:02d}"


class ValueEditor:
    """One editor per data type; only the one for the selected tag is shown.

    on_submit: the user finished a value (Enter, or a click on true, false, Toggle, Now or Format).
    on_leave:  the user left a text field.
    """

    def __init__(self, parent, on_submit, on_leave) -> None:
        self.frame = ttk.Frame(parent)
        self.on_submit = on_submit
        self.data_type: str | None = None
        self.loaded = ""  # the text last shown for the tag; anything else is an edit
        self.text_var = tk.StringVar()
        self.bool_var = tk.StringVar(value="0")
        self.widgets: dict[str, Any] = {}

        boolean = ttk.Frame(self.frame)
        ttk.Radiobutton(boolean, text="true", value="1", variable=self.bool_var,
                        command=on_submit).pack(side="left")
        ttk.Radiobutton(boolean, text="false", value="0", variable=self.bool_var,
                        command=on_submit).pack(side="left", padx=(10, 0))
        ttk.Button(boolean, text="Toggle", command=self._toggle).pack(side="left", padx=(14, 0))
        self.widgets["Boolean"] = boolean

        self.widgets["Integer"] = ttk.Spinbox(self.frame, from_=-MAX_SAFE_INTEGER, to=MAX_SAFE_INTEGER,
                                              increment=1, textvariable=self.text_var, width=24)
        self.widgets["Float"] = ttk.Spinbox(self.frame, from_=-1e15, to=1e15, increment=0.1,
                                            textvariable=self.text_var, width=24)
        self.widgets["String"] = ttk.Entry(self.frame, textvariable=self.text_var, width=40)

        stamp = ttk.Frame(self.frame)
        stamp_entry = ttk.Entry(stamp, textvariable=self.text_var, width=30)
        stamp_entry.pack(side="left")
        ttk.Button(stamp, text="Now", command=self._now).pack(side="left", padx=(6, 0))
        self.widgets["DateTime"] = stamp

        json_frame = ttk.Frame(self.frame)
        self.json_text = tk.Text(json_frame, height=3, width=26, wrap="word", font=("TkFixedFont", 9), undo=True)
        self.json_text.pack(side="left", fill="x", expand=True)
        ttk.Button(json_frame, text="Format", command=self._format_json).pack(side="left", padx=(6, 0), anchor="n")
        self.widgets["Json"] = json_frame

        # The widget the user types in, per data type (Boolean has none).
        self.fields = {"Integer": self.widgets["Integer"], "Float": self.widgets["Float"],
                       "String": self.widgets["String"], "DateTime": stamp_entry, "Json": self.json_text}
        for data_type, widget in self.fields.items():
            if data_type != "Json":  # there, Enter starts a new line
                widget.bind("<Return>", lambda _e: on_submit())
                widget.bind("<KP_Enter>", lambda _e: on_submit())
            widget.bind("<FocusOut>", lambda _e: on_leave())
            widget.bind("<Escape>", lambda _e: self._show(self.loaded))
        self.hint = ttk.Label(self.frame, text="", foreground=MUTED)
        self.empty = ttk.Label(self.frame, text="—", foreground=MUTED)
        self.empty.grid(row=0, column=0, sticky="w")

    def set_type(self, data_type: str | None) -> None:
        if data_type == self.data_type:
            return
        for widget in self.widgets.values():
            widget.grid_remove()
        self.empty.grid_remove()
        self.hint.grid_remove()
        self.data_type = data_type
        if data_type is None:
            self.empty.grid(row=0, column=0, sticky="w")
            return
        self.widgets[data_type].grid(row=0, column=0, sticky="w")
        self.hint.configure(text=VALUE_HINTS[data_type])
        self.hint.grid(row=1, column=0, sticky="w")

    def set_value(self, value: Any) -> None:
        if self.data_type is not None:
            self.loaded = editor_text(self.data_type, value)
            self._show(self.loaded)

    def _show(self, text: str) -> None:
        if self.data_type == "Boolean":
            self.bool_var.set(text or "0")
        elif self.data_type == "Json":
            self.json_text.delete("1.0", "end")
            self.json_text.insert("1.0", text)
        else:
            self.text_var.set(text)
        self.hint.configure(text=VALUE_HINTS[self.data_type], foreground=MUTED)

    def _text(self) -> str:
        if self.data_type == "Boolean":
            return self.bool_var.get()
        return self.json_text.get("1.0", "end-1c") if self.data_type == "Json" else self.text_var.get()

    def edited(self) -> bool:
        return self.data_type is not None and self._text() != self.loaded

    def in_use(self) -> bool:
        """True while the user is typing: a live value must not replace the text."""
        field = self.fields.get(self.data_type)
        # Not focus_get(): it fails while the list of a combobox is open.
        return self.edited() or (field is not None and str(field.tk.call("focus")) == str(field))

    def show_error(self, text: str) -> None:
        self.hint.configure(text=text, foreground=ERROR)

    def get(self) -> Any:
        """The typed value, coerced to the current data type (raises ValueError)."""
        if self.data_type is None:
            raise ValueError("Select a tag first")
        return coerce_value(self.data_type, self._text())

    def _toggle(self) -> None:
        self.bool_var.set("0" if self.bool_var.get() == "1" else "1")
        self.on_submit()

    def _now(self) -> None:
        self.text_var.set(utc_now_iso())
        self.on_submit()

    def _format_json(self) -> None:
        try:
            parsed = json.loads(self._text())
        except json.JSONDecodeError as error:
            self.show_error(f"Json must be valid JSON text ({error.msg}, line {error.lineno})")
            return
        self._show(json.dumps(parsed, separators=(",", ":"), ensure_ascii=False))
        self.on_submit()


class EmulatorApp:
    def __init__(self, root: "tk.Tk") -> None:
        self.root = root
        self.events: queue.Queue = queue.Queue()
        self.config: EmulatorConfig | None = None
        self.config_origin = ""
        self.config_path: Path | None = None
        self.inputs: list[Tag] = []
        self.edit_tags: list[Tag] = []  # the tags the value editor is showing
        self.waiting: dict[str, Tag] = {}  # held back by the telemetry policy; sent as soon as it allows
        self.session: DeviceSession | None = None
        self.simulator = Simulator()
        self.auto_job: str | None = None
        self.tags_by_iid: dict[str, Tag] = {}
        self.iid_by_address: dict[str, str] = {}
        self.metric_iids: dict[str, str] = {}
        self.metric_values: dict[str, str] = {}
        self.command_iids: list[str] = []
        self.last_rate_log = 0.0
        self.state = State.NO_CONFIG
        self.state_detail = ""

        root.title(f"{APP_NAME} {APP_VERSION}")
        root.geometry("1400x860")
        root.minsize(1040, 660)
        self._build_ui()
        self._set_state(State.NO_CONFIG, START_HINT)
        self._update_buttons()
        root.after(50, self._drain_events)
        root.after(250, self._refresh_metrics)
        root.after(1000, self._heartbeat_tick)
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        # A click anywhere outside a field leaves it, which sends the value typed there.
        root.bind_all("<Button-1>", self._leave_field, add="+")

    # -- layout --------------------------------------------------------------

    def _build_ui(self) -> None:
        style = ttk.Style(self.root)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("Treeview", rowheight=24)
        style.configure("Compact.Treeview", rowheight=21)
        style.configure("Header.TLabel", font=("TkDefaultFont", 11, "bold"))
        style.configure("State.TLabel", font=("TkDefaultFont", 11, "bold"))

        bar = ttk.Frame(self.root, padding=(10, 8))
        bar.pack(fill="x")
        ttk.Button(bar, text="Open JSON…", command=self._open_file).pack(side="left")
        ttk.Button(bar, text="Paste", command=self._paste_clipboard).pack(side="left", padx=(6, 0))
        self.reload_btn = ttk.Button(bar, text="Reload file", command=self._reload_file)
        self.reload_btn.pack(side="left", padx=(6, 0))
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=12)
        self.connect_btn = ttk.Button(bar, text="Connect", command=self._connect)
        self.connect_btn.pack(side="left")
        self.disconnect_btn = ttk.Button(bar, text="Disconnect", command=self._disconnect)
        self.disconnect_btn.pack(side="left", padx=(6, 0))

        status = ttk.Frame(self.root, padding=(10, 0, 10, 6))
        status.pack(fill="x")
        self.status_dot = tk.Label(status, text="●", fg=STATE_COLORS[State.NO_CONFIG], font=("TkDefaultFont", 14))
        self.status_dot.pack(side="left", padx=(0, 4))
        self.state_label = ttk.Label(status, text="", style="State.TLabel")
        self.state_label.pack(side="left", padx=(0, 8))
        self.status_text = ttk.Label(status, text="", wraplength=1100)
        self.status_text.pack(side="left", fill="x", expand=True)

        paned = ttk.PanedWindow(self.root, orient="horizontal")
        paned.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        left = ttk.Frame(paned)
        paned.add(left, weight=2)
        ttk.Label(left, text="Configuration", style="Header.TLabel").pack(anchor="w")
        self.summary = ttk.Treeview(left, columns=("value",), show="tree", height=9, selectmode="none")
        self.summary.column("#0", width=145, stretch=False)
        self.summary.column("value", width=340)
        self.summary.pack(fill="x", pady=(4, 10))
        ttk.Label(left, text="Live metrics", style="Header.TLabel").pack(anchor="w")
        metrics = ttk.Frame(left)
        metrics.pack(fill="both", expand=True, pady=(4, 0))
        self.metrics_view = ttk.Treeview(metrics, columns=("value",), show="tree", selectmode="none",
                                         style="Compact.Treeview")
        self.metrics_view.column("#0", width=170, stretch=False)
        self.metrics_view.column("value", width=300)
        metrics_scroll = ttk.Scrollbar(metrics, orient="vertical", command=self.metrics_view.yview)
        self.metrics_view.configure(yscrollcommand=metrics_scroll.set)
        self.metrics_view.pack(side="left", fill="both", expand=True)
        metrics_scroll.pack(side="right", fill="y")

        right = ttk.Frame(paned)
        paned.add(right, weight=3)
        notebook = ttk.Notebook(right)
        notebook.pack(fill="both", expand=True)
        notebook.add(self._build_tags_tab(notebook), text="Tags")
        notebook.add(self._build_commands_tab(notebook), text="Commands")
        notebook.add(self._build_log_tab(notebook), text="Log")
        self.root.after(30, lambda: paned.sashpos(0, 520))  # room for the metric values

    def _build_tags_tab(self, parent) -> "ttk.Frame":
        frame = ttk.Frame(parent, padding=6)

        top = ttk.Frame(frame)
        top.pack(fill="x")
        ttk.Label(top, text="Search:").pack(side="left")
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
        columns = ("address", "binding", "type", "direction", "value", "quality", "override", "updated", "info")
        self.tag_tree = ttk.Treeview(body, columns=columns, show="headings", selectmode="extended")
        for column, title, width in (
            ("address", "Address", 130), ("binding", "Binding", 80), ("type", "Type", 84),
            ("direction", "Direction", 80), ("value", "Value", 110), ("quality", "Quality", 70),
            ("override", "Override", 76), ("updated", "Updated", 76), ("info", "Last event", 120),
        ):
            self.tag_tree.heading(column, text=title)
            self.tag_tree.column(column, width=width, minwidth=100 if column == "address" else 60,
                                 stretch=column in ("address", "value", "info"))
        self.tag_tree.tag_configure("Output", background="#eef2ff")
        scroll = ttk.Scrollbar(body, orient="vertical", command=self.tag_tree.yview)
        self.tag_tree.configure(yscrollcommand=scroll.set)
        self.tag_tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.tag_tree.bind("<<TreeviewSelect>>", lambda _e: self._on_tag_selected())

        editor = ttk.LabelFrame(frame, text="Selected tag", padding=8)
        self.selection_label = ttk.Label(editor, text="Select a tag to set its value.", foreground=MUTED)
        self.selection_label.grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 6))
        ttk.Label(editor, text="Value:").grid(row=1, column=0, sticky="nw", pady=(3, 0))
        self.value_editor = ValueEditor(editor, self._submit_edit, self._leave_edit)
        self.value_editor.frame.grid(row=1, column=1, sticky="we", padx=6)
        ttk.Label(editor, text="Quality:").grid(row=1, column=2, sticky="nw", pady=(3, 0))
        self.quality_var = tk.StringVar(value="Good")
        quality = ttk.Combobox(editor, textvariable=self.quality_var, values=tuple(QUALITY_BY_NAME),
                               state="readonly", width=10)
        quality.grid(row=1, column=3, sticky="nw", padx=6)
        quality.bind("<<ComboboxSelected>>", lambda _e: self._quality_changed())
        editor.columnconfigure(1, weight=1)

        actions = ttk.Frame(editor)
        actions.grid(row=2, column=0, columnspan=4, sticky="w", pady=(8, 0))
        self.publish_btn = ttk.Button(actions, text="Publish again", command=self._publish_again)
        self.report_btn = ttk.Button(actions, text="Report output value", command=self._send_edit)
        self.override_btn = ttk.Button(actions, text="Set override", command=self._set_override)
        self.clear_override_btn = ttk.Button(actions, text="Clear override", command=self._clear_override)
        for button in (self.publish_btn, self.report_btn, self.override_btn, self.clear_override_btn):
            button.pack(side="left", padx=(0, 6))
        self.action_hint = ttk.Label(editor, text="", foreground=MUTED, wraplength=760)
        self.action_hint.grid(row=3, column=0, columnspan=4, sticky="w", pady=(6, 0))

        auto = ttk.LabelFrame(frame, text="All inputs", padding=8)
        # Packed from the bottom up, so a small window shortens the list, never the controls.
        auto.pack(side="bottom", fill="x", pady=(6, 0))
        editor.pack(side="bottom", fill="x")
        body.pack(fill="both", expand=True, pady=6)
        row = ttk.Frame(auto)
        row.pack(fill="x")
        ttk.Button(row, text="Publish all inputs", command=self._publish_all_inputs).pack(side="left")
        self.auto_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(row, text="Auto-publish every", variable=self.auto_var,
                        command=self._toggle_auto).pack(side="left", padx=(14, 0))
        self.period_var = tk.StringVar(value="1")
        self.period_var.trace_add("write", lambda *_: self._period_changed())
        ttk.Spinbox(row, from_=MIN_PERIOD, to=MAX_PERIOD, increment=0.2, textvariable=self.period_var,
                    width=6).pack(side="left", padx=4)
        ttk.Label(row, text="s").pack(side="left")
        self.simulate_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(row, text="Simulate values", variable=self.simulate_var,
                        command=self._toggle_simulate).pack(side="left", padx=(14, 0))
        self.auto_hint = ttk.Label(auto, text="", foreground=MUTED, wraplength=760)
        self.auto_hint.pack(anchor="w", pady=(6, 0))
        self.policy_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(auto, text="Respect telemetry policy", variable=self.policy_var,
                        command=self._sync_session_options).pack(anchor="w", pady=(6, 0))
        self._update_auto_hint()
        frame.bind("<Configure>", lambda e: [label.configure(wraplength=max(200, e.width - 40))
                                             for label in (self.action_hint, self.auto_hint)])
        self._on_tag_selected()
        return frame

    def _build_commands_tab(self, parent) -> "ttk.Frame":
        frame = ttk.Frame(parent, padding=6)
        modes = ttk.LabelFrame(frame, text="Command results: how this device answers valid commands", padding=8)
        modes.pack(fill="x")
        self.reply_var = tk.StringVar(value=REPLY_APPLY)
        ttk.Radiobutton(modes, text="Apply and send a success result", value=REPLY_APPLY,
                        variable=self.reply_var, command=self._sync_session_options).grid(row=0, column=0, sticky="w")
        ttk.Label(modes, text="Applies the commanded value, or the tag's override value when one is set (Tags tab).",
                  foreground=MUTED).grid(row=1, column=0, columnspan=2, sticky="w", padx=(24, 0))
        ttk.Radiobutton(modes, text="Refuse and send a failure result with this reason:", value=REPLY_REFUSE,
                        variable=self.reply_var, command=self._sync_session_options).grid(row=2, column=0, sticky="w",
                                                                                          pady=(6, 0))
        self.refuse_var = tk.StringVar(value="Refused by device")
        self.refuse_var.trace_add("write", lambda *_: self._sync_session_options())
        ttk.Entry(modes, textvariable=self.refuse_var, width=36).grid(row=2, column=1, sticky="w", padx=8, pady=(6, 0))
        ttk.Radiobutton(modes, text="Do not reply (send no result)", value=REPLY_IGNORE,
                        variable=self.reply_var, command=self._sync_session_options).grid(row=3, column=0, sticky="w",
                                                                                          pady=(6, 0))
        ttk.Label(modes, text="SCADALGERIA shows \"Command outcome not confirmed\" once it expires.",
                  foreground=MUTED).grid(row=4, column=0, columnspan=2, sticky="w", padx=(24, 0))
        self.echo_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(modes, text="After applying, report the new output value as telemetry",
                        variable=self.echo_var).grid(row=5, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Label(modes, text="Without it, SCADALGERIA shows the commanded value even when an override was applied.",
                  foreground=MUTED).grid(row=6, column=0, columnspan=2, sticky="w", padx=(24, 0))
        ttk.Label(modes, text="Invalid commands (expired, not confirmed, unknown or Input tag, wrong value type) always "
                              "get a failure result. A repeated command Id gets its first result again and is never "
                              "applied twice.", foreground=MUTED, wraplength=760
                  ).grid(row=7, column=0, columnspan=2, sticky="w", pady=(6, 0))

        columns = ("time", "outcome", "address", "value", "applied", "result", "delivery", "bytes", "detail", "id")
        table = ttk.Frame(frame)
        table.pack(fill="both", expand=True, pady=6)
        self.command_tree = ttk.Treeview(table, columns=columns, show="headings")
        for column, title, width in (("time", "Received", 80), ("outcome", "Outcome", 146), ("address", "Tag", 100),
                                     ("value", "Commanded", 108), ("applied", "Applied", 80), ("result", "Result sent", 96),
                                     ("delivery", "Delivery", 76), ("bytes", "In / out", 90),
                                     ("detail", "Detail", 240), ("id", "Command Id", 160)):
            self.command_tree.heading(column, text=title, anchor="w")
            self.command_tree.column(column, width=width, minwidth=width if column not in ("detail", "id") else 80,
                                     stretch=column in ("detail", "id"))
        for outcome, color in OUTCOME_COLORS.items():
            self.command_tree.tag_configure(outcome, foreground=color)
        x_scroll = ttk.Scrollbar(table, orient="horizontal", command=self.command_tree.xview)
        self.command_tree.configure(xscrollcommand=x_scroll.set)
        self.command_tree.pack(side="top", fill="both", expand=True)
        x_scroll.pack(side="bottom", fill="x")
        ttk.Button(frame, text="Clear history", command=self._clear_commands).pack(anchor="e")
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

    def load_first_valid(self, paths: list[Path], connect: bool = True) -> bool:
        """Startup: load the newest valid file; report the newest file's problem if none is valid."""
        first_error: str | None = None
        for path in paths:
            try:
                text = path.read_text(encoding="utf-8")
                config = parse_configuration(text)
            except (OSError, UnicodeDecodeError) as error:
                first_error = first_error or f"Cannot read {path}: {error}"
                continue
            except ConfigError as error:
                first_error = first_error or f"{path.name}: {error}"
                continue
            self._apply_config(config, str(path), path, connect)
            return True
        if first_error:
            self._set_state(State.NO_CONFIG, first_error)
            self.log("error", first_error)
        return False

    def load_file(self, path: Path, connect: bool = True) -> None:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            self._reject(f"Cannot read {path}: {error}")
            return
        self.load_text(text, str(path), path, connect)

    def load_text(self, text: str, origin: str, path: Path | None = None, connect: bool = True) -> None:
        try:
            config = parse_configuration(text)
        except ConfigError as error:
            self._reject(f"{Path(origin).name if path else origin}: {error}")
            return
        self._apply_config(config, origin, path, connect)

    def _reject(self, reason: str) -> None:
        self.log("error", f"Configuration rejected. {reason}")
        if self.config is None:
            self._set_state(State.NO_CONFIG, reason)
        else:  # keep the working configuration and session
            messagebox.showerror(APP_NAME, f"{reason}\n\nThe current configuration stays loaded.")

    def _apply_config(self, config: EmulatorConfig, origin: str, path: Path | None, connect: bool) -> None:
        self._stop_session()
        self.edit_tags = []  # an unfinished edit belongs to the old configuration
        self.waiting.clear()
        self.config, self.config_origin, self.config_path = config, origin, path
        self.inputs = [t for t in config.tags if t.direction == "Input"]
        self._update_auto_hint()
        self._populate_summary()
        self._refresh_tags()
        self.log("ok", f"Configuration loaded from {origin}: {config.connection_name or 'connection'} "
                       f"({len(config.tags)} tags, {len(self.inputs)} input, {len(config.tags) - len(self.inputs)} output)")
        if connect:
            self._connect()
        else:
            self._set_state(State.DISCONNECTED, "Configuration loaded. Click Connect.")
        self._update_buttons()

    def _open_file(self) -> None:
        initial = downloads_folder() if downloads_folder().is_dir() else Path.cwd()
        path = filedialog.askopenfilename(title="Open firmware configuration", initialdir=str(initial),
                                          filetypes=(("Firmware configuration", "*.json"), ("All files", "*.*")))
        if path:
            self.load_file(Path(path))

    def _paste_clipboard(self) -> None:
        try:
            text = self.root.clipboard_get()
        except tk.TclError:
            messagebox.showwarning(APP_NAME, "The clipboard is empty or does not contain text.")
            return
        self.load_text(text, "clipboard")

    def _reload_file(self) -> None:
        if self.config_path is not None:
            self.load_file(self.config_path)

    def _populate_summary(self) -> None:
        self.summary.delete(*self.summary.get_children())
        config = self.config
        if config is None:
            return
        counts = {name: 0 for name in SUPPORTED_DATA_TYPES}
        for tag in config.tags:
            counts[tag.data_type] += 1
        types = ", ".join(f"{name} {count}" for name, count in counts.items() if count) or "none"
        outputs = len(config.tags) - len(self.inputs)
        rows = [
            ("Connection", config.connection_name or "—"),
            ("Project", config.project_name or "—"),
            ("API key", f"{config.api_key_name or 'Included'} (secret hidden)"),
            ("Broker", f"{config.host}:{config.port}"),
            ("Tags", f"{len(config.tags)}: {len(self.inputs)} input, {outputs} output"),
            ("Data types", types),
            ("Telemetry policy", f"{config.sustained_batches_per_second:g} batch/s, burst {config.burst_capacity}, "
                                 f"{config.max_frames_per_batch} values/batch"),
            ("Heartbeat", f"every {config.heartbeat_timeout_seconds / 2:g} s when idle "
                          f"(offline after {config.heartbeat_timeout_seconds} s)"),
            ("File", self.config_path.name if self.config_path else self.config_origin),
        ]
        for label, value in rows:
            self.summary.insert("", "end", text=label, values=(value,))

    # -- tags ----------------------------------------------------------------

    def _refresh_tags(self) -> None:
        selected = {self.tags_by_iid[i].address for i in self.tag_tree.selection() if i in self.tags_by_iid}
        self.tag_tree.delete(*self.tag_tree.get_children())
        self.tags_by_iid.clear()
        self.iid_by_address.clear()
        if self.config is None:
            self.tag_count.configure(text="")
            self._on_tag_selected()
            return
        needle = self.filter_var.get().strip().lower()
        direction = self.direction_filter.get()
        shown = 0
        for tag in self.config.tags:
            if direction != "All" and tag.direction != direction:
                continue
            if needle and needle not in tag.address.lower() and needle not in (tag.source_address or "").lower():
                continue
            iid = self.tag_tree.insert("", "end", values=self._tag_row(tag), tags=(tag.direction,))
            self.tags_by_iid[iid] = tag
            self.iid_by_address[tag.address] = iid
            if tag.address in selected:
                self.tag_tree.selection_add(iid)
            shown += 1
        self.tag_count.configure(text=f"{shown} of {len(self.config.tags)} tags")
        self._on_tag_selected()

    @staticmethod
    def _tag_row(tag: Tag) -> tuple:
        override = "" if tag.override is None else display_value(tag.data_type, tag.override)
        return (tag.address, tag.source_address or "", tag.data_type, tag.direction,
                display_value(tag.data_type, tag.value), QUALITY_NAMES.get(tag.quality, tag.quality),
                override, tag.last_update, tag.last_info)

    def _update_tag_rows(self, tags: list[Tag]) -> None:
        for tag in tags:
            iid = self.iid_by_address.get(tag.address)
            if iid is not None:
                self.tag_tree.item(iid, values=self._tag_row(tag))
            if self.edit_tags and tag is self.edit_tags[0] and not self.value_editor.in_use():
                self.value_editor.set_value(tag.value)  # the editor follows the live value

    def _selected_tags(self) -> list[Tag]:
        return [self.tags_by_iid[i] for i in self.tag_tree.selection() if i in self.tags_by_iid]

    def _uniform_selection(self) -> tuple[list[Tag], str | None, str | None]:
        """(tags, dataType, direction); type and direction are None when the selection mixes them."""
        tags = self._selected_tags()
        types = {t.data_type for t in tags}
        directions = {t.direction for t in tags}
        if len(types) != 1 or len(directions) != 1:
            return tags, None, None
        return tags, types.pop(), directions.pop()

    def _on_tag_selected(self) -> None:
        self._leave_edit()  # finish the previous tag's edit first
        tags, data_type, direction = self._uniform_selection()
        self.edit_tags = tags if data_type else []
        for button in (self.publish_btn, self.report_btn, self.override_btn, self.clear_override_btn):
            button.pack_forget()
        if not tags:
            self.value_editor.set_type(None)
            self.selection_label.configure(text="Select a tag to set its value.")
            self.action_hint.configure(text="Input tags: the device publishes their value. Output tags: SCADALGERIA "
                                            "sends commands; the device applies them and can report the value back.")
            return
        if data_type is None:
            self.value_editor.set_type(None)
            self.selection_label.configure(text=f"{len(tags)} tags selected with different data types or directions.")
            self.action_hint.configure(text="Select tags of one data type and one direction to edit them together.")
            return
        self.value_editor.set_type(data_type)
        first = tags[0]
        name = first.address if len(tags) == 1 else f"{len(tags)} tags"
        self.selection_label.configure(text=f"{name}  ·  {data_type}  ·  {direction}")
        self.value_editor.set_value(first.value)
        self.quality_var.set(QUALITY_NAMES.get(first.quality, "Good"))
        if direction == "Input":
            self.publish_btn.pack(side="left", padx=(0, 6))
            self.action_hint.configure(text=f"{SEND_HINTS.get(data_type, SEND_HINT)} It also stops being simulated.")
        else:
            for button in (self.report_btn, self.override_btn, self.clear_override_btn):
                button.pack(side="left", padx=(0, 6))
            override = "none" if first.override is None else display_value(data_type, first.override)
            self.action_hint.configure(
                text="Report output value publishes this value as the device's actual output state. "
                     "Set override makes the device apply this value instead of the commanded one (it still "
                     f"reports success with the value it applied). Current override: {override}.")

    # Input tags: finishing an edit sends it. Output tags: nothing is sent or
    # overridden until one of their buttons is clicked.

    @staticmethod
    def _leave_field(event) -> None:
        if isinstance(event.widget, tk.Misc):  # not the pop-up list of a combobox
            event.widget.focus_set()

    def _submit_edit(self) -> None:
        if self.edit_tags and self.edit_tags[0].direction == "Input":
            self._send_edit()

    def _leave_edit(self) -> None:
        if self.value_editor.edited():
            self._submit_edit()

    def _read_editor(self) -> Any | None:
        try:
            return self.value_editor.get()
        except ValueError as error:
            self.value_editor.show_error(str(error))
            self.log("error", f"Value not used: {error}")
            self._flash(f"Value not used: {error}")
            return None

    def _publish_again(self) -> None:
        if self.value_editor.edited():
            self._send_edit()
        else:
            self._publish(self.edit_tags)

    def _quality_changed(self) -> None:
        """Only the quality changes: several selected tags keep their own values."""
        if not self.edit_tags or self.edit_tags[0].direction != "Input":
            return
        for tag in self.edit_tags:
            tag.quality = QUALITY_BY_NAME[self.quality_var.get()]
        self._publish_again()

    def _send_edit(self) -> None:
        """Give the edited value and quality to the selected tags and publish them."""
        tags = self.edit_tags
        value = self._read_editor() if tags else None
        if value is None:
            return
        for tag in tags:
            tag.value, tag.quality = value, QUALITY_BY_NAME[self.quality_var.get()]
            tag.held = tag.direction == "Input"
        self.value_editor.set_value(value)
        self._update_tag_rows(tags)
        self._publish(tags)

    def _set_override(self) -> None:
        tags, _data_type, direction = self._uniform_selection()
        if direction != "Output":
            return
        value = self._read_editor()
        if value is None:
            return
        for tag in tags:
            tag.override = value
        self._update_tag_rows(tags)
        self._on_tag_selected()
        self.log("info", f"Override set on {len(tags)} output tag(s): commands now apply "
                         f"{display_value(tags[0].data_type, value)}")

    def _clear_override(self) -> None:
        tags, _data_type, direction = self._uniform_selection()
        if direction != "Output":
            return
        for tag in tags:
            tag.override = None
        self._update_tag_rows(tags)
        self._on_tag_selected()
        self.log("info", f"Override cleared on {len(tags)} output tag(s): commands apply the commanded value")

    def _publish_all_inputs(self) -> None:
        self._leave_edit()
        if self.config:
            self._publish(self.inputs)

    def _publish(self, tags: list[Tag]) -> bool:
        """Send the tags. What the policy holds back waits, and goes out with its newest value when it allows."""
        if not tags:
            self.log("info", "This connection has no Input tags to publish")
            return False
        if self.session is None or not self.session.ready.is_set():
            self.log("error", "Not sent: not online. The value is kept; publish it again in the Online state")
            self._flash("Not sent: not online")
            return False
        # Waiting tags go first, so every tag gets its turn when there are more than the policy allows.
        tags = list(self.waiting.values()) + [t for t in tags if t.address not in self.waiting]
        try:
            batches, size = self.session.publish_tags(tags)
        except RateLimited as error:
            self.waiting = {t.address: t for t in tags[error.sent:]}
            self._mark_published(tags[:error.sent])
            if time.monotonic() - self.last_rate_log > 5:  # one line per 5 s keeps the log readable
                self.last_rate_log = time.monotonic()
                self.log("info", (f"Published {error.sent} value(s). " if error.sent else "") +
                         f"Not sent: {error}. Sent automatically as soon as the policy allows")
            return False
        except Exception as error:
            self.log("error", f"Publish failed: {error}")
            return False
        self.waiting.clear()
        self._mark_published(tags)
        preview = ", ".join(f"{t.address}={display_value(t.data_type, t.value)}" for t in tags[:4])
        self.log("ok", f"Published {len(tags)} value(s) in {batches} batch(es), {_fmt_bytes(size)}: "
                       f"{preview}{' …' if len(tags) > 4 else ''}")
        return True

    def _mark_published(self, tags: list[Tag]) -> None:
        stamp = time.strftime("%H:%M:%S")
        for tag in tags:
            tag.last_update = stamp
            tag.last_info = "published"
        self._update_tag_rows(tags)

    def _toggle_auto(self) -> None:
        if self.auto_job:
            self.root.after_cancel(self.auto_job)
            self.auto_job = None
        self.log("info", "Auto-publish on" if self.auto_var.get() else "Auto-publish off")
        if self.auto_var.get():
            self._auto_tick()

    def _toggle_simulate(self) -> None:
        if self.simulate_var.get():
            for tag in self.inputs:
                tag.held = False
        self._update_auto_hint()

    def _period_changed(self) -> None:
        self._update_auto_hint()
        period = parse_period(self.period_var.get())
        if self.auto_job and period:  # use the new period now, not after the old one ends
            self.root.after_cancel(self.auto_job)
            self.auto_job = self.root.after(int(period * 1000), self._auto_tick)

    def _update_auto_hint(self) -> None:
        period = parse_period(self.period_var.get())
        fastest = fastest_period(self.config, len(self.inputs)) if self.config else MIN_PERIOD
        if period is None:
            text = f"Enter a period from {MIN_PERIOD:g} to {MAX_PERIOD:g} seconds."
        elif period < fastest:
            text = f"Too fast for the telemetry policy: use {fastest:g} s or more, or each value is sent less often."
        elif self.simulate_var.get():
            text = "Simulated values change on every auto-publish. A value you set yourself stays until you tick Simulate values again."
        else:
            text = "Auto-publish sends the current value of every Input tag."
        self.auto_hint.configure(text=text, foreground=MUTED if period and period >= fastest else ERROR)

    def _auto_tick(self) -> None:
        self.auto_job = None
        if not self.auto_var.get():
            return
        period = parse_period(self.period_var.get()) or 1.0
        if self.inputs and self.session and self.session.ready.is_set():
            if self.simulate_var.get():
                for tag in (t for t in self.inputs if not t.held):
                    tag.value = coerce_value(tag.data_type, self.simulator.next_value(tag))
            self._publish(self.inputs)
        self.auto_job = self.root.after(int(period * 1000), self._auto_tick)

    # -- connection ----------------------------------------------------------

    def _connect(self) -> None:
        if self.session is not None or self.config is None:
            return
        try:
            self.session = DeviceSession(self.config, self.events)
        except Exception as error:
            self._set_state(State.STOPPED, f"Cannot start: {error}")
            self.log("error", f"Cannot start: {error}")
            return
        self._sync_session_options()
        self.session.start()
        self._update_buttons()

    def _stop_session(self) -> None:
        if self.session is not None:
            session, self.session = self.session, None
            threading.Thread(target=session.stop, daemon=True).start()

    def _disconnect(self) -> None:
        self._stop_session()
        self._set_state(State.DISCONNECTED if self.config else State.NO_CONFIG, "Disconnected. Click Connect to go online again.")
        self.log("info", "Disconnected")
        self._update_buttons()

    def _update_buttons(self) -> None:
        self.connect_btn.configure(state="normal" if self.config is not None and self.session is None else "disabled")
        self.disconnect_btn.configure(state="normal" if self.session is not None else "disabled")
        self.reload_btn.configure(state="normal" if self.config_path is not None else "disabled")

    def _sync_session_options(self) -> None:
        session = self.session
        if session is None:
            return
        session.reply_mode = self.reply_var.get()
        session.refuse_reason = self.refuse_var.get()
        if session.enforce_policy and not self.policy_var.get():
            self.log("error", "Telemetry policy no longer respected locally. SCADALGERIA still enforces it: "
                              "a sustained flood closes the connection for a 60 s cooldown.")
        session.enforce_policy = self.policy_var.get()

    def _on_close(self) -> None:
        if self.session is not None:
            session, self.session = self.session, None
            session.stop()
        self.root.destroy()

    # -- events from the network thread ---------------------------------------

    def _drain_events(self) -> None:
        try:
            for _ in range(500):  # bounded work per frame keeps the window responsive
                session, kind, payload = self.events.get_nowait()
                if session is not self.session:
                    continue  # late event from a closed session
                if kind == "state":
                    state, text = payload
                    self._set_state(state, text)
                    self.log("error" if state in (State.STOPPED, State.RETRY_WAIT) else
                             "ok" if state == State.ONLINE else "info", f"{state}: {text}")
                    if state in (State.STOPPED, State.DISCONNECTED):
                        self.session = None
                        self._update_buttons()
                elif kind == "log":
                    self.log(*payload)
                elif kind == "command":
                    self._on_command(*payload)
                elif kind == "unconfirmed":
                    self._send_again(*payload)
        except queue.Empty:
            pass
        self.root.after(50, self._drain_events)

    def _send_again(self, addresses: list[str]) -> None:
        """The connection was lost before SCADALGERIA confirmed these tags: queue their newest values."""
        for address in addresses:
            self.waiting.setdefault(address, self.config.tags_by_address[address])
        self.log("info", f"{len(addresses)} value(s) were not confirmed before the connection was lost: "
                         "their newest values are sent again")

    def _heartbeat_tick(self) -> None:
        session = self.session
        if session is not None:
            if self.waiting and session.ready.is_set() and (not session.enforce_policy or session.bucket.available() >= 1):
                self._publish(list(self.waiting.values()))
            try:
                if session.heartbeat_if_due():
                    self.log("info", "Heartbeat sent (an empty telemetry batch keeps the connection online)")
            except Exception as error:
                self.log("error", f"Heartbeat failed: {error}")
        self.root.after(1000, self._heartbeat_tick)

    def _on_command(self, record: CommandRecord) -> None:
        stamp = time.strftime("%H:%M:%S")
        delivery = "—" if record.delivery_ms is None else f"{record.delivery_ms} ms"
        tag = self.config.tags_by_address.get(record.address) if self.config and isinstance(record.address, str) else None
        data_type = tag.data_type if tag else "String"
        iid = self.command_tree.insert("", 0, tags=(record.outcome,), values=(
            stamp, record.outcome, record.address or "", "" if record.value is None else _fmt_raw(record.value),
            "" if record.applied is None else display_value(data_type, record.applied),
            "yes" if record.result_sent else "no", delivery, f"{record.bytes_in} / {record.bytes_out} B",
            record.detail, record.command_id))
        self.command_iids.append(iid)
        if len(self.command_iids) > COMMAND_ROWS_MAX:
            self.command_tree.delete(self.command_iids.pop(0))
        level = "ok" if record.outcome in (APPLIED, OVERRIDDEN, REDELIVERED) else \
            "error" if record.outcome in (INVALID, DROPPED) else "info"
        self.log(level, f"Command {record.command_id or '?'} on {record.address}: {record.outcome}. {record.detail}")
        if tag is None:
            return
        tag.last_update = stamp
        tag.last_info = f"command {record.outcome.lower()}"
        if record.outcome in (APPLIED, OVERRIDDEN):
            tag.value, tag.quality = record.applied, QUALITY_GOOD
        self._update_tag_rows([tag])
        if record.outcome in (APPLIED, OVERRIDDEN) and self.echo_var.get():
            self._publish([tag])

    def _clear_commands(self) -> None:
        self.command_tree.delete(*self.command_iids)
        self.command_iids.clear()

    # -- metrics -------------------------------------------------------------

    def _metric_rows(self) -> list[tuple[str, str, str]]:
        """(group, label, value). The set of rows never changes, so the view is built once."""
        session = self.session
        dash = "—"
        if session is None:
            m, state_text = Metrics(), self.state
            client_id = heartbeat = dash
        else:
            m, now = session.metrics, time.monotonic()
            state_text = f"{session.state} for {_fmt_duration(now - m.state_since)}"
            if session.state == State.RETRY_WAIT and m.retry_at is not None:
                state_text += f", next attempt in {max(0.0, m.retry_at - now):.0f} s"
            client_id = session.client_id
            heartbeat = f"next in {max(0.0, session.heartbeat_due_in()):.0f} s" if session.ready.is_set() else "not online"
        sent_mps, sent_bps = m.sent.rates()
        recv_mps, recv_bps = m.received.rates()
        batch_s, _ = m.telemetry.rates()
        tokens = f"{session.bucket.available():.1f} of {session.config.burst_capacity}" if session else dash
        return [
            ("Connection", "State", state_text),
            ("Connection", "Attempts", f"{m.attempts} ({m.connection_losses} connections lost)"),
            ("Connection", "Client ID", client_id),
            ("Connection", "Broker round-trip", _fmt_stat_ms(m.rtt)),
            ("Throughput (10 s)", "Sent", f"{_fmt_bytes(sent_bps)}/s, {sent_mps:.1f} msg/s"),
            ("Throughput (10 s)", "Received", f"{_fmt_bytes(recv_bps)}/s, {recv_mps:.1f} msg/s"),
            ("Totals", "Sent", f"{m.sent.total_messages} messages, {_fmt_bytes(m.sent.total_bytes)}"),
            ("Totals", "Received", f"{m.received.total_messages} messages, {_fmt_bytes(m.received.total_bytes)}"),
            ("Telemetry", "Batches", f"{batch_s:.1f}/s; {m.telemetry.total_messages} sent, {m.frames} values"),
            ("Telemetry", "Heartbeats", f"{m.heartbeats} sent, {heartbeat}"),
            ("Telemetry", "Held by policy", f"{m.rate_limited} batches (tokens {tokens})"),
            ("Commands", "Received", f"{m.commands} ({m.redelivered} repeated, {m.dropped} unreadable)"),
            ("Commands", "Outcomes", f"{m.applied} applied ({m.overridden} override), {m.refused} refused, "
                                     f"{m.invalid} invalid, {m.ignored} not answered"),
            ("Commands", "Results sent", str(m.results_sent)),
            ("Commands", "Delivery time", _fmt_stat_ms(m.delivery)),
            ("Packet size", "Telemetry", _fmt_size_stat(m.telemetry_size)),
            ("Packet size", "Command", _fmt_size_stat(m.command_size)),
            ("Packet size", "Command result", _fmt_size_stat(m.result_size)),
        ]

    def _refresh_metrics(self) -> None:
        for group, label, value in self._metric_rows():
            key = f"{group}/{label}"
            iid = self.metric_iids.get(key)
            if iid is None:
                parent = self.metric_iids.get(group)
                if parent is None:
                    parent = self.metric_iids[group] = self.metrics_view.insert("", "end", text=group, open=True)
                self.metric_iids[key] = self.metrics_view.insert(parent, "end", text=label, values=(value,))
                self.metric_values[key] = value
            elif self.metric_values[key] != value:  # redraw only what changed
                self.metric_values[key] = value
                self.metrics_view.item(iid, values=(value,))
        self.root.after(250, self._refresh_metrics)

    # -- status / log ----------------------------------------------------------

    def _set_state(self, state: str, text: str) -> None:
        self.state, self.state_detail = state, text
        self.status_dot.configure(fg=STATE_COLORS.get(state, STATE_COLORS[State.NO_CONFIG]))
        self.state_label.configure(text=state)
        self.status_text.configure(text=text)

    def _flash(self, text: str) -> None:
        self.status_text.configure(text=text)
        self.root.after(1500, lambda: self.status_text.configure(text=self.state_detail))

    def log(self, level: str, text: str) -> None:
        widget = self.log_text
        widget.configure(state="normal")
        widget.insert("end", f"{time.strftime('%H:%M:%S')}  {text}\n", (level,) if level in ("error", "ok") else ())
        lines = int(widget.index("end-1c").split(".")[0])
        if lines > LOG_MAX_LINES:
            widget.delete("1.0", f"{lines - LOG_MAX_LINES + 1}.0")
        widget.see("end")
        widget.configure(state="disabled")

    def _clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")


# ============================================================================
# STEP 9 OF 9: ENTRY POINT
#
#   run.sh / run.bat [path/to/scadalgeria-firmware.json] [--smoke-test]
#
#   Configuration: the path given, else SCADALGERIA_CONFIG_FILE, else the
#   newest valid scadalgeria-firmware*.json in the current or Downloads folder.
#   Loading a valid file connects at once.
# ============================================================================


def _enable_windows_dpi_awareness() -> None:
    """Crisp text on high-DPI Windows displays; a no-op elsewhere."""
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def main() -> None:
    import sys
    if tk is None:
        raise SystemExit("Tkinter is not available in this Python. Start the emulator with run.sh or run.bat "
                         "(they use a uv-managed Python that includes Tkinter).")
    _enable_windows_dpi_awareness()
    try:
        root = tk.Tk()
    except tk.TclError as error:
        raise SystemExit(f"Cannot open a window: {error}. Run the emulator from a desktop session.") from None
    app = EmulatorApp(root)
    smoke = "--smoke-test" in sys.argv
    paths = find_configuration_files([a for a in sys.argv[1:] if not a.startswith("--")])
    loaded = app.load_first_valid(paths, connect=not smoke) if paths else False
    if smoke:
        # Used by the install check: build the whole window, load the configuration if any, then exit.
        root.update()
        ok = not paths or loaded
        print(f"{APP_NAME} {APP_VERSION}: smoke test {'passed' if ok else 'FAILED'} "
              f"(Python {sys.version.split()[0]}, Tk {root.tk.call('info', 'patchlevel')})")
        app._on_close()
        raise SystemExit(0 if ok else 1)
    root.mainloop()


if __name__ == "__main__":
    main()
