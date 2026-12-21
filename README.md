<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/scadalgeria-wordmark-dark.svg">
    <img src="docs/scadalgeria-wordmark-light.svg" alt="SCADALGERIA" width="360">
  </picture>
</p>

# Client Emulator

A desktop app that behaves exactly like a Direct Firmware device. Load the configuration downloaded from SCADALGERIA, type the API-key secret, and you can:

- see every **tag** of the connection (Input and Output),
- publish **Input** values one at a time, all at once, or on a timer with simulated values,
- receive **commands** for **Output** tags and choose how the device replies: **apply**, **refuse** or **ignore**,
- watch **live metrics**: broker round-trip, telemetry rate, packet sizes, command delivery time and every connection state.

Use it to prove a connection, its API key and its tags work end to end before writing firmware.

![Client Emulator: tags and live metrics](docs/screenshot.png)

![Client Emulator: command reply modes and outcomes](docs/screenshot-commands.png)

## 🚀 Start it

You only need **git**. Python does **not** need to be installed: the launcher uses [uv](https://docs.astral.sh/uv/), which fetches a self-contained Python (with its GUI toolkit) and the exact locked libraries on first start.

**Windows**

```bat
git clone https://github.com/SCADALGERIA/Client-Emulator.git
cd Client-Emulator
run.bat
```

You can also double-click **`run.bat`** in File Explorer.

**Linux and macOS**

```bash
git clone https://github.com/SCADALGERIA/Client-Emulator.git
cd Client-Emulator
./run.sh
```

The first start installs uv for your user only (no admin rights) and downloads Python and two libraries, which takes about a minute. Later starts are instant and work offline.

> Already use uv? `uv run scadalgeria_client_emulator.py` does the same.

## 🧭 Use it

### 1. Prepare SCADALGERIA

| | Step |
|---|---|
| <img src="docs/icons/connections.svg" width="20" alt="Connections"> | **Project → Connections → Add connection**: create a Direct Firmware connection. |
| <img src="docs/icons/tags.svg" width="20" alt="Tags"> | **Tags**: create the tags the device publishes (Input) and receives (Output) on that connection. |
| <img src="docs/icons/api-keys.svg" width="20" alt="API Keys"> | **Access → API Keys → Create API key**: pick the connection and the scopes **Send telemetry**, **Read commands** and **Acknowledge commands**. Keep the secret safe. |
| <img src="docs/icons/copy-firmware.svg" width="20" alt="Copy firmware configuration"> | **Connections → your connection → Copy firmware configuration**, then <img src="docs/icons/download.svg" width="14" alt=""> **Download JSON** (or <img src="docs/icons/copy.svg" width="14" alt=""> **Copy**). |

### 2. Load the configuration

Any of these works:

- **Do nothing:** at start-up the emulator loads the newest `scadalgeria-firmware*.json` from your **Downloads** folder (or the current folder).
- Click **Open JSON…** (it opens in Downloads).
- Click **Paste** after **Copy** in SCADALGERIA.
- Pass a path: `./run.sh path/to/scadalgeria-firmware.json` (Windows: `run.bat path\to\file.json`).

### 3. Connect

Type the **API-key secret** and press **Enter**. With **Auto-connect** ticked (the default), loading a configuration while a secret is already typed connects straight away. The secret is used only as the MQTT password: it is never saved or logged.

### 4. Drive inputs and outputs

| Tab | What you do |
|---|---|
| **Tags** | Select Input tags, type a value, pick a quality, then **Set & publish selected** or **Publish all inputs**. **Auto-publish** repeats every *n* seconds; **Simulate changing values** toggles Booleans, moves Floats along a wave and counts Integers. Output tags change only through commands. |
| **Commands** | Choose how the device replies to valid commands: **Apply and report success**, **Refuse and report failure** (with your own reason), or **Ignore** (send nothing, so the command times out in SCADALGERIA). Every received command is listed with its outcome, delivery time and packet sizes. |
| **Log** | Every state change, publish, heartbeat and command, newest last. |

## 🔎 Every state, nothing hidden

### Connection states

The status line always shows exactly one of these:

| State | Meaning | Next |
|---|---|---|
| **No configuration** | Nothing loaded, or the JSON was rejected (the reason is shown) | Load a configuration |
| **Ready to connect** | Configuration loaded, not connected | Type the secret and press Enter |
| **Connecting** | TLS handshake and MQTT CONNECT in progress | Subscribing, Waiting to reconnect or Stopped |
| **Subscribing** | CONNECT accepted; subscribing to the commands topic | Online, or Stopped if refused |
| **Online** | Commands subscribed at QoS 1; telemetry and commands are live | Waiting to reconnect if the connection drops |
| **Waiting to reconnect** | Connection failed or dropped; the next attempt is counted down (1 s, 2 s, 4 s … 60 s) | Connecting |
| **Stopped** | A problem retrying cannot fix: TLS verification, wrong secret, unusable key, refused subscription (reason shown) | Fix it, then Connect |

**Disconnect** returns to *Ready to connect* from any state.

### Command outcomes

Each command packet gets exactly one outcome, checked in this order:

| # | Condition | Outcome | Result sent | Output tag |
|---|---|---|---|---|
| 1 | Packet unreadable or without an Id | **Dropped** | none | unchanged |
| 2 | Id already answered (a resend) | **Redelivered** | the same result again | unchanged |
| 3 | Wrong field count or schema, expired, needs confirmation, unknown tag, Input tag, or wrong value type | **Invalid** | failure with the reason | unchanged |
| 4 | Reply mode *Ignore* | **Ignored** | none (SCADALGERIA times the command out) | unchanged |
| 5 | Reply mode *Refuse* | **Refused** | failure with your reason | unchanged |
| 6 | Otherwise | **Applied** | success, `{"appliedValue": …}` | updated (and published as telemetry if ticked) |

The last 64 results are remembered by Id, so a resent command never acts twice.

### Live metrics

| Metric | Meaning |
|---|---|
| Broker round-trip | Time from publishing a packet to the broker's acknowledgement (last, average, min, max) |
| Telemetry rate (10 s) | Batches and frames per second over the last 10 seconds |
| Telemetry sent | Totals, including heartbeats |
| Held back by policy | Batches the emulator did not send because the copied telemetry policy had no token left |
| Telemetry packet size | Size of the last and the largest telemetry packet |
| Next heartbeat | When the next empty batch is due if nothing else is published |
| Commands received / replies | Counts per outcome |
| Command delivery | Time from SCADALGERIA sending a command to it arriving here (includes any clock difference) |
| Command / result size | Size of the last command and result packets |
| Data sent / received | Totals for this session |

**Respect telemetry policy** is on by default. Turn it off only to see what SCADALGERIA does with a device that floods: extra batches are discarded, and a sustained flood closes the connection for a 60 s cooldown.

## 🔐 Protocol implemented

| Item | Value |
|---|---|
| Transport | MQTT **3.1.1** over TLS 1.2+, `CleanSession=true`, keep-alive 60 s, QoS 1 |
| Trust | Only the copied `caCertificatePem`, hostname verified |
| Login | username = copied `mqtt.username`, password = API-key secret |
| ClientId | `emulator-<16 hex>`, new for each connection session |
| Packet | MessagePack `[ 2, Sequence, TransmitTimestampUnixMs, Body ]`, ≤ 1 MiB |
| Sequence | `max(last + 1, current Unix ms)`: always increasing, no files written |
| Telemetry | `[ Frames, null, 1 ]`, frame `[ Address, ValNum \| null, ValStr \| null, 0, Quality ]`, split at `maxOrdinaryFramesPerBatch` |
| Heartbeat | An empty batch after `heartbeatTimeoutSeconds / 2` without telemetry |
| Command | `[ Id, TagAddress, Value, Timestamp, Expiry, LeasedUntil, TraceId, RequiresConfirmation, Confirmed, 2 ]` |
| Result | `[ CommandId, Success, Error \| null, Data \| null, 1 ]` |

What SCADALGERIA does with every message is described in the [Examples README](https://github.com/SCADALGERIA/Examples#what-scadalgeria-does-with-each-message).

## 🩺 Troubleshooting

| Message | Likely cause |
|---|---|
| `TLS verification failed` | The broker certificate does not match the copied CA or host. Download the configuration again. |
| `wrong API-key secret` | The secret does not belong to the key bound to this connection. |
| `not authorized` | The key is revoked or expired, bound to another connection, blocked by its IP allowlist, or the connection is disabled. |
| `Command subscription refused` | The key lacks the **Read commands** scope. |
| `service busy, or … cooldown` | Wait: the emulator retries automatically. |
| *Connection closed by the platform* right after a device connects | Only one client per connection: the newest one takes over. |
| `Not sent: Telemetry policy allows …` | You publish faster than the copied policy. Raise the auto-publish period. |
| `run.sh: Permission denied` | Run `sh run.sh`, or `chmod +x run.sh` once. |
| `Cannot open a window` (Linux) | Start it from a desktop session, not a bare SSH shell. |

A broker acknowledgement means the packet was received. To confirm a value was accepted, look at the tag in SCADALGERIA.

## 🔒 Privacy

The configuration file holds no secret, but it does contain your topics and tag addresses, so keep real copies private. The screenshot uses a local test broker and placeholder values.

## 📄 License

[Apache-2.0](LICENSE). Icons: [Lucide](https://lucide.dev) (ISC), as used in the SCADALGERIA interface.
