# SCADALGERIA Client Emulator

A desktop **Direct Firmware client emulator** for SCADALGERIA. Paste the firmware configuration copied from the platform, enter the API-key secret, and the emulator acts like a real device:

- lists every **tag** of the connection (Input and Output),
- connects over **MQTTS** (MQTT 3.1.1 + TLS, verified with the copied CA),
- publishes **Input** values: one tag, all tags, or on a timer with simulated values,
- keeps the connection **online** with automatic heartbeats,
- receives **commands** for **Output** tags, applies them and returns a command result.

Use it to prove a connection, its API key and its tags work end to end before writing or flashing firmware.

![Client Emulator](docs/screenshot.png)

## 🚀 Start it (Windows and Linux)

You only need **git** and an internet connection. Python does **not** need to be installed: the launcher uses [uv](https://docs.astral.sh/uv/), which downloads a self-contained Python with Tkinter and the exact locked dependencies the first time.

### Windows

```bat
git clone https://github.com/SCADALGERIA/Client-Emulator.git
cd Client-Emulator
run.bat
```

Or double-click **`run.bat`** in File Explorer.

### Linux (and macOS)

```bash
git clone https://github.com/SCADALGERIA/Client-Emulator.git
cd Client-Emulator
./run.sh
```

The first start installs uv for your user only (no admin rights or sudo), downloads Python 3.12 and the two dependencies. That takes about a minute. Later starts are instant and work offline.

> Already use uv? `uv run scadalgeria_client_emulator.py` does the same thing.

## 🧭 Use it

1. **In SCADALGERIA**, open **Connections**, select your Direct Firmware connection, and click **Copy firmware configuration** (or **Download JSON**).
2. **In the emulator**, click **Paste** (or **Open JSON…** for the downloaded file). The summary shows the broker, the topics and the telemetry policy, and the **Tags** tab lists every tag.
3. **Enter the API-key secret** of the key bound to this connection (Administration → Access → API Keys). It needs the scopes `ingest:write`, `commands:read` and `commands:ack`. The secret is only used as the MQTT password; it is never saved.
4. Click **Connect**. The dot turns green when the session is ready.
5. **Input tags:** select one or more, type a value, choose a quality, and click **Set & publish selected**. **Publish all inputs** sends every input at once. **Auto-publish** sends them on a timer; with **Simulate changing values** on, Booleans toggle, Floats follow a sine wave and Integers count up.
6. **Output tags:** write the tag from SCADALGERIA. The command appears in the **Commands** tab and the tag's value updates.
   - Untick **Auto-accept** to reply with failure results.
   - Tick **Report applied output back as telemetry** to publish the applied value.

## 📋 The copied configuration

The emulator accepts the configuration exactly as the platform copies it (`schemaVersion` **3**). It contains only what a device needs:

```json
{
  "schema": "scadalgeria.direct-firmware.provisioning",
  "schemaVersion": 3,
  "mqtt": {
    "host": "mqtt.scadalgeria.com",
    "port": 8883,
    "caCertificatePem": "-----BEGIN CERTIFICATE-----\n...",
    "username": "...",
    "topics": { "telemetry": "...", "commands": "...", "commandResults": "..." }
  },
  "telemetryPolicy": {
    "sustainedBatchesPerSecond": 1,
    "burstCapacity": 3,
    "maxOrdinaryFramesPerBatch": 50,
    "heartbeatTimeoutSeconds": 60
  },
  "tags": [
    { "address": "di.input1", "dataType": "Boolean", "direction": "Input" },
    { "address": "do.output1", "dataType": "Boolean", "direction": "Output", "sourceAddress": "GPIO27" }
  ]
}
```

An older copy is rejected with a message asking you to copy it again.

## 🔐 Protocol implemented

| Item | Value |
|---|---|
| Transport | MQTT **3.1.1** over TLS 1.2 / 1.3, `CleanSession=true`, keep-alive 60 s |
| Trust | the copied `caCertificatePem`, loaded from memory, hostname verified |
| Credentials | username = copied `mqtt.username`, password = API-key secret |
| ClientId | random `emulator-<hex>` per running instance |
| QoS | 1 for telemetry, commands and results |
| Packet | MessagePack `[ 2, Sequence, TransmitTimestampUnixMs, Body ]` |
| Telemetry | `[ Frames, null, 1 ]`, frame `[ Address, ValNum\|null, ValStr\|null, 0, Quality ]` |
| Command | `[ Id, TagAddress, Value, Timestamp, Expiry, LeasedUntil, TraceId, RequiresConfirmation, Confirmed, 2 ]` |
| Result | `[ CommandId, Success, Error\|null, Data\|null, 1 ]` |

| Data type | Field | Example |
|---|---|---|
| Float | `ValNum` | `42.5` |
| Integer | `ValNum` (whole number) | `7` |
| Boolean | `ValNum` 0 / 1 | `1`, `true`, `on` |
| String | `ValStr` | `Batch B-7` |
| DateTime | `ValStr` ISO-8601 UTC | `2026-12-21T10:00:00.000Z` |
| Json | `ValStr` valid JSON | `{"mode":"auto"}` |

Behaviour that mirrors a real device:

- **Sequence** is `max(last + 1, current Unix ms)`: strictly increasing across restarts with no files written.
- **Telemetry policy** is respected: batches are split at `maxOrdinaryFramesPerBatch`, and a token bucket enforces `sustainedBatchesPerSecond` / `burstCapacity`.
- **Heartbeat:** when nothing was published for half of `heartbeatTimeoutSeconds`, an empty telemetry batch keeps the connection online.
- **Commands** are deduplicated by Id first (64-entry cache, O(1)); a redelivery gets the cached result. Then they are validated: schema 2, not expired, operator confirmation if required, a known **Output** tag, and a value matching the tag's data type.
- **Reconnects** back off exponentially. A CONNECT rejected for bad credentials or authorization stops instead of retrying.

## 🩺 Troubleshooting

| Message | Likely cause |
|---|---|
| `TLS verification failed` | The broker certificate does not match the copied CA or host. Copy the configuration again. |
| `bad username or password` | The secret does not belong to the key bound to this connection. |
| `not authorized` | The key is revoked or expired, bound to another source, missing a scope, or blocked by its IP allowlist. |
| `Broker refused the command subscription` | The key lacks `commands:read`. |
| `Telemetry rate limit reached` | More than the copied policy allows. Wait a second or raise the auto-publish period. |
| The emulator disconnects when a device connects | Only one client per connection: the newest session takes over. |
| `run.sh: Permission denied` | Run `sh run.sh`, or `chmod +x run.sh` once. |
| `Cannot open a window` (Linux) | Start it from a desktop session, not a bare SSH shell. |

A successful publish proves MQTT delivery. To confirm the platform accepted a value, look at the tag in SCADALGERIA.

## 🔒 Privacy

The copied JSON holds no secrets but does contain your topics and tag addresses. Don't publish a real copy. The screenshot uses a local test broker and placeholder IDs.

## 📄 License

[Apache-2.0](LICENSE)
