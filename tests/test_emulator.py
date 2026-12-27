"""Unit tests for the SCADALGERIA Client Emulator protocol core (no broker, no window).

Run: uv run --group test pytest
"""

from __future__ import annotations

import json
import queue
import random
import re
import ssl
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import msgpack
import pytest

import scadalgeria_client_emulator as emu

SECRET = "scada_v1_UNIT-TEST-SECRET-must-never-appear-0123456789"
PEM = "-----BEGIN CERTIFICATE-----\nMIIBplaceholder\n-----END CERTIFICATE-----\n"
TAGS = [
    ("in.bool", "Boolean", "Input"), ("in.int", "Integer", "Input"), ("in.float", "Float", "Input"),
    ("in.str", "String", "Input"), ("in.dt", "DateTime", "Input"),
    ("out.bool", "Boolean", "Output"), ("out.int", "Integer", "Output"), ("out.float", "Float", "Output"),
    ("out.str", "String", "Output"), ("out.dt", "DateTime", "Output"), ("out.json", "Json", "Output"),
]


def make_document(**changes) -> dict:
    document = {
        "schema": emu.PROVISIONING_SCHEMA,
        "schemaVersion": 4,
        "device": {"connectionName": "Line 1", "projectName": "Plant", "apiKeyName": "Bench key"},
        "mqtt": {
            "host": "mqtt.example.test", "port": 8883, "caCertificatePem": PEM,
            "username": "v1:tenant:key:source", "password": SECRET,
            "topics": {"telemetry": "dev/telemetry", "commands": "dev/commands", "commandResults": "dev/results"},
        },
        "telemetryPolicy": {"sustainedBatchesPerSecond": 5, "burstCapacity": 10,
                            "maxOrdinaryFramesPerBatch": 2, "heartbeatTimeoutSeconds": 60},
        "tags": [{"address": a, "dataType": t, "direction": d} for a, t, d in TAGS],
    }
    for path, value in changes.items():
        target = document
        *parents, last = path.split("__")
        for parent in parents:
            target = target[parent]
        if value is _DELETE:
            target.pop(last, None)
        else:
            target[last] = value
    return document


_DELETE = object()


def parse(document: dict) -> emu.EmulatorConfig:
    return emu.parse_configuration(json.dumps(document))


def config_error(document: dict | str) -> str:
    text = document if isinstance(document, str) else json.dumps(document)
    with pytest.raises(emu.ConfigError) as caught:
        emu.parse_configuration(text)
    message = str(caught.value)
    assert SECRET not in message
    return message


# ---------------------------------------------------------------------------
# Schema v4 acceptance and rejection messages
# ---------------------------------------------------------------------------

def test_schema_v4_is_accepted():
    config = parse(make_document())
    assert (config.host, config.port, config.ca_pem, config.username) == ("mqtt.example.test", 8883, PEM,
                                                                          "v1:tenant:key:source")
    assert config.password == SECRET
    assert config.broker_url == "mqtts://mqtt.example.test:8883"
    assert (config.topic_telemetry, config.topic_commands, config.topic_command_results) == (
        "dev/telemetry", "dev/commands", "dev/results")
    assert (config.sustained_batches_per_second, config.burst_capacity) == (5.0, 10)
    assert (config.max_frames_per_batch, config.heartbeat_timeout_seconds) == (2, 60)
    assert (config.connection_name, config.project_name, config.api_key_name) == ("Line 1", "Plant", "Bench key")
    assert [tag.address for tag in config.tags] == [a for a, _, _ in TAGS]
    assert config.tags_by_address["out.json"].value == "{}"


def test_device_block_is_optional_display_metadata():
    config = parse(make_document(device=_DELETE))
    assert (config.connection_name, config.project_name, config.api_key_name) == ("", "", "")


def test_source_address_is_kept_when_present():
    document = make_document()
    document["tags"][0]["sourceAddress"] = "40001"
    assert parse(document).tags[0].source_address == "40001"


@pytest.mark.parametrize("version", [1, 2, 3])
def test_older_schema_versions_are_rejected_with_download_hint(version):
    message = config_error(make_document(schemaVersion=version))
    assert f"older format (version {version})" in message
    assert "does not include the API key" in message
    assert emu.DOWNLOAD_AGAIN in message


@pytest.mark.parametrize("version", [5, "4", None, True])
def test_unknown_schema_versions_are_rejected(version):
    message = config_error(make_document(schemaVersion=version))
    assert "unsupported format" in message
    assert "download the configuration again" in message


@pytest.mark.parametrize("text, expected", [
    ("", "empty"),
    ("   ", "empty"),
    ("{not json", "not a valid JSON file"),
    ("[]", "not a SCADALGERIA firmware configuration"),
    (json.dumps({"schema": "something.else", "schemaVersion": 4}), "not a SCADALGERIA firmware configuration"),
])
def test_unreadable_files_are_rejected(text, expected):
    assert expected in config_error(text)


@pytest.mark.parametrize("changes, expected", [
    ({"mqtt__port": 1883}, "never 1883"),
    ({"mqtt__port": 0}, "MQTTS port"),
    ({"mqtt__port": 70000}, "MQTTS port"),
    ({"mqtt__port": "8883"}, "MQTTS port"),
    ({"mqtt__caCertificatePem": "not a pem"}, "not a PEM certificate"),
    ({"mqtt__caCertificatePem": _DELETE}, "'mqtt.caCertificatePem' is missing"),
    ({"mqtt__password": _DELETE}, "API key is missing"),
    ({"mqtt__password": ""}, "API key is missing"),
    ({"mqtt__password": "   "}, "API key is missing"),
    ({"mqtt__password": 12345}, "API key is missing"),
    ({"mqtt__host": ""}, "'mqtt.host' is missing"),
    ({"mqtt__topics__commands": _DELETE}, "'mqtt.topics.commands' is missing"),
    ({"mqtt__topics": _DELETE}, "'mqtt.topics' is missing"),
    ({"telemetryPolicy__burstCapacity": 0}, "must be a positive number"),
    ({"telemetryPolicy__heartbeatTimeoutSeconds": True}, "must be a positive number"),
    ({"tags": "di.input1"}, "'tags' must be a list"),
])
def test_invalid_fields_are_rejected_with_clear_messages(changes, expected):
    message = config_error(make_document(**changes))
    assert expected in message


def test_password_length_limit_matches_scadalgeria():
    assert emu.PASSWORD_MAX_CHARACTERS == 512
    assert parse(make_document(mqtt__password="k" * 512)).password == "k" * 512
    message = config_error(make_document(mqtt__password="k" * 513))
    assert "1 to 512 characters" in message
    assert "k" * 513 not in message


@pytest.mark.parametrize("password", ["line\nbreak", "carriage\rreturn", "nul\0char"])
def test_password_with_line_breaks_is_rejected(password):
    assert "no line breaks" in config_error(make_document(mqtt__password=password))


@pytest.mark.parametrize("tag, expected", [
    ({"address": "x", "dataType": "Decimal", "direction": "Input"}, "unsupported data type 'Decimal'"),
    ({"address": "x", "dataType": "Float", "direction": "Both"}, "unsupported direction 'Both'"),
    ({"address": "in.bool", "dataType": "Boolean", "direction": "Input"}, "appears more than once"),
    ({"dataType": "Float", "direction": "Input"}, "address' is missing"),
    ("in.bool", "is not an object"),
])
def test_invalid_tags_are_rejected(tag, expected):
    document = make_document()
    document["tags"].append(tag)
    assert expected in config_error(document)


def test_too_many_tags_are_rejected():
    document = make_document(tags=[{"address": f"t{i}", "dataType": "Float", "direction": "Input"}
                                   for i in range(emu.MAX_TAGS + 1)])
    assert f"at most {emu.MAX_TAGS} tags" in config_error(document)


# ---------------------------------------------------------------------------
# The API key is never shown or logged
# ---------------------------------------------------------------------------

def test_configuration_repr_hides_the_password():
    config = parse(make_document())
    assert SECRET not in repr(config)
    assert SECRET not in str(config)


def test_source_uses_the_password_only_for_the_mqtt_connect():
    source = Path(emu.__file__).read_text(encoding="utf-8")
    uses = [line.strip() for line in source.splitlines() if re.search(r"\bconfig\.password\b", line)]
    assert uses == ["self.client.username_pw_set(config.username, password=config.password)"]


def test_bad_ca_is_reported_without_the_password():
    with pytest.raises(emu.ConfigError) as caught:
        emu.build_tls_context(parse(make_document()))
    assert "CA certificate in the file could not be loaded" in str(caught.value)
    assert SECRET not in str(caught.value)


def test_session_events_and_logs_never_contain_the_password(caplog):
    caplog.set_level("DEBUG")
    session, published, events = make_session()
    session.client.connect = mock.Mock(side_effect=OSError("connection refused"))
    session.start()
    deadline = time.monotonic() + 5
    states = []
    while time.monotonic() < deadline and emu.State.RETRY_WAIT not in states:
        try:
            _owner, kind, payload = events.get(timeout=0.5)
        except queue.Empty:
            continue
        states.append(payload[0] if kind == "state" else kind)
        assert SECRET not in repr(payload)
    session.stop()
    assert emu.State.RETRY_WAIT in states
    for mode in (emu.REPLY_APPLY, emu.REPLY_REFUSE, emu.REPLY_IGNORE):
        session.reply_mode = mode
        session._handle_command(command_packet(f"cmd-{mode}", "out.bool", True))
    session._handle_command(b"\x00garbage")
    remaining = drain(events)
    assert remaining
    assert SECRET not in repr(remaining)
    assert all(SECRET.encode() not in payload for _topic, payload in published)
    assert SECRET not in caplog.text


# ---------------------------------------------------------------------------
# Values per data type
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    (True, True), (False, False), (1, True), (0, False), (1.0, True),
    ("true", True), ("ON", True), (" yes ", True), ("1", True),
    ("false", False), ("off", False), ("No", False), ("0", False),
])
def test_boolean_values(raw, expected):
    assert emu.coerce_value("Boolean", raw) is expected


@pytest.mark.parametrize("raw", [2, -1, 0.5, "maybe", "", None])
def test_boolean_rejects_other_values(raw):
    with pytest.raises(ValueError):
        emu.coerce_value("Boolean", raw)


@pytest.mark.parametrize("raw, expected", [
    (5, 5), (-7, -7), ("42", 42), (" 3 ", 3), (4.0, 4), ("1e3", 1000), (2 ** 53 - 1, 2 ** 53 - 1),
])
def test_integer_values(raw, expected):
    value = emu.coerce_value("Integer", raw)
    assert value == expected and isinstance(value, int)


@pytest.mark.parametrize("raw", [True, 1.5, "abc", "nan", "inf", 2 ** 53, -(2 ** 53)])
def test_integer_rejects_other_values(raw):
    with pytest.raises(ValueError):
        emu.coerce_value("Integer", raw)


@pytest.mark.parametrize("raw, expected", [(1.25, 1.25), ("-3.5", -3.5), (7, 7.0), (" 0 ", 0.0)])
def test_float_values(raw, expected):
    value = emu.coerce_value("Float", raw)
    assert value == expected and isinstance(value, float)


@pytest.mark.parametrize("raw", [True, "abc", "nan", "-inf", float("inf")])
def test_float_rejects_other_values(raw):
    with pytest.raises(ValueError):
        emu.coerce_value("Float", raw)


def test_string_values():
    assert emu.coerce_value("String", "  keep spaces ") == "  keep spaces "
    assert emu.coerce_value("String", "") == ""
    with pytest.raises(ValueError):
        emu.coerce_value("String", 12)


@pytest.mark.parametrize("raw, expected", [
    ("2026-01-02T03:04:05Z", "2026-01-02T03:04:05.000Z"),
    ("2026-01-02T03:04:05.123456+00:00", "2026-01-02T03:04:05.123Z"),
    ("2026-01-02T05:04:05+02:00", "2026-01-02T03:04:05.000Z"),
    ("2026-01-02T03:04:05", "2026-01-02T03:04:05.000Z"),
])
def test_datetime_values_are_normalized_to_utc(raw, expected):
    assert emu.coerce_value("DateTime", raw) == expected


@pytest.mark.parametrize("raw", ["yesterday", "0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"])
def test_datetime_rejects_other_values(raw):
    with pytest.raises(ValueError):
        emu.coerce_value("DateTime", raw)


@pytest.mark.parametrize("text", ["[" * 200_000, '{"schema": ' + "9" * 5_000 + "}"])
def test_extreme_json_is_refused_with_a_message(text):
    assert "not a valid JSON file" in config_error(text)


def test_json_values():
    assert emu.coerce_value("Json", '{"a": 1}') == '{"a": 1}'
    assert emu.coerce_value("Json", {"a": [1, 2]}) == '{"a":[1,2]}'
    assert emu.coerce_value("Json", [1, "x"]) == '[1,"x"]'
    with pytest.raises(ValueError, match="valid JSON"):
        emu.coerce_value("Json", "{broken")


@pytest.mark.parametrize("raw, expected", [
    ("5", "object or array"), ('"text"', "object or array"), ("null", "object or array"),
    ('{"a": 1, "a": 2}', "repeat a property"), ('{"a": NaN}', "finite"), ('{"a": 1e999}', "finite"),
    ("[" * 33 + "]" * 33, "32 levels"), ("[" * 30_000 + "]" * 30_000, "32 levels"),
    (json.dumps([0] * 4096), "4096 values"), (json.dumps(["x" * 8193]), "8192 characters"),
    (json.dumps({"x" * 8193: 1}), "8192 characters"), (json.dumps(["x" * 8000] * 9), "65536 bytes"),
])
def test_json_that_scadalgeria_would_discard_is_rejected(raw, expected):
    with pytest.raises(ValueError, match=expected):
        emu.coerce_value("Json", raw)


def test_json_at_the_limits_is_accepted():
    for raw in ("[" * 32 + "]" * 32, json.dumps([0] * 4095), json.dumps(["x" * 8192])):
        assert emu.coerce_value("Json", raw) == raw


def test_string_length_is_limited_as_scadalgeria_counts_it():
    emoji = chr(0x1F600)
    assert emu.coerce_value("String", "x" * 8192) and emu.coerce_value("String", emoji * 4096)
    for text in ("x" * 8193, emoji * 4097):
        with pytest.raises(ValueError, match="8192 characters"):
            emu.coerce_value("String", text)


@pytest.mark.parametrize("data_type, value, frame", [
    ("Boolean", True, [1.0, None]),
    ("Integer", 12, [12.0, None]),
    ("Float", 2.5, [2.5, None]),
    ("String", "text", [None, "text"]),
    ("DateTime", "2026-01-02T03:04:05.000Z", [None, "2026-01-02T03:04:05.000Z"]),
    ("Json", '{"a":1}', [None, '{"a":1}']),
])
def test_tag_frames_set_exactly_one_value_field(data_type, value, frame):
    tag = emu.Tag(address="a.b", data_type=data_type, direction="Input", value=value, quality=emu.QUALITY_UNCERTAIN)
    assert emu.build_tag_frame(tag) == ["a.b", *frame, 0, 64]


@pytest.mark.parametrize("data_type", emu.SUPPORTED_DATA_TYPES)
def test_default_values_are_valid_for_their_type(data_type):
    value = emu.default_value(data_type)
    assert emu.coerce_value(data_type, value) == value


def test_display_and_editor_text():
    assert emu.display_value("Boolean", True) == "true"
    assert emu.display_value("Float", 1 / 3) == "0.333333"
    assert emu.display_value("String", None) == ""
    assert emu.editor_text("Boolean", False) == "0"
    assert emu.editor_text("Float", 0.1) == "0.1"
    assert emu.editor_text("Integer", 7) == "7"


# ---------------------------------------------------------------------------
# Packet encoding (MessagePack packet v2)
# ---------------------------------------------------------------------------

def test_encode_packet_layout():
    before = emu.now_ms()
    payload = emu.encode_packet([[["a", 1.0, None, 0, 192]], None, 1], 123, emu.MAX_PACKET_BYTES)
    version, sequence, timestamp, body = msgpack.unpackb(payload, raw=False)
    assert (version, sequence) == (2, 123)
    assert before <= timestamp <= emu.now_ms()
    assert body == [[["a", 1.0, None, 0, 192]], None, 1]


def test_decode_packet_round_trip():
    payload = emu.encode_packet(["id", "out.bool", True], 9, emu.MAX_PACKET_BYTES)
    sequence, timestamp, body = emu.decode_packet(payload, emu.MAX_PACKET_BYTES)
    assert sequence == 9 and timestamp > 0 and body == ["id", "out.bool", True]


def test_encode_packet_enforces_the_size_limit():
    with pytest.raises(ValueError, match="limit is 16"):
        emu.encode_packet(["x" * 64], 1, 16)


@pytest.mark.parametrize("payload, expected", [
    (b"", "empty"),
    (msgpack.packb([1, 1, 1, []]), "Unsupported packet"),
    (msgpack.packb({"v": 2}), "Unsupported packet"),
    (msgpack.packb([2, 1, 1]), "Unsupported packet"),
    (msgpack.packb([2, 0, 1, []]), "positive Sequence"),
    (msgpack.packb([2, 1, -5, []]), "positive Sequence"),
    (msgpack.packb([2, 1, 1, None]), "body is missing"),
])
def test_decode_packet_rejects_invalid_packets(payload, expected):
    with pytest.raises(ValueError, match=expected):
        emu.decode_packet(payload, emu.MAX_PACKET_BYTES)


def test_decode_packet_enforces_the_size_limit():
    with pytest.raises(ValueError, match="size limit"):
        emu.decode_packet(b"\x00" * 17, 16)


def test_sequence_always_increases():
    sequence = emu.SequenceAndResults()
    values = [sequence.next() for _ in range(1000)]
    assert values == sorted(set(values))
    assert values[0] >= emu.now_ms() - 5000


def test_result_cache_is_bounded_and_evicts_oldest_first():
    cache = emu.SequenceAndResults()
    for index in range(emu.MAX_CACHED_RESULTS + 5):
        cache.remember_result(f"c{index}", [f"c{index}"])
    assert len(cache.results) == emu.MAX_CACHED_RESULTS
    assert cache.cached_result("c0") is None
    assert cache.cached_result(f"c{emu.MAX_CACHED_RESULTS + 4}") == [f"c{emu.MAX_CACHED_RESULTS + 4}"]


# ---------------------------------------------------------------------------
# Command reply modes (apply, refuse, ignore) and output override
# ---------------------------------------------------------------------------

def make_session(document: dict | None = None):
    config = parse(document or make_document())
    events: queue.Queue = queue.Queue()
    with mock.patch.object(emu, "build_tls_context", return_value=ssl.create_default_context()):
        session = emu.DeviceSession(config, events)
    published: list[tuple[str, bytes]] = []

    def fake_publish(topic, payload, qos=0, retain=False):
        assert qos == 1 and retain is False
        published.append((topic, payload))
        return SimpleNamespace(rc=0, mid=len(published))

    session.client.publish = fake_publish
    return session, published, events


def command_packet(command_id, address, value, *, expiry_in=60, requires_confirmation=False, confirmed=False,
                   schema=2, fields=None):
    command = fields if fields is not None else [
        command_id, address, value, emu.now_ms(), int(time.time()) + expiry_in, None, None,
        requires_confirmation, confirmed, schema]
    return emu.encode_packet(command, emu.SequenceAndResults().next(), emu.MAX_PACKET_BYTES)


def drain(events: queue.Queue) -> list:
    items = []
    while True:
        try:
            items.append(events.get_nowait())
        except queue.Empty:
            return items


def commands(events: queue.Queue) -> list[emu.CommandRecord]:
    return [payload[0] for _owner, kind, payload in drain(events) if kind == "command"]


def results(session, published) -> list[list]:
    return [emu.decode_packet(payload, emu.MAX_PACKET_BYTES)[2]
            for topic, payload in published if topic == session.config.topic_command_results]


def test_apply_mode_applies_the_commanded_value():
    session, published, events = make_session()
    session._handle_command(command_packet("c1", "out.int", "41"))
    [record] = commands(events)
    assert record.outcome == emu.APPLIED and record.applied == 41 and record.result_sent
    assert record.detail == "Set to 41"
    assert results(session, published) == [["c1", True, None, json.dumps({"appliedValue": 41}), 1]]
    assert (session.metrics.commands, session.metrics.applied, session.metrics.results_sent) == (1, 1, 1)


@pytest.mark.parametrize("address, value, applied", [
    ("out.bool", 1, True),
    ("out.float", "2.5", 2.5),
    ("out.str", "hello", "hello"),
    ("out.dt", "2026-01-02T03:04:05Z", "2026-01-02T03:04:05.000Z"),
    ("out.json", {"k": 1}, '{"k":1}'),
])
def test_apply_mode_for_every_output_data_type(address, value, applied):
    session, published, events = make_session()
    session._handle_command(command_packet("c", address, value))
    [record] = commands(events)
    assert record.outcome == emu.APPLIED and record.applied == applied
    assert json.loads(results(session, published)[0][3]) == {"appliedValue": applied}


def test_output_override_replaces_the_commanded_value():
    session, published, events = make_session()
    session.config.tags_by_address["out.int"].override = 7
    session._handle_command(command_packet("c1", "out.int", 41))
    [record] = commands(events)
    assert record.outcome == emu.OVERRIDDEN and record.applied == 7
    assert record.detail == "Set to 7 instead of 41"
    assert results(session, published)[0][:3] == ["c1", True, None]
    assert json.loads(results(session, published)[0][3]) == {"appliedValue": 7}
    assert (session.metrics.applied, session.metrics.overridden) == (1, 1)


def test_clearing_the_override_applies_commanded_values_again():
    session, _published, events = make_session()
    tag = session.config.tags_by_address["out.bool"]
    tag.override = False
    session._handle_command(command_packet("c1", "out.bool", True))
    tag.override = None
    session._handle_command(command_packet("c2", "out.bool", True))
    assert [(r.outcome, r.applied) for r in commands(events)] == [(emu.OVERRIDDEN, False), (emu.APPLIED, True)]


def test_refuse_mode_sends_a_failure_with_the_reason():
    session, published, events = make_session()
    session.reply_mode = emu.REPLY_REFUSE
    session.refuse_reason = "  Maintenance in progress "
    session._handle_command(command_packet("c1", "out.bool", True))
    [record] = commands(events)
    assert record.outcome == emu.REFUSED and record.applied is None
    assert results(session, published) == [["c1", False, "Maintenance in progress", None, 1]]
    assert session.metrics.refused == 1


def test_refuse_mode_uses_a_default_reason_and_caps_its_length():
    session, published, _events = make_session()
    session.reply_mode = emu.REPLY_REFUSE
    session.refuse_reason = "   "
    session._handle_command(command_packet("c1", "out.bool", True))
    session.refuse_reason = "x" * 300
    session._handle_command(command_packet("c2", "out.bool", True))
    errors = [result[2] for result in results(session, published)]
    assert errors == ["Refused by device", "x" * 256]


def test_ignore_mode_sends_no_result_and_does_not_cache():
    session, published, events = make_session()
    session.reply_mode = emu.REPLY_IGNORE
    session._handle_command(command_packet("c1", "out.bool", True))
    [record] = commands(events)
    assert record.outcome == emu.IGNORED and not record.result_sent
    assert published == []
    assert session.metrics.ignored == 1 and session.metrics.results_sent == 0
    session.reply_mode = emu.REPLY_APPLY
    session._handle_command(command_packet("c1", "out.bool", True))
    assert [r.outcome for r in commands(events)] == [emu.APPLIED]


def test_redelivered_command_resends_the_cached_result_without_applying_again():
    session, published, events = make_session()
    packet = command_packet("c1", "out.int", 5)
    session._handle_command(packet)
    session.config.tags_by_address["out.int"].override = 99
    session.reply_mode = emu.REPLY_REFUSE
    session._handle_command(packet)
    first, second = commands(events)
    assert (first.outcome, second.outcome) == (emu.APPLIED, emu.REDELIVERED)
    assert second.applied is None
    sent = results(session, published)
    assert sent[0] == sent[1]
    assert session.metrics.redelivered == 1 and session.metrics.applied == 1


@pytest.mark.parametrize("kwargs, expected", [
    ({"address": "out.bool", "value": True, "expiry_in": -1}, "Command expired"),
    ({"address": "out.bool", "value": True, "requires_confirmation": True}, "requires operator confirmation"),
    ({"address": "out.bool", "value": True, "schema": 3}, "Unsupported command schema version 3"),
    ({"address": "missing.tag", "value": True}, "Unknown tag address 'missing.tag'"),
    ({"address": "in.bool", "value": True}, "is an Input"),
    ({"address": "out.int", "value": "abc"}, "is not a valid Integer"),
    ({"address": "out.json", "value": "{oops"}, "is not a valid Json"),
    ({"address": None, "value": None, "fields": ["c1", "out.bool", True]}, "exactly 10 fields"),
])
def test_invalid_commands_get_a_failure_result(kwargs, expected):
    session, published, events = make_session()
    session._handle_command(command_packet("c1", **kwargs))
    [record] = commands(events)
    assert record.outcome == emu.INVALID and expected in record.detail
    [result] = results(session, published)
    assert result[0] == "c1" and result[1] is False and expected in result[2]
    assert session.metrics.invalid == 1


def test_confirmed_command_is_applied():
    session, _published, events = make_session()
    session._handle_command(command_packet("c1", "out.bool", True, requires_confirmation=True, confirmed=True))
    assert commands(events)[0].outcome == emu.APPLIED


@pytest.mark.parametrize("payload", [b"\xc1", msgpack.packb([2, 1, 1, ["", "out.bool"]]),
                                     msgpack.packb([2, 1, 1, [42]])])
def test_unreadable_commands_are_dropped_without_a_result(payload):
    session, published, events = make_session()
    session._handle_command(payload)
    [record] = commands(events)
    assert record.outcome == emu.DROPPED and not record.result_sent
    assert published == [] and session.metrics.dropped == 1


# ---------------------------------------------------------------------------
# Telemetry, metrics counters and rates
# ---------------------------------------------------------------------------

def telemetry_bodies(session, published):
    return [emu.decode_packet(payload, emu.MAX_PACKET_BYTES)[2]
            for topic, payload in published if topic == session.config.topic_telemetry]


def test_publish_requires_an_online_session():
    session, _published, _events = make_session()
    with pytest.raises(RuntimeError, match="Not online"):
        session.publish_tags(session.config.tags[:1])


def test_publish_splits_batches_and_counts_frames():
    session, published, _events = make_session()
    session.ready.set()
    inputs = [tag for tag in session.config.tags if tag.direction == "Input"]
    batches, size = session.publish_tags(inputs)
    bodies = telemetry_bodies(session, published)
    assert batches == 3 and [len(body[0]) for body in bodies] == [2, 2, 1]
    assert all(body[1:] == [None, 1] for body in bodies)
    m = session.metrics
    assert size == sum(len(payload) for _topic, payload in published)
    assert (m.frames, m.telemetry.total_messages, m.sent.total_messages) == (5, 3, 3)
    assert m.telemetry.total_bytes == size and m.telemetry_size.count == 3


def test_policy_rate_limit_is_counted_and_can_be_disabled():
    document = make_document(telemetryPolicy__burstCapacity=1, telemetryPolicy__sustainedBatchesPerSecond=0.01)
    session, published, _events = make_session(document)
    session.ready.set()
    tag = session.config.tags[:1]
    session.publish_tags(tag)
    with pytest.raises(emu.RateLimited, match="burst 1") as caught:
        session.publish_tags(tag)
    assert caught.value.sent == 0 and session.metrics.rate_limited == 1
    session.enforce_policy = False
    session.publish_tags(tag)
    assert len(published) == 2


def test_heartbeat_is_an_empty_batch_sent_when_due():
    session, published, _events = make_session()
    assert session.heartbeat_if_due() is False  # not online yet
    session.ready.set()
    session.last_telemetry = 0.0
    assert session.heartbeat_if_due() is True
    assert telemetry_bodies(session, published) == [[[], None, 1]]
    assert session.heartbeat_if_due() is False  # just sent
    assert session.metrics.heartbeats == 1 and session.metrics.frames == 0


def test_puback_round_trip_is_measured_in_both_orders():
    session, _published, _events = make_session()
    session.ready.set()
    session.publish_tags(session.config.tags[:1])
    session._on_publish(None, None, 1, None, None)
    session._acked_early[2] = time.perf_counter() + 1  # PUBACK seen before publish() returned
    session.publish_tags(session.config.tags[:1])
    assert session.metrics.rtt.count == 2 and session.metrics.rtt.min >= 0


def test_command_metrics():
    session, _published, _events = make_session()
    session._handle_command(command_packet("c1", "out.bool", True))
    session._handle_command(b"\xc1")
    m = session.metrics
    assert (m.commands, m.applied, m.dropped, m.results_sent) == (2, 1, 1, 1)
    assert m.received.total_messages == 2 and m.command_size.count == 2
    assert m.delivery.count == 1 and m.result_size.count == 1


def test_rate_window_counts_the_last_ten_seconds():
    window = emu.RateWindow()
    clock = [1000.0]
    with mock.patch.object(emu.time, "monotonic", side_effect=lambda: clock[0]):
        for _ in range(3):
            window.add(100)
        clock[0] = 1004.0
        window.add(50)
        assert window.rates() == (0.4, 35.0)
        clock[0] = 1010.5
        assert window.rates() == (0.1, 5.0)  # the three packets at t=1000 left the window
        clock[0] = 1030.0
        assert window.rates() == (0.0, 0.0)
    assert (window.total_messages, window.total_bytes) == (4, 350)


def test_stat_tracks_last_min_max_and_average():
    stat = emu.Stat()
    for value in (10, 20, 5):
        stat.add(value)
    assert (stat.count, stat.last, stat.min, stat.max) == (3, 5, 5, 20)
    assert stat.avg == pytest.approx((10 * 0.9 + 20 * 0.1) * 0.9 + 5 * 0.1)


def test_token_bucket_allows_the_burst_then_refills():
    clock = [0.0]
    with mock.patch.object(emu.time, "monotonic", side_effect=lambda: clock[0]):
        bucket = emu.TokenBucket(rate=2, burst=3)
        assert [bucket.try_take() for _ in range(4)] == [True, True, True, False]
        clock[0] = 0.5 + bucket.MARGIN
        assert bucket.available() == pytest.approx(1.0)
        assert bucket.try_take() is True and bucket.try_take() is False
        clock[0] = 100.0
        assert bucket.available() == 3


def test_a_connection_closed_while_subscribing_names_the_missing_scope():
    session, _published, _events = make_session()
    session._set_state(emu.State.SUBSCRIBING, "")
    session._on_disconnect(session.client, None, None, "closed", None)
    assert "'Read commands' scope" in session.lost_reason and session.fatal is None


def test_no_batch_reaches_scadalgeria_over_its_limit():
    """Replays the server's bucket (whole tokens per second) with network delays of 30 to 200 ms."""
    rng = random.Random(1)
    clock = [0.0]
    with mock.patch.object(emu.time, "monotonic", side_effect=lambda: clock[0]):
        bucket = emu.TokenBucket(rate=1, burst=3)
        tokens, refilled, arrival, sent = 3, None, 0.0, 0
        while clock[0] < 2000:
            clock[0] += rng.choice((0.05, 0.3, 1.0, 1.01, 5.0))
            if not bucket.try_take():
                continue
            arrival = max(arrival, clock[0] + rng.uniform(0.03, 0.2))
            refilled = arrival if refilled is None else refilled
            whole = int(arrival - refilled)
            tokens, refilled = min(3, tokens + whole), refilled + whole
            assert tokens >= 1, f"discarded at {arrival:.2f} s"
            tokens, sent = tokens - 1, sent + 1
    assert sent > 1000


def test_publishing_every_second_is_never_held_back():
    clock = [0.0]
    with mock.patch.object(emu.time, "monotonic", side_effect=lambda: clock[0]):
        bucket = emu.TokenBucket(rate=1, burst=3)
        for _ in range(500):
            assert bucket.try_take()
            clock[0] += 1.0


CONNACK, PUBLISH, SUBSCRIBE = 0x20, 0x30, 0x80


def use_real_client(session) -> mock.Mock:
    """Undo make_session's fake publish: the real MQTT client then writes to the returned fake socket."""
    del session.client.publish
    socket = session.client._sock = mock.Mock()
    socket.send.side_effect = len
    session.ready.set()
    return socket


def written(socket: mock.Mock) -> list[int]:
    """The type of every packet written to the socket since the last call."""
    types = [call.args[0][0] & 0xF0 for call in socket.send.call_args_list]
    socket.send.reset_mock()
    return types


def test_publishing_leaves_the_socket_to_the_network_thread():
    session, _published, _events = make_session()
    socket = use_real_client(session)
    session.publish_tags(session.config.tags[:1])
    assert written(socket) == []  # the caller is the window thread
    session.client.loop_write()
    assert written(socket) == [PUBLISH]


def test_a_new_session_does_not_resend_the_unacknowledged_batches():
    session, _published, events = make_session()
    socket = use_real_client(session)
    for tag in (session.config.tags[0], session.config.tags[1], session.config.tags[0]):
        session.publish_tags([tag])
    session.client.loop_write()
    assert written(socket) == [PUBLISH] * 3

    session.client._messages_reconnect_reset()  # what paho does before it connects again
    session.client._in_packet.update(command=CONNACK, packet=bytearray(b"\x00\x00"))
    session.client._handle_connack()
    session.client.loop_write()
    assert written(socket) == [SUBSCRIBE]
    assert [payload for _owner, kind, payload in drain(events) if kind == "unconfirmed"] == [(["in.bool", "in.int"],)]


def test_a_dropped_command_result_is_not_reported_as_telemetry():
    session, _published, events = make_session()
    use_real_client(session)
    session._handle_command(command_packet("c1", "out.bool", True))
    session._on_connect(session.client, None, None, SimpleNamespace(is_failure=False, value=0), None)
    assert session.client.drop_out_messages() == []
    assert [kind for _owner, kind, _payload in drain(events)] == ["command", "state"]


def test_fatal_connack_codes_stop_instead_of_retrying():
    session, _published, events = make_session()
    session._on_connect(session.client, None, None, SimpleNamespace(is_failure=True, value=134), None)
    assert "API key in this file was rejected" in session.fatal
    session.fatal = None
    session._on_connect(session.client, None, None, SimpleNamespace(is_failure=True, value=136), None)
    assert session.fatal is None and "cooldown" in session.lost_reason
    drain(events)
