# SCADALGERIA Client Emulator

A desktop **Direct Firmware client emulator** for SCADALGERIA. Paste the firmware configuration copied from the platform, enter the API-key secret, and the emulator:

- picks up every **Tag** the Connection owns (Input and Output),
- connects to the platform over **MQTTS** (MQTT 3.1.1 + TLS, verified with the copied CA),
- publishes **Input** tag values (one at a time, all at once, or on a timer with simulated values),
- receives **commands** for **Output** tags, applies them to the emulated tag, and returns a command result.

Use it to check that a Connection, its API key, and its tags work end to end before you write or flash real firmware.

![Client Emulator](docs/screenshot.png)

## 🚀 Quick start

```bash
git clone https://github.com/SCADALGERIA/Client-Emulator.git
cd Client-Emulator
python -m pip install -r requirements.txt
python scadalgeria_client_emulator.py
```

Requirements: **Python 3.9+** with Tkinter.

| OS | Tkinter |
|---|---|
| Windows / macOS | Included with the python.org installer |
| Debian / Ubuntu | `sudo apt install python3-tk` |
| Fedora | `sudo dnf install python3-tkinter` |

## 🧭 How to use it

```text
Platform: Connections → your Direct Firmware connection → Copy firmware configuration
                 │
                 ▼
Emulator: Paste (or Open JSON…) → Load configuration
                 │
                 ▼
Emulator: API-key secret (Administration → Access → API Keys) → Connect
                 │
                 ▼
Tags tab: Input tags → set value + quality → Set & publish / Publish all / Auto-publish
Commands tab: Output-tag commands from the platform → applied → result returned
```

1. **Load the configuration.** Click **Paste**, or **Open JSON…** for a saved copy. The summary panel shows the broker, the source and key IDs, the topics, and the telemetry policy. The **Tags** tab lists every tag.
2. **Enter the API-key secret.** It must belong to the key in the copied `identity.keyId`. The emulator uses it only as the MQTT CONNECT password. It is never saved to disk or written into the configuration.
3. **Connect.** The status turns green when the TLS session is up and the command subscription is granted.
4. **Publish inputs.** Select one or more Input tags, type a value, pick a quality (Good / Uncertain / Bad), and click **Set & publish selected**. **Auto-publish** sends all inputs on a timer. With **Simulate changing values** on, the values change on each send: Booleans toggle, Floats follow a sine wave, Integers count up.
5. **Send commands from the platform** to Output tags. Each one appears in the **Commands** tab and updates its tag's value.
   - Untick **Auto-accept** to test how the platform handles a failed command.
   - Tick **Report applied output back as telemetry** to publish the applied value.

## 📋 Accepted configuration

| `schema` | `schemaVersion` | Where it comes from |
|---|---:|---|
| `scadalgeria.direct-firmware.provisioning` | 2 | **Copy firmware configuration** dialog |
| `scadalgeria.direct-firmware.connection` | 2 | Full firmware manifest |

A legacy `schemaVersion: 1` copy (plain TCP with the HMAC/AES envelope) is rejected with a message asking for a fresh copy.

The emulator also rejects a configuration that:
- contains secret material,
- belongs to a disabled Connection,
- uses a non-`mqtts` transport,
- has no CA certificate,
- contains a duplicate or unsupported tag.

## 🔐 Wire contract implemented

| Item | Value |
|---|---|
| Transport | MQTT **3.1.1** over TLS 1.2 / 1.3 with `CleanSession=true` |
| Trust | `mqtt.tls.caCertificatePem` from the copy, with hostname verification |
| Credentials | username = copied `mqtt.username`, password = API-key secret |
| ClientId | Random `emulator-<hex>`, unique for each running instance |
| QoS | Copied values (1) for telemetry, commands, and results |
| Packet | MessagePack `[ 2, Sequence, TransmitTimestampUnixMs, Body ]` |
| Telemetry body | `TagFrameBatchDto = [ Frames, TraceId\|null, 1 ]` |
| Tag frame | `[ Address, ValNum\|null, ValStr\|null, TsUnixMs=0, Quality ]` |
| Command body | `[ Id, TagAddress, Value, Timestamp, Expiry, LeasedUntil, TraceId, RequiresConfirmation, Confirmed, 2 ]` |
| Result body | `[ CommandId, Success, Error\|null, Data\|null, 1 ]` |

Values are encoded by data type:

| Data type | Field | Example |
|---|---|---|
| Float | `ValNum` | `42.5` |
| Integer | `ValNum` (whole number) | `7` |
| Boolean | `ValNum` 0 / 1 | `1`, `true`, `on` |
| String | `ValStr` | `Batch B-7` |
| DateTime | `ValStr` ISO-8601 UTC | `2026-12-21T10:00:00.000Z` |
| Json | `ValStr` valid JSON | `{"mode":"auto"}` |

Quality values: **192** Good, **64** Uncertain, **0** Bad. `TsUnixMs = 0` tells the platform to stamp the time when it receives the value.

### Behaviour that mirrors a real device

- **Sequence** strictly increases. It is stored per `keyId:sourceId` in `~/.scadalgeria-client-emulator/state.json` and never drops below the current Unix time in milliseconds, so it survives restarts and reinstalls.
- **Telemetry policy** from the copy is respected on the client side: batches are split at `maxOrdinaryFramesPerBatch`, and a token bucket enforces `sustainedBatchesPerSecond` and `burstCapacity`.
- **Commands** are validated before they are applied: schema 2, not expired, operator confirmation when required, a known Output tag, and a value matching the tag's data type.
- **Duplicate commands** are deduplicated by command Id. A QoS 1 redelivery gets the cached result instead of being applied twice.
- **Reconnects** use exponential backoff. A CONNECT rejected for bad credentials or authorization stops the client instead of retrying.

## 🩺 Troubleshooting

| Message | Likely cause |
|---|---|
| `TLS verification failed` | The broker certificate doesn't match the copied CA or host. Re-copy the configuration. |
| `bad username or password` | The secret doesn't belong to the copied `keyId`, or the configuration is out of date. |
| `not authorized` | The key is revoked or expired, the source is wrong, the key is missing a scope, or an IP allowlist blocks you. |
| `Broker refused the command subscription` | The key lacks `commands:read`. |
| `Telemetry rate limit reached` | You sent more than the copied policy allows. Wait a second, or raise the auto-publish period. |

A successful local publish (PUBACK) only shows that MQTT carried the message. To confirm the platform accepted the value, check the tag in SCADALGERIA.

## 🔒 Privacy

The copied JSON contains no secrets, but it does contain environment identifiers and tag names. Don't publish a real production copy. The screenshot above uses placeholder IDs and a local test broker.

## 📄 License

[Apache-2.0](LICENSE)
