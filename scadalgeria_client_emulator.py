"""
SCADALGERIA Client Emulator — a desktop Direct Firmware device

Load the firmware configuration downloaded or copied from SCADALGERIA
(Project → Connections → your connection → Copy firmware configuration),
type the API-key secret, and the emulator behaves like a real device:

    1. Validates the configuration and lists every Tag (Input and Output).
    2. Connects with MQTT 3.1.1 over TLS, trusting only the copied CA.
    3. Publishes Input values (manually, all at once, or on a timer).
    4. Receives commands for Output tags and replies: apply, refuse, or ignore.
    5. Shows live metrics: broker round-trip, telemetry rate, packet sizes,
       command delivery time, and every connection state.

Start it with run.sh (Linux/macOS) or run.bat (Windows); see README.md.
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
APP_VERSION = "2.1.0"


# ============================================================================
# STEP 2 OF 9 — COPIED CONFIGURATION (provisioning schema v3)
#
#   Connections → your connection → Copy firmware configuration
#
#   {
#     "schema": "scadalgeria.direct-firmware.provisioning", "schemaVersion": 3,
#     "mqtt": { "host", "port", "caCertificatePem", "username",
#               "topics": { "telemetry", "commands", "commandResults" } },
#     "telemetryPolicy": { "sustainedBatchesPerSecond", "burstCapacity",
#                          "maxOrdinaryFramesPerBatch", "heartbeatTimeoutSeconds" },
#     "tags": [ { "address", "dataType", "direction" [, "sourceAddress"] } ]
#   }
#
# The copy holds only what a device needs. Fixed protocol constants (MQTT
# 3.1.1, CleanSession, QoS 1, TLS 1.2+, packet v2) are implemented here. The
# API-key secret is never part of it: it is typed into the emulator and used
# only as the MQTT CONNECT password.
# ============================================================================

PROVISIONING_SCHEMA = "scadalgeria.direct-firmware.provisioning"
PROVISIONING_SCHEMA_VERSION = 3
SUPPORTED_DATA_TYPES = ("Float", "Integer", "Boolean", "String", "DateTime", "Json")
SUPPORTED_DIRECTIONS = ("Input", "Output")
MAX_TAGS = 5000


class ConfigError(ValueError):
    """The pasted configuration cannot be used."""


@dataclass
class Tag:
    address: str
    data_type: str
    direction: str
    source_address: str | None = None
    # Runtime state shown in the GUI
    value: Any = None
    quality: int = 192
    last_update: str = ""
    last_info: str = ""


@dataclass
class EmulatorConfig:
    host: str
    port: int
    ca_pem: str
    username: str
    topic_telemetry: str
    topic_commands: str
    topic_command_results: str
    sustained_batches_per_second: float
    burst_capacity: int
    max_frames_per_batch: int
    heartbeat_timeout_seconds: int
    tags: list[Tag] = field(default_factory=list)
    tags_by_address: dict[str, Tag] = field(default_factory=dict)

    @property
    def broker_url(self) -> str:
        return f"mqtts://{self.host}:{self.port}"


def _obj(value: Any, name: str) -> dict:
    if not isinstance(value, dict):
        raise ConfigError(f"'{name}' is missing or is not an object")
    return value


def _str(mapping: dict, key: str, name: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"'{name}.{key}' is missing or empty")
    return value


def _positive(mapping: dict, key: str, name: str) -> int | float:
    value = mapping.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        raise ConfigError(f"'{name}.{key}' must be a positive number")
    return value


_SECRET_KEY_SUFFIXES = ("secret", "password", "apikey", "token", "privatekey")


def _has_secret_key(value: Any) -> bool:
    """True when any object key looks like secret material (keys only, never values)."""
    if isinstance(value, list):
        return any(_has_secret_key(item) for item in value)
    if isinstance(value, dict):
        return any(str(key).lower().endswith(_SECRET_KEY_SUFFIXES) or _has_secret_key(child)
                   for key, child in value.items())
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

    if root.get("schema") != PROVISIONING_SCHEMA or root.get("schemaVersion") != PROVISIONING_SCHEMA_VERSION:
        raise ConfigError(
            f"Unsupported configuration (schema '{root.get('schema')}', version {root.get('schemaVersion')!r}). "
            "Copy it again from SCADALGERIA: Connections → Copy firmware configuration (schema v3)."
        )
    if _has_secret_key(root):
        raise ConfigError("The pasted JSON appears to contain a secret. The API-key secret must never be in the configuration.")

    broker = _obj(root.get("mqtt"), "mqtt")
    topics = _obj(broker.get("topics"), "mqtt.topics")
    policy = _obj(root.get("telemetryPolicy"), "telemetryPolicy")

    port = broker.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535 or port == 1883:
        raise ConfigError("mqtt.port must be the MQTTS port (1–65535, never 1883)")
    ca_pem = _str(broker, "caCertificatePem", "mqtt")
    if "-----BEGIN CERTIFICATE-----" not in ca_pem:
        raise ConfigError("mqtt.caCertificatePem is not a PEM certificate")

    raw_tags = root.get("tags")
    if not isinstance(raw_tags, list) or len(raw_tags) > MAX_TAGS:
        raise ConfigError(f"'tags' must be an array of at most {MAX_TAGS} tags")
    tags: list[Tag] = []
    by_address: dict[str, Tag] = {}
    for index, raw in enumerate(raw_tags):
        raw = _obj(raw, f"tags[{index}]")
        address = _str(raw, "address", f"tags[{index}]")
        data_type, direction = raw.get("dataType"), raw.get("direction")
        if data_type not in SUPPORTED_DATA_TYPES:
            raise ConfigError(f"Tag '{address}' has unsupported dataType '{data_type}'")
        if direction not in SUPPORTED_DIRECTIONS:
            raise ConfigError(f"Tag '{address}' has unsupported direction '{direction}'")
        if address in by_address:
            raise ConfigError(f"Tag address '{address}' appears more than once")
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
        topic_telemetry=_str(topics, "telemetry", "mqtt.topics"),
        topic_commands=_str(topics, "commands", "mqtt.topics"),
        topic_command_results=_str(topics, "commandResults", "mqtt.topics"),
        sustained_batches_per_second=float(_positive(policy, "sustainedBatchesPerSecond", "telemetryPolicy")),
        burst_capacity=int(_positive(policy, "burstCapacity", "telemetryPolicy")),
        max_frames_per_batch=int(_positive(policy, "maxOrdinaryFramesPerBatch", "telemetryPolicy")),
        heartbeat_timeout_seconds=int(_positive(policy, "heartbeatTimeoutSeconds", "telemetryPolicy")),
        tags=tags,
        tags_by_address=by_address,
    )


# ============================================================================
# STEP 3 OF 9 — TAG VALUES PER DATA TYPE
#
#   Telemetry frame = [ Address, ValNum|null, ValStr|null, TsUnixMs, Quality ]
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
# STEP 4 OF 9 — SEQUENCE + COMMAND-RESULT CACHE (O(1), bounded, no disk I/O)
#
# Every packet carries a Sequence that must keep increasing for the whole life
# of the device; the platform rejects a Sequence it has already seen. With a
# UTC-synchronized clock this needs no storage:
#
#     seq = max(lastSeq + 1, currentUnixMs)
#
# Command results are cached by command Id (64 entries, O(1) lookup and
# oldest-first eviction) so a QoS-1 redelivery is answered without applying
# the command twice.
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
# STEP 5 OF 9 — PACKET CODEC (MessagePack, packet schemaVersion 2)
#
#   Packet = [ Version=2, Sequence:uint64, TransmitTimestampUnixMs:uint64, Body ]
#
# Body is native MessagePack (not bytes):
#   telemetry      -> [ Frames, TraceId|null, 1 ]
#   commands       -> [ Id, TagAddress, Value, Timestamp, Expiry (Unix s),
#                       LeasedUntil|null, TraceId|null,
#                       RequiresConfirmation, Confirmed, 2 ]
#   commandResults -> [ CommandId, Success, Error|null, Data|null, 1 ]
# TLS protects the transport; the identity comes from the authenticated session.
# ============================================================================


MAX_PACKET_BYTES = 1_048_576


def now_ms() -> int:
    return time.time_ns() // 1_000_000


_packers = threading.local()  # one reusable Packer per thread (GUI and network)


def encode_packet(body: list, sequence: int, max_bytes: int) -> bytes:
    packer = getattr(_packers, "packer", None)
    if packer is None:
        packer = _packers.packer = msgpack.Packer(use_bin_type=True, autoreset=True)
    payload = packer.pack([2, sequence, now_ms(), body])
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


class RateLimited(RuntimeError):
    """The local copy of the telemetry policy has no token left."""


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

    def available(self) -> float:
        with self.lock:
            return min(self.capacity, self.tokens + (time.monotonic() - self.updated) * self.rate)


# ============================================================================
# STEP 6 OF 9 — MQTTS SESSION, CONNECTION STATES AND METRICS
#
#   MQTT 3.1.1, CleanSession=true, keep-alive 60 s, unique ClientId per run,
#   username = copied mqtt.username, password = API-key secret,
#   TLS 1.2+ verified against the copied CA, hostname checked, QoS 1.
#
# One network thread owns the connection. It is always in exactly one of
# these states (there is no other):
#
#   READY ─Connect─► CONNECTING ─CONNACK accepted─► SUBSCRIBING ─SUBACK QoS 1─► ONLINE
#                     │      ▲                         │                          │
#                     │      └──── RETRY_WAIT ◄────────┴──── connection lost ◄────┘
#                     │           (1 s, 2 s, 4 s … 60 s, ±20 % jitter)
#                     └─ TLS / credential / authorization / subscription refusal ─► STOPPED
#   Disconnect (any state) ─► READY
#
# The GUI reads states and results through a queue, and metrics through plain
# counters, so Tkinter is only touched from its own thread.
# ============================================================================

KEEP_ALIVE_SECONDS = 60
MAX_RETRY_SECONDS = 60.0


class State:
    NO_CONFIG = "No configuration"
    READY = "Ready to connect"
    CONNECTING = "Connecting"
    SUBSCRIBING = "Subscribing"
    ONLINE = "Online"
    RETRY_WAIT = "Waiting to reconnect"
    STOPPED = "Stopped"


STATE_COLORS = {
    State.NO_CONFIG: "#6b7280", State.READY: "#6b7280", State.CONNECTING: "#d97706",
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
        raise ConfigError(f"The copied CA certificate could not be loaded: {error}") from None
    return context


# Paho 2 reports MQTT 3.1.1 CONNACK codes 1-5 as their MQTT 5 equivalents.
CONNACK_HINTS = {
    132: "the broker requires MQTT 3.1.1",
    133: "client identifier rejected (empty, longer than 128 bytes, or a persistent session was requested)",
    134: "wrong API-key secret for this connection",
    135: "not authorized: the API key is unknown, revoked or expired, bound to another connection, "
         "blocked by its IP allowlist, or the connection is disabled",
    136: "service busy, or this connection is in a 60 s cooldown after exceeding the telemetry policy",
}
FATAL_CONNACK = (132, 133, 134, 135)


class Metrics:
    """Counters read by the GUI. Every update and every read is O(1)."""

    WINDOW_SECONDS = 10

    def __init__(self) -> None:
        n = self.WINDOW_SECONDS
        self.slot_second = [-1] * n      # which wall second each slot holds
        self.slot_batches = [0] * n
        self.slot_frames = [0] * n
        self.batches = self.frames = self.heartbeats = self.rate_limited = 0
        self.bytes_out = self.bytes_in = 0
        self.last_telemetry_bytes = self.max_telemetry_bytes = 0
        self.last_command_bytes = self.last_result_bytes = 0
        self.rtt_last = self.rtt_min = self.rtt_max = self.rtt_avg = None
        self.delivery_ms = None
        self.commands = self.applied = self.refused = self.invalid = 0
        self.ignored = self.redelivered = self.dropped = 0
        self.connection_losses = 0
        self.online_since: float | None = None
        self.retry_at: float | None = None

    def count_batch(self, frames: int, size: int) -> None:
        second = int(time.monotonic())
        slot = second % self.WINDOW_SECONDS
        if self.slot_second[slot] != second:
            self.slot_second[slot], self.slot_batches[slot], self.slot_frames[slot] = second, 0, 0
        self.slot_batches[slot] += 1
        self.slot_frames[slot] += frames
        self.batches += 1
        self.frames += frames
        self.last_telemetry_bytes = size
        self.max_telemetry_bytes = max(self.max_telemetry_bytes, size)

    def rates(self) -> tuple[float, float]:
        """Batches/s and frames/s over the last WINDOW_SECONDS (fixed-size ring)."""
        now = int(time.monotonic())
        batches = frames = 0
        for i in range(self.WINDOW_SECONDS):
            if now - self.slot_second[i] < self.WINDOW_SECONDS:
                batches += self.slot_batches[i]
                frames += self.slot_frames[i]
        return batches / self.WINDOW_SECONDS, frames / self.WINDOW_SECONDS

    def record_rtt(self, ms: float) -> None:
        self.rtt_last = ms
        self.rtt_min = ms if self.rtt_min is None else min(self.rtt_min, ms)
        self.rtt_max = ms if self.rtt_max is None else max(self.rtt_max, ms)
        self.rtt_avg = ms if self.rtt_avg is None else self.rtt_avg * 0.9 + ms * 0.1


# Command reply modes chosen in the Commands tab.
REPLY_APPLY, REPLY_REFUSE, REPLY_IGNORE = "apply", "refuse", "ignore"

# Command outcomes shown in the Commands tab (one per received command packet).
APPLIED, REFUSED, INVALID, IGNORED, REDELIVERED, DROPPED = (
    "Applied", "Refused", "Invalid", "Ignored", "Redelivered", "Dropped")


@dataclass
class CommandRecord:
    command_id: str
    address: Any
    value: Any
    outcome: str
    detail: str
    applied: Any
    delivery_ms: int | None
    bytes_in: int
    bytes_out: int


class DeviceSession:
    def __init__(self, config: EmulatorConfig, api_key: str, events: queue.Queue) -> None:
        self.config = config
        self.events = events
        self.client_id = create_client_id()
        self.sequence = SequenceAndResults()
        self.metrics = Metrics()
        self.bucket = TokenBucket(config.sustained_batches_per_second, config.burst_capacity)
        self.state = State.READY
        self.ready = threading.Event()
        self.stop_event = threading.Event()
        self.command_mid: int | None = None
        self.fatal: str | None = None
        self.lost_reason: str | None = None
        self.reached_online = False
        self.last_telemetry = 0.0
        # Set from the GUI thread; read by the network thread (plain assignments).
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
        self.client.username_pw_set(config.username, password=api_key)
        self.client.tls_set_context(build_tls_context(config))
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_subscribe = self._on_subscribe
        self.client.on_message = self._on_message
        self.client.on_publish = self._on_publish
        self.thread = threading.Thread(target=self._run, name="mqtt-session", daemon=True)

    # -- lifecycle (network thread) -----------------------------------------

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        """Blocking; the GUI calls it from a worker thread."""
        self.stop_event.set()
        if self.thread.is_alive() and threading.current_thread() is not self.thread:
            self.thread.join(timeout=8)

    def emit(self, kind: str, *payload: Any) -> None:
        self.events.put((self, kind, payload))

    def _set_state(self, state: str, detail: str) -> None:
        self.state = state
        self.emit("state", state, detail)

    def _run(self) -> None:
        delay, attempt = 1.0, 0
        while not self.stop_event.is_set():
            attempt += 1
            self.fatal = self.lost_reason = None
            self.reached_online = False
            self.metrics.retry_at = None
            self._set_state(State.CONNECTING, f"Attempt {attempt}: TLS + MQTT CONNECT to "
                                              f"{self.config.broker_url} as {self.client_id}")
            try:
                self.client.connect(self.config.host, self.config.port, keepalive=KEEP_ALIVE_SECONDS)
                reason = self._pump()
            except ssl.SSLCertVerificationError as error:
                self.fatal = (f"TLS verification failed ({str(error.verify_message or error).rstrip('.')}): "
                              "the broker certificate does not match the copied CA certificate or host")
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
                delay, attempt = 1.0, 0
            wait = min(delay, MAX_RETRY_SECONDS) * random.uniform(0.8, 1.2)
            self.metrics.retry_at = time.monotonic() + wait
            self._set_state(State.RETRY_WAIT, f"{reason}. Next attempt in {wait:.1f} s")
            self.stop_event.wait(wait)
            delay = min(delay * 2, MAX_RETRY_SECONDS)
        self._set_state(State.READY, "Disconnected")

    def _pump(self) -> str:
        """Run the MQTT network loop until the connection ends; return why it ended."""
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
            text = f"CONNECT refused: {CONNACK_HINTS.get(value, str(reason_code))}"
            if value in FATAL_CONNACK:
                self.fatal = text  # will not fix itself: stop instead of hammering the broker
            else:
                self.lost_reason = text
            return
        self._set_state(State.SUBSCRIBING, "CONNECT accepted; subscribing to the commands topic (QoS 1)")
        result, self.command_mid = client.subscribe(self.config.topic_commands, qos=1)
        if result != mqtt.MQTT_ERR_SUCCESS:
            self.lost_reason = f"Subscribe could not be sent ({mqtt.error_string(result)})"

    def _on_subscribe(self, _client, _userdata, mid, reason_codes, _properties) -> None:
        if mid != self.command_mid:
            return
        code = reason_codes[0] if reason_codes else None
        if code is None or code.is_failure:
            self.fatal = ("Command subscription refused: the API key needs the "
                          "'Read commands' permission for this connection")
            return
        if int(code.value) != 1:
            self.fatal = f"Command subscription granted QoS {int(code.value)}; QoS 1 is required"
            return
        self.reached_online = True
        self.metrics.online_since = time.monotonic()
        self.ready.set()
        self._set_state(State.ONLINE, "Commands subscribed (QoS 1). Telemetry and commands are live.")

    def _on_disconnect(self, _client, _userdata, _flags, reason_code, _properties) -> None:
        was_online = self.ready.is_set()
        self.ready.clear()
        if self.lost_reason or self.fatal or self.stop_event.is_set():
            return
        if was_online:
            self.metrics.connection_losses += 1
            self.lost_reason = ("Connection closed by the platform or the network (another client may have taken "
                                "over this connection, or a packet broke a protocol rule)")
        else:
            self.lost_reason = f"Connection closed during setup ({reason_code})"

    def _on_publish(self, _client, _userdata, mid, _reason_code, _properties) -> None:
        now = time.perf_counter()
        sent = self._sent_at.pop(mid, None)
        if sent is None:
            self._acked_early[mid] = now  # PUBACK beat the publisher's bookkeeping
        else:
            self.metrics.record_rtt((now - sent) * 1000)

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
            self.metrics.record_rtt((acked - started) * 1000)
        else:
            self._sent_at[info.mid] = started
        self.metrics.bytes_out += len(payload)
        return len(payload)

    def publish_tags(self, tags: list[Tag]) -> tuple[int, int]:
        """Publish frames split by the copied batch limit. Returns (batches, bytes)."""
        if not self.ready.is_set():
            raise RuntimeError("Not online")
        size = self.config.max_frames_per_batch
        batches = total = 0
        for start in range(0, len(tags), size):
            chunk = tags[start:start + size]
            if self.enforce_policy and not self.bucket.try_take():
                self.metrics.rate_limited += 1
                raise RateLimited(f"Telemetry policy allows {self.config.sustained_batches_per_second:g} batch/s "
                                  f"(burst {self.config.burst_capacity}); {len(tags) - start} frame(s) not sent")
            sent = self._publish(self.config.topic_telemetry, [[build_tag_frame(t) for t in chunk], None, 1])
            self.metrics.count_batch(len(chunk), sent)
            self.last_telemetry = time.monotonic()
            batches, total = batches + 1, total + sent
        return batches, total

    def heartbeat_due_in(self) -> float:
        return self.config.heartbeat_timeout_seconds / 2 - (time.monotonic() - self.last_telemetry)

    def heartbeat_if_due(self) -> bool:
        """Keep the connection online: an empty batch is valid liveness telemetry."""
        if not self.ready.is_set() or self.heartbeat_due_in() > 0:
            return False
        if self.enforce_policy and not self.bucket.try_take():
            return False
        sent = self._publish(self.config.topic_telemetry, [[], None, 1])
        self.metrics.count_batch(0, sent)
        self.metrics.heartbeats += 1
        self.last_telemetry = time.monotonic()
        return True

    # ========================================================================
    # STEP 7 OF 9 — COMMANDS FOR OUTPUT TAGS
    #
    # Each received command packet ends in exactly one outcome, checked in
    # this order:
    #
    #   1. packet unreadable or without an Id   -> Dropped      (no result)
    #   2. Id already answered (QoS 1 resend)   -> Redelivered  (same result re-sent, output untouched)
    #   3. fails validation                     -> Invalid      (failure result with the reason)
    #   4. reply mode "Ignore"                  -> Ignored      (no result; the platform times it out)
    #   5. reply mode "Refuse"                  -> Refused      (failure result with your reason)
    #   6. otherwise                            -> Applied      (output updated, success result)
    #
    # Results of 3, 5 and 6 are cached by Id (64 entries, O(1)) for step 2.
    # ========================================================================

    def _handle_command(self, payload: bytes) -> None:
        received = now_ms()
        m = self.metrics
        m.commands += 1
        m.bytes_in += len(payload)
        m.last_command_bytes = len(payload)
        try:
            _seq, sent_ms, command = decode_packet(payload, MAX_PACKET_BYTES)
            if not isinstance(command, list) or not command or not isinstance(command[0], str) or not command[0]:
                raise ValueError("no valid command Id")
        except Exception as error:
            m.dropped += 1
            self.emit("command", CommandRecord("", None, None, DROPPED, f"Unreadable packet: {error}",
                                               None, None, len(payload), 0))
            return
        delivery = received - sent_ms
        m.delivery_ms = delivery
        command_id = command[0]
        address = command[1] if len(command) > 1 else None
        raw_value = command[2] if len(command) > 2 else None

        cached = self.sequence.cached_result(command_id)
        if cached is not None:
            m.redelivered += 1
            sent = self._publish(self.config.topic_command_results, cached)
            m.last_result_bytes = sent
            self.emit("command", CommandRecord(command_id, address, raw_value, REDELIVERED,
                                               "Already answered; the same result was re-sent",
                                               None, delivery, len(payload), sent))
            return

        applied = None
        try:
            applied = self._validate_command(command)
        except ValueError as error:
            outcome, result = INVALID, [command_id, False, str(error)[:256], None, 1]
            m.invalid += 1
        else:
            mode = self.reply_mode
            if mode == REPLY_IGNORE:
                m.ignored += 1
                self.emit("command", CommandRecord(command_id, address, raw_value, IGNORED,
                                                   "No result sent; SCADALGERIA will time the command out",
                                                   None, delivery, len(payload), 0))
                return
            if mode == REPLY_REFUSE:
                outcome = REFUSED
                result = [command_id, False, (self.refuse_reason.strip() or "Refused by device")[:256], None, 1]
                m.refused += 1
            else:
                outcome = APPLIED
                result = [command_id, True, None, json.dumps({"appliedValue": applied}), 1]
                m.applied += 1

        self.sequence.remember_result(command_id, result)
        sent = self._publish(self.config.topic_command_results, result)
        m.last_result_bytes = sent
        detail = f"Set to {applied!r}" if outcome == APPLIED else str(result[2])
        self.emit("command", CommandRecord(command_id, address, raw_value, outcome, detail,
                                           applied, delivery, len(payload), sent))

    def _validate_command(self, command: list) -> Any:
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
            return coerce_value(tag.data_type, value)
        except (ValueError, TypeError):
            raise ValueError(f"Value {value!r} is not a valid {tag.data_type}") from None


# ============================================================================
# STEP 8 OF 9 — GRAPHICAL USER INTERFACE
#
# Rendering stays instant: rows are updated in place (address -> row id, O(1)),
# metrics refresh 4 times per second and only cells that changed are redrawn,
# and the log and command history are bounded.
# ============================================================================

CONFIG_FILE_PATTERN = "scadalgeria-firmware*.json"
LOG_MAX_LINES = 2000
COMMAND_ROWS_MAX = 500
OUTCOME_COLORS = {APPLIED: "#047857", REFUSED: "#b45309", INVALID: "#b91c1c", IGNORED: "#6b7280",
                  REDELIVERED: "#1d4ed8", DROPPED: "#b91c1c"}

SAMPLE_HINT = (
    "Load the firmware configuration from SCADALGERIA:\n\n"
    "  Project → Connections → select your connection → Copy firmware configuration\n"
    "    • Download JSON, then click 'Open JSON…'   (scadalgeria-firmware.json in your\n"
    "      Downloads folder is also loaded automatically when the emulator starts)\n"
    "    • or Copy, then click 'Paste'\n\n"
    "Then type the API-key secret above and press Enter.\n"
    "The secret is used only as the MQTT password: never stored, never logged."
)


def downloads_folder() -> Path:
    return Path.home() / "Downloads"


def find_configuration_file(argv: list[str]) -> Path | None:
    """Command-line path, then SCADALGERIA_CONFIG_FILE, then the newest download."""
    for arg in argv:
        if arg.lower().endswith(".json"):
            return Path(arg).expanduser()
    env = os.environ.get("SCADALGERIA_CONFIG_FILE")
    if env:
        return Path(env).expanduser()
    newest: tuple[float, Path] | None = None
    for folder in (Path.cwd(), downloads_folder()):
        try:
            for path in folder.glob(CONFIG_FILE_PATTERN):
                mtime = path.stat().st_mtime
                if path.is_file() and (newest is None or mtime > newest[0]):
                    newest = (mtime, path)
        except OSError:
            continue
    return newest[1] if newest else None


def _fmt_ms(value: float | None) -> str:
    return "—" if value is None else f"{value:.0f} ms" if value >= 10 else f"{value:.1f} ms"


def _fmt_bytes(value: int) -> str:
    return f"{value} B" if value < 10_240 else f"{value / 1024:.1f} KiB" if value < 10_485_760 else f"{value / 1048576:.1f} MiB"


class EmulatorApp:
    def __init__(self, root: "tk.Tk") -> None:
        self.root = root
        self.events: queue.Queue = queue.Queue()
        self.config: EmulatorConfig | None = None
        self.session: DeviceSession | None = None
        self.simulator = Simulator()
        self.auto_job: str | None = None
        self.tags_by_iid: dict[str, Tag] = {}
        self.iid_by_address: dict[str, str] = {}
        self.metric_iids: list[str] = []
        self.metric_values: list[str] = []
        self.last_rate_log = 0.0

        root.title(f"{APP_NAME} {APP_VERSION}")
        root.geometry("1280x800")
        root.minsize(1000, 640)
        self._build_ui()
        self._show_hint()
        self._set_state(State.NO_CONFIG, "Load a firmware configuration to begin")
        root.after(100, self._drain_events)
        root.after(250, self._refresh_metrics)
        root.after(1000, self._heartbeat_tick)
        root.protocol("WM_DELETE_WINDOW", self._on_close)

    # -- layout --------------------------------------------------------------

    def _build_ui(self) -> None:
        style = ttk.Style(self.root)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("Treeview", rowheight=24)
        style.configure("Header.TLabel", font=("TkDefaultFont", 11, "bold"))
        style.configure("State.TLabel", font=("TkDefaultFont", 11, "bold"))

        bar = ttk.Frame(self.root, padding=(10, 8))
        bar.pack(fill="x")
        ttk.Button(bar, text="Open JSON…", command=self._open_file).pack(side="left")
        ttk.Button(bar, text="Paste", command=self._paste_clipboard).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Reload text", command=self._load_config).pack(side="left", padx=(6, 14))

        ttk.Label(bar, text="API-key secret:").pack(side="left")
        self.api_key = tk.StringVar(value=os.environ.get("SCADALGERIA_API_KEY", ""))
        self.key_entry = ttk.Entry(bar, textvariable=self.api_key, show="•", width=30)
        self.key_entry.pack(side="left", padx=(6, 4))
        self.key_entry.bind("<Return>", lambda _e: self._connect())
        self.show_key = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="Show", variable=self.show_key,
                        command=lambda: self.key_entry.configure(show="" if self.show_key.get() else "•")).pack(side="left")

        self.connect_btn = ttk.Button(bar, text="Connect", command=self._connect)
        self.connect_btn.pack(side="left", padx=(14, 0))
        self.disconnect_btn = ttk.Button(bar, text="Disconnect", command=self._disconnect, state="disabled")
        self.disconnect_btn.pack(side="left", padx=(6, 0))
        self.autoconnect_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="Auto-connect", variable=self.autoconnect_var).pack(side="left", padx=(12, 0))

        status = ttk.Frame(self.root, padding=(10, 0, 10, 6))
        status.pack(fill="x")
        self.status_dot = tk.Label(status, text="●", fg=STATE_COLORS[State.NO_CONFIG], font=("TkDefaultFont", 14))
        self.status_dot.pack(side="left", padx=(0, 4))
        self.state_label = ttk.Label(status, text="", style="State.TLabel")
        self.state_label.pack(side="left", padx=(0, 8))
        self.status_text = ttk.Label(status, text="")
        self.status_text.pack(side="left", fill="x", expand=True)

        paned = ttk.PanedWindow(self.root, orient="horizontal")
        paned.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        left = ttk.Frame(paned)
        paned.add(left, weight=2)
        ttk.Label(left, text="Firmware configuration (JSON)", style="Header.TLabel").pack(anchor="w")
        self.config_text = ScrolledText(left, height=6, wrap="none", font=("TkFixedFont", 9), undo=True)
        self.config_text.pack(fill="both", expand=True, pady=(4, 8))
        ttk.Label(left, text="Connection", style="Header.TLabel").pack(anchor="w")
        self.summary = ttk.Treeview(left, columns=("value",), show="tree", height=7)
        self.summary.column("#0", width=150, stretch=False)
        self.summary.column("value", width=320)
        self.summary.pack(fill="x", pady=(4, 8))
        ttk.Label(left, text="Live metrics", style="Header.TLabel").pack(anchor="w")
        self.metrics_view = ttk.Treeview(left, columns=("value",), show="tree", height=15)
        self.metrics_view.column("#0", width=180, stretch=False)
        self.metrics_view.column("value", width=290)
        self.metrics_view.pack(fill="x", pady=(4, 0))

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
        columns = ("address", "binding", "type", "direction", "value", "quality", "updated", "info")
        self.tag_tree = ttk.Treeview(body, columns=columns, show="headings", selectmode="extended")
        for column, title, width in (
            ("address", "Address", 130), ("binding", "Binding", 80), ("type", "Type", 70),
            ("direction", "Direction", 72), ("value", "Value", 100), ("quality", "Quality", 70),
            ("updated", "Updated", 70), ("info", "Last event", 130),
        ):
            self.tag_tree.heading(column, text=title)
            self.tag_tree.column(column, width=width, stretch=column in ("address", "value", "info"))
        self.tag_tree.tag_configure("Output", background="#eef2ff")
        scroll = ttk.Scrollbar(body, orient="vertical", command=self.tag_tree.yview)
        self.tag_tree.configure(yscrollcommand=scroll.set)
        self.tag_tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.tag_tree.bind("<<TreeviewSelect>>", lambda _e: self._on_tag_selected())

        editor = ttk.LabelFrame(frame, text="Inputs (device → SCADALGERIA)", padding=6)
        editor.pack(fill="x")
        ttk.Label(editor, text="Value:").grid(row=0, column=0, sticky="w")
        self.value_var = tk.StringVar()
        value_entry = ttk.Entry(editor, textvariable=self.value_var, width=26)
        value_entry.grid(row=0, column=1, padx=4, sticky="we")
        value_entry.bind("<Return>", lambda _e: self._publish_selected())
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
        ttk.Checkbutton(auto, text="Auto-publish every", variable=self.auto_var,
                        command=self._toggle_auto).pack(side="left")
        self.period_var = tk.StringVar(value="1")
        ttk.Spinbox(auto, from_=0.2, to=3600, increment=0.2, textvariable=self.period_var, width=6).pack(side="left", padx=4)
        ttk.Label(auto, text="s").pack(side="left")
        self.simulate_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(auto, text="Simulate changing values", variable=self.simulate_var).pack(side="left", padx=(12, 0))
        self.policy_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(auto, text="Respect telemetry policy (recommended)", variable=self.policy_var,
                        command=self._sync_session_options).pack(side="left", padx=(12, 0))

        self.selection_hint = ttk.Label(editor, text="Select Input tags to set a value. Output tags change only "
                                                     "through commands; see the Commands tab.", foreground="#4b5563")
        self.selection_hint.grid(row=2, column=0, columnspan=6, sticky="w", pady=(6, 0))
        return frame

    def _build_commands_tab(self, parent) -> "ttk.Frame":
        frame = ttk.Frame(parent, padding=6)
        modes = ttk.LabelFrame(frame, text="How this device replies to valid commands (SCADALGERIA → device)", padding=6)
        modes.pack(fill="x")
        self.reply_var = tk.StringVar(value=REPLY_APPLY)
        ttk.Radiobutton(modes, text="Apply and report success", value=REPLY_APPLY,
                        variable=self.reply_var, command=self._sync_session_options).grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(modes, text="Refuse and report failure with reason:", value=REPLY_REFUSE,
                        variable=self.reply_var, command=self._sync_session_options).grid(row=1, column=0, sticky="w")
        self.refuse_var = tk.StringVar(value="Refused by device")
        self.refuse_var.trace_add("write", lambda *_: self._sync_session_options())
        ttk.Entry(modes, textvariable=self.refuse_var, width=36).grid(row=1, column=1, sticky="w", padx=4)
        ttk.Radiobutton(modes, text="Ignore: send no result (the command times out in SCADALGERIA)", value=REPLY_IGNORE,
                        variable=self.reply_var, command=self._sync_session_options).grid(row=2, column=0, columnspan=2, sticky="w")
        self.echo_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(modes, text="After applying, publish the new output value as telemetry",
                        variable=self.echo_var).grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))
        ttk.Label(modes, text="Invalid commands (expired, unconfirmed, unknown or Input tag, wrong value type) always "
                              "get a failure result. A repeated command Id gets its first result again.",
                  foreground="#4b5563", wraplength=640).grid(row=4, column=0, columnspan=2, sticky="w", pady=(4, 0))

        columns = ("time", "outcome", "address", "value", "detail", "delivery", "bytes", "id")
        self.command_tree = ttk.Treeview(frame, columns=columns, show="headings")
        for column, title, width in (("time", "Received", 70), ("outcome", "Outcome", 90), ("address", "Tag", 110),
                                     ("value", "Value", 70), ("detail", "Detail", 230), ("delivery", "Delivery", 70),
                                     ("bytes", "In / out", 80), ("id", "Command Id", 200)):
            self.command_tree.heading(column, text=title)
            self.command_tree.column(column, width=width, stretch=column in ("detail", "id"))
        for outcome, color in OUTCOME_COLORS.items():
            self.command_tree.tag_configure(outcome, foreground=color)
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

    def _set_config_text(self, text: str, origin: str = "pasted text") -> None:
        if self.session is not None:
            messagebox.showinfo(APP_NAME, "Disconnect before loading another configuration")
            return
        self._clear_hint()
        self.config_text.delete("1.0", "end")
        self.config_text.insert("1.0", text)
        self._load_config(origin)

    def load_file(self, path: Path) -> None:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as error:
            self.log("error", f"Cannot read {path}: {error}")
            self._set_state(State.NO_CONFIG, f"Cannot read {path.name}: {error.strerror or error}")
            return
        self._set_config_text(text, str(path))

    def _open_file(self) -> None:
        initial = downloads_folder() if downloads_folder().is_dir() else Path.cwd()
        path = filedialog.askopenfilename(title="Open firmware configuration", initialdir=str(initial),
                                          filetypes=(("Firmware configuration", "*.json"), ("All files", "*.*")))
        if path:
            self.load_file(Path(path))

    def _paste_clipboard(self) -> None:
        try:
            self._set_config_text(self.root.clipboard_get(), "clipboard")
        except tk.TclError:
            messagebox.showwarning(APP_NAME, "The clipboard is empty or does not contain text")

    def _load_config(self, origin: str = "edited text") -> None:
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
            self._set_state(State.NO_CONFIG, f"Configuration rejected: {error}")
            self.log("error", f"Configuration rejected ({origin}): {error}")
            return
        self.config = config
        self._populate_summary(config)
        self._refresh_tags()
        inputs = sum(1 for t in config.tags if t.direction == "Input")
        self.log("ok", f"Configuration loaded from {origin}: {config.broker_url}, {len(config.tags)} tag(s) "
                       f"({inputs} input, {len(config.tags) - inputs} output)")
        if self.autoconnect_var.get() and self.api_key.get().strip():
            self._connect()
        else:
            self._set_state(State.READY, f"{len(config.tags)} tag(s) loaded. Type the API-key secret and press Enter.")
            self.key_entry.focus_set()

    def _populate_summary(self, config: EmulatorConfig | None) -> None:
        self.summary.delete(*self.summary.get_children())
        if config is None:
            return
        rows = [
            ("Broker", f"{config.broker_url}  (MQTT 3.1.1, TLS 1.2+, copied CA)"),
            ("Username", config.username),
            ("Telemetry topic", config.topic_telemetry),
            ("Commands topic", config.topic_commands),
            ("Results topic", config.topic_command_results),
            ("Telemetry policy", f"{config.sustained_batches_per_second:g} batch/s, burst {config.burst_capacity}, "
                                 f"≤ {config.max_frames_per_batch} frames per batch"),
            ("Heartbeat", f"offline after {config.heartbeat_timeout_seconds} s without telemetry; "
                          f"sent every {config.heartbeat_timeout_seconds / 2:g} s when idle"),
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
        self.tag_count.configure(text=f"{shown} of {len(self.config.tags)} tag(s)")

    @staticmethod
    def _tag_row(tag: Tag) -> tuple:
        return (tag.address, tag.source_address or "", tag.data_type, tag.direction, display_value(tag),
                QUALITY_NAMES.get(tag.quality, tag.quality), tag.last_update, tag.last_info)

    def _update_tag_rows(self, tags: list[Tag]) -> None:
        for tag in tags:
            iid = self.iid_by_address.get(tag.address)
            if iid is not None:
                self.tag_tree.item(iid, values=self._tag_row(tag))

    def _selected_tags(self) -> list[Tag]:
        return [self.tags_by_iid[i] for i in self.tag_tree.selection() if i in self.tags_by_iid]

    def _on_tag_selected(self) -> None:
        tags = self._selected_tags()
        inputs = [t for t in tags if t.direction == "Input"]
        outputs = len(tags) - len(inputs)
        if outputs and not inputs:
            self.selection_hint.configure(text="Output tags change only through commands from SCADALGERIA. "
                                               "Choose how the device replies in the Commands tab.")
        elif outputs:
            self.selection_hint.configure(text=f"{len(inputs)} Input tag(s) will be published; "
                                               f"{outputs} Output tag(s) in the selection are skipped.")
        else:
            self.selection_hint.configure(text=f"{len(inputs)} Input tag(s) selected." if inputs else
                                          "Select Input tags to set a value.")
        if len(inputs) == 1:
            tag = inputs[0]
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
            values = [coerce_value(tag.data_type, self.value_var.get()) for tag in tags]
        except (ValueError, TypeError) as error:
            messagebox.showerror(APP_NAME, f"Invalid value for {tags[0].data_type}: {error}")
            return
        for tag, value in zip(tags, values):
            tag.value, tag.quality = value, quality
        self._update_tag_rows(tags)
        self._publish(tags)

    def _publish_all_inputs(self) -> None:
        if self.config:
            self._publish([t for t in self.config.tags if t.direction == "Input"])

    def _publish(self, tags: list[Tag]) -> bool:
        if not tags:
            self.log("info", "This connection has no Input tags to publish")
            return False
        if self.session is None or not self.session.ready.is_set():
            self.log("error", "Not online: connect before publishing")
            self._flash("Not online")
            return False
        try:
            batches, size = self.session.publish_tags(tags)
        except RateLimited as error:
            if time.monotonic() - self.last_rate_log > 5:
                self.last_rate_log = time.monotonic()
                self.log("error", f"Not sent: {error}")
            return False
        except Exception as error:
            self.log("error", f"Publish failed: {error}")
            return False
        stamp = time.strftime("%H:%M:%S")
        for tag in tags:
            tag.last_update = stamp
            tag.last_info = "published"
        self._update_tag_rows(tags)
        preview = ", ".join(f"{t.address}={display_value(t)}" for t in tags[:4]) + (" …" if len(tags) > 4 else "")
        self.log("ok", f"Published {len(tags)} frame(s) in {batches} batch(es), {_fmt_bytes(size)}: {preview}")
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
            period = max(0.2, float(self.period_var.get()))
        except ValueError:
            period = 1.0
        if self.config and self.session and self.session.ready.is_set():
            inputs = [t for t in self.config.tags if t.direction == "Input"]
            if self.simulate_var.get():
                for tag in inputs:
                    tag.value = coerce_value(tag.data_type, self.simulator.next_value(tag))
            self._publish(inputs)
        self.auto_job = self.root.after(int(period * 1000), self._auto_tick)

    # -- connection ----------------------------------------------------------

    def _connect(self) -> None:
        if self.session is not None:
            return
        if self.config is None:
            self._load_config()
            if self.config is None:
                return
        api_key = self.api_key.get().strip()
        if not api_key:
            self._set_state(State.READY, "Type the API-key secret of the key bound to this connection")
            self.key_entry.focus_set()
            return
        try:
            self.session = DeviceSession(self.config, api_key, self.events)
        except Exception as error:
            self._set_state(State.STOPPED, f"Cannot start: {error}")
            self.log("error", f"Cannot start: {error}")
            return
        self._sync_session_options()
        self.session.start()
        self.connect_btn.configure(state="disabled")
        self.disconnect_btn.configure(state="normal")

    def _disconnect(self) -> None:
        if self.session is not None:
            session, self.session = self.session, None
            threading.Thread(target=session.stop, daemon=True).start()
        self.connect_btn.configure(state="normal")
        self.disconnect_btn.configure(state="disabled")
        self._set_state(State.READY if self.config else State.NO_CONFIG, "Disconnected")

    def _sync_session_options(self) -> None:
        session = self.session
        if session is None:
            return
        session.reply_mode = self.reply_var.get()
        session.refuse_reason = self.refuse_var.get()
        if session.enforce_policy and not self.policy_var.get():
            self.log("error", "Telemetry policy no longer enforced locally. SCADALGERIA still enforces it: "
                              "sustained excess closes the connection and delays reconnects.")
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
                    continue  # late event from a session that was closed
                if kind == "state":
                    state, text = payload
                    self._set_state(state, text)
                    self.log("error" if state in (State.STOPPED, State.RETRY_WAIT) else
                             "ok" if state == State.ONLINE else "info", f"{state}: {text}")
                    if state in (State.STOPPED, State.READY):
                        self.session = None
                        self.connect_btn.configure(state="normal")
                        self.disconnect_btn.configure(state="disabled")
                elif kind == "log":
                    self.log(*payload)
                elif kind == "command":
                    self._on_command(*payload)
        except queue.Empty:
            pass
        self.root.after(50, self._drain_events)

    def _heartbeat_tick(self) -> None:
        session = self.session
        if session is not None:
            try:
                if session.heartbeat_if_due():
                    self.log("info", "Heartbeat sent (an empty telemetry batch keeps the connection online)")
            except Exception as error:
                self.log("error", f"Heartbeat failed: {error}")
        self.root.after(1000, self._heartbeat_tick)

    def _on_command(self, record: CommandRecord) -> None:
        stamp = time.strftime("%H:%M:%S")
        delivery = "—" if record.delivery_ms is None else f"{record.delivery_ms} ms"
        self.command_tree.insert("", 0, tags=(record.outcome,), values=(
            stamp, record.outcome, record.address or "", "" if record.value is None else repr(record.value),
            record.detail, delivery, f"{record.bytes_in} / {record.bytes_out} B", record.command_id))
        children = self.command_tree.get_children()
        if len(children) > COMMAND_ROWS_MAX:
            self.command_tree.delete(*children[COMMAND_ROWS_MAX:])
        level = "ok" if record.outcome in (APPLIED, REDELIVERED) else "error" if record.outcome in (INVALID, DROPPED) else "info"
        self.log(level, f"Command {record.command_id or '?'} on {record.address}: {record.outcome}: {record.detail}")
        if self.config is None or not isinstance(record.address, str):
            return
        tag = self.config.tags_by_address.get(record.address)
        if tag is None:
            return
        tag.last_update = stamp
        tag.last_info = f"command {record.outcome.lower()}"
        if record.outcome == APPLIED:
            tag.value, tag.quality = record.applied, QUALITY_GOOD
        self._update_tag_rows([tag])
        if record.outcome == APPLIED and self.echo_var.get() and tag.direction == "Output":
            self._publish([tag])

    # -- metrics -------------------------------------------------------------

    def _metric_rows(self) -> list[tuple[str, str]]:
        session = self.session
        if session is None:
            return [("Session", "not connected")]
        m = session.metrics
        now = time.monotonic()
        batches_s, frames_s = m.rates()
        online = "—" if m.online_since is None else time.strftime("%H:%M:%S", time.gmtime(now - m.online_since))
        if session.state == State.RETRY_WAIT and m.retry_at is not None:
            online = f"next attempt in {max(0.0, m.retry_at - now):.0f} s"
        rtt = (f"{_fmt_ms(m.rtt_last)} (avg {_fmt_ms(m.rtt_avg)}, min {_fmt_ms(m.rtt_min)}, max {_fmt_ms(m.rtt_max)})"
               if m.rtt_last is not None else "—")
        heartbeat = (f"in {max(0.0, session.heartbeat_due_in()):.0f} s" if session.ready.is_set() else "—")
        return [
            ("Client ID", session.client_id),
            ("Online for", online),
            ("Connection losses", str(m.connection_losses)),
            ("Broker round-trip", rtt),
            ("Telemetry rate (10 s)", f"{batches_s:.1f} batch/s, {frames_s:.1f} frames/s"),
            ("Telemetry sent", f"{m.batches} batches, {m.frames} frames ({m.heartbeats} heartbeats)"),
            ("Held back by policy", f"{m.rate_limited} batch(es); {session.bucket.available():.1f}/"
                                    f"{session.config.burst_capacity} tokens"),
            ("Telemetry packet size", f"last {_fmt_bytes(m.last_telemetry_bytes)}, max {_fmt_bytes(m.max_telemetry_bytes)}"),
            ("Next heartbeat", heartbeat),
            ("Commands received", f"{m.commands} ({m.redelivered} repeated, {m.dropped} unreadable)"),
            ("Command replies", f"{m.applied} applied, {m.refused} refused, {m.invalid} invalid, {m.ignored} ignored"),
            ("Command delivery", "—" if m.delivery_ms is None else f"{m.delivery_ms} ms (includes clock difference)"),
            ("Command / result size", f"{_fmt_bytes(m.last_command_bytes)} / {_fmt_bytes(m.last_result_bytes)}"),
            ("Data sent / received", f"{_fmt_bytes(m.bytes_out)} / {_fmt_bytes(m.bytes_in)}"),
        ]

    def _refresh_metrics(self) -> None:
        rows = self._metric_rows()
        if len(rows) != len(self.metric_iids):
            self.metrics_view.delete(*self.metrics_view.get_children())
            self.metric_iids = [self.metrics_view.insert("", "end", text=label, values=(value,)) for label, value in rows]
            self.metric_values = [value for _, value in rows]
        else:
            for i, (_label, value) in enumerate(rows):
                if self.metric_values[i] != value:  # redraw only what changed
                    self.metric_values[i] = value
                    self.metrics_view.item(self.metric_iids[i], values=(value,))
        self.root.after(250, self._refresh_metrics)

    # -- status / log ----------------------------------------------------------

    def _set_state(self, state: str, text: str) -> None:
        self.status_dot.configure(fg=STATE_COLORS.get(state, STATE_COLORS[State.NO_CONFIG]))
        self.state_label.configure(text=state)
        self.status_text.configure(text=text)

    def _flash(self, text: str) -> None:
        previous = self.status_text.cget("text")
        self.status_text.configure(text=text)
        self.root.after(1500, lambda: self.status_text.configure(text=previous))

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
# STEP 9 OF 9 — ENTRY POINT
#
#   run.sh / run.bat [path/to/scadalgeria-firmware.json] [--smoke-test]
#
#   Configuration: the path given, else SCADALGERIA_CONFIG_FILE, else the
#   newest scadalgeria-firmware*.json in the current or Downloads folder.
#   Secret: typed in the window (or SCADALGERIA_API_KEY for automation).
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
        raise SystemExit("Tkinter is not available in this Python. Start the emulator with run.sh / run.bat "
                         "(they use a uv-managed Python that includes Tkinter).")
    _enable_windows_dpi_awareness()
    try:
        root = tk.Tk()
    except tk.TclError as error:
        raise SystemExit(f"Cannot open a window: {error}. Run the emulator from a desktop session.") from None
    app = EmulatorApp(root)
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    path = find_configuration_file(args)
    if path is not None:
        app.load_file(path)
    if "--smoke-test" in sys.argv:
        # Used by the install check: build the whole UI, load the configuration if any, then exit.
        root.update()
        ok = path is None or app.config is not None
        print(f"{APP_NAME} {APP_VERSION}: smoke test {'passed' if ok else 'FAILED'} "
              f"(Python {sys.version.split()[0]}, Tk {root.tk.call('info', 'patchlevel')})")
        app._on_close()
        raise SystemExit(0 if ok else 1)
    root.mainloop()


if __name__ == "__main__":
    main()
