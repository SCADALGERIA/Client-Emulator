<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/scadalgeria-wordmark-dark.svg">
    <img src="docs/scadalgeria-wordmark-light.svg" alt="SCADALGERIA" width="360">
  </picture>
</p>

# Client Emulator

A desktop app that behaves like a real device on a SCADALGERIA connection. Load the configuration file you downloaded from SCADALGERIA and it connects on its own. Then you can:

- see every **tag** of the connection, Input and Output,
- change **Input** values of every data type and see them sent at once, or publish them all on a timer with simulated values,
- receive **commands** for **Output** tags and choose the answer: **apply**, **refuse** with a reason, or **do not reply**,
- report the actual **output value** back, or make the device apply an **override** value instead of the commanded one,
- watch **live metrics**: throughput, round-trip time, command delivery time, packet sizes, totals and the connection state.

Use it to check that a connection, its API key and its tags work end to end before you write firmware.

[SCADALGERIA](https://scadalgeria.com) is a cloud SCADA and Industrial IoT platform for real-time supervision and control. [Create your workspace](https://app.scadalgeria.com/auth/register) · [Open the app](https://app.scadalgeria.com) · [Documentation](https://docs.scadalgeria.com)

![Client Emulator: tags, value editor and live metrics](docs/screenshot.png)

![Client Emulator: command answers and outcomes](docs/screenshot-commands.png)

## Start it

You only need **git** (and **curl** or **wget** on Linux). Python does not need to be installed: the launcher uses [uv](https://docs.astral.sh/uv/), which downloads a self-contained Python and the exact libraries on the first start.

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

The first start installs uv for your user only (no admin rights) and downloads Python and two libraries. This takes about a minute. Later starts are instant and work offline.

> Already use uv? `uv run scadalgeria_client_emulator.py` does the same.

## Use it

### 1. Prepare SCADALGERIA

You need a workspace with an active subscription: a free Draft workspace cannot connect devices yet.

1. <picture><source media="(prefers-color-scheme: dark)" srcset="docs/icons/connections-dark.svg"><img src="docs/icons/connections-light.svg" width="20" height="20" align="absmiddle" alt="Connections"></picture> **Studio → Connections →** <picture><source media="(prefers-color-scheme: dark)" srcset="docs/icons/add-dark.svg"><img src="docs/icons/add-light.svg" width="20" height="20" align="absmiddle" alt=""></picture> **Add connection**: create the connection for this device.
2. <picture><source media="(prefers-color-scheme: dark)" srcset="docs/icons/tag-dark.svg"><img src="docs/icons/tag-light.svg" width="20" height="20" align="absmiddle" alt="Tag"></picture> **Studio → Explorer →** <picture><source media="(prefers-color-scheme: dark)" srcset="docs/icons/add-dark.svg"><img src="docs/icons/add-light.svg" width="20" height="20" align="absmiddle" alt=""></picture> **New tag**: create the tags the device publishes (**Input**) and receives (**Output**), each on this connection.
3. <picture><source media="(prefers-color-scheme: dark)" srcset="docs/icons/api-keys-dark.svg"><img src="docs/icons/api-keys-light.svg" width="20" height="20" align="absmiddle" alt="API keys"></picture> **Access → API keys →** <picture><source media="(prefers-color-scheme: dark)" srcset="docs/icons/add-dark.svg"><img src="docs/icons/add-light.svg" width="20" height="20" align="absmiddle" alt=""></picture> **Create API key**: choose the connection and turn on **Send telemetry**, **Read commands** and **Acknowledge commands**.
4. <picture><source media="(prefers-color-scheme: dark)" srcset="docs/icons/copy-firmware-dark.svg"><img src="docs/icons/copy-firmware-light.svg" width="20" height="20" align="absmiddle" alt="Copy firmware configuration"></picture> **Studio → Connections →** select the connection **→ Copy firmware configuration →** <picture><source media="(prefers-color-scheme: dark)" srcset="docs/icons/download-dark.svg"><img src="docs/icons/download-light.svg" width="20" height="20" align="absmiddle" alt=""></picture> **Download JSON**. The file `scadalgeria-firmware.json` already contains the API key.

> [!WARNING]
> `scadalgeria-firmware.json` contains the device's API key: anyone who has the file can connect as this device. Keep it private. Never commit it, share it or copy it to a public place. If it leaks, delete the API key in SCADALGERIA, create a new one and download the configuration again.

### 2. Load the file

Any of these works, and each one connects straight away:

- **Do nothing.** At start-up the emulator loads the newest valid `scadalgeria-firmware*.json` from your **Downloads** folder (or the current folder).
- Click **Open JSON…** (it opens in Downloads).
- Click <picture><source media="(prefers-color-scheme: dark)" srcset="docs/icons/copy-dark.svg"><img src="docs/icons/copy-light.svg" width="20" height="20" align="absmiddle" alt=""></picture> **Copy** in SCADALGERIA, then **Paste** in the emulator.
- Give the path: `./run.sh path/to/scadalgeria-firmware.json` (Windows: `run.bat path\to\scadalgeria-firmware.json`).

The **Configuration** panel shows the connection, project and API key names, the broker, and how many tags of each direction and data type the file contains. The API key itself is never shown or logged.

Loading another file disconnects and switches to it. **Reload file** reads the same file again, for example after you download a new one over it. A file from an older version of SCADALGERIA is refused with a message asking you to download it again.

### 3. Drive inputs and outputs (Tags tab)

Select an **Input** tag and change its value. It is sent as soon as you finish:

| Data type | Editor | Sent when you |
|---|---|---|
| Boolean | **true** / **false**, and **Toggle** | click |
| Integer, Float | Number field with up and down arrows | press **Enter** or click outside the field |
| String | Text field | press **Enter** or click outside the field |
| DateTime | ISO-8601 UTC field and a **Now** button | press **Enter**, click **Now** or click outside the field |
| Json | Multi-line field and a **Format** button | click **Format** or outside the field |

Json must be an object or array. **Escape** restores the previous value. An invalid value is explained under the field and is not sent. Changing the **Quality** (Good, Uncertain, Bad) sends the value again with the new quality.

An **Output** tag belongs to SCADALGERIA, so editing it sends nothing until you click a button:

| Selected tag | Buttons |
|---|---|
| <picture><source media="(prefers-color-scheme: dark)" srcset="docs/icons/input-dark.svg"><img src="docs/icons/input-light.svg" width="20" height="20" align="absmiddle" alt=""></picture> **Input** | **Publish again** sends the current value once more. |
| <picture><source media="(prefers-color-scheme: dark)" srcset="docs/icons/output-dark.svg"><img src="docs/icons/output-light.svg" width="20" height="20" align="absmiddle" alt=""></picture> **Output** | **Report output value** sends the value as the device's actual output state. **Set override** makes the device apply this value instead of the commanded one, and still report success with the value it applied. **Clear override** goes back to applying the commanded value. |

Select several tags of the same data type and direction to set them together.

**Publish all inputs** sends every Input, and **Auto-publish every _n_ s** repeats it. With **Simulate values** on, each round toggles Booleans, moves Floats along a wave and counts Integers. A value you set yourself goes out at once and then stays: that tag is no longer simulated until you tick **Simulate values** again. If the period is too short for the telemetry policy, the shortest one that works is shown and the tags take turns, so each value is sent less often.

### 4. Choose how commands are answered (Commands tab)

| Option | What the device does | What SCADALGERIA shows |
|---|---|---|
| **Apply and send a success result** | Applies the commanded value (or the tag's override) and sends success with `{"appliedValue": …}` | **Equipment reported success** |
| **Refuse and send a failure result with this reason** | Changes nothing and sends failure with your reason | **Command failed**; your reason is recorded |
| **Do not reply (send no result)** | Changes nothing and sends nothing | **Command outcome not confirmed**, once the command expires |

**After applying, report the new output value as telemetry** is on by default. Keep it on when you use an override: SCADALGERIA shows the commanded value until the device reports another one. Every received command is listed with its outcome, commanded and applied values, whether a result was sent, delivery time and packet sizes.

## Every state, nothing hidden

### Connection states

The status line always shows exactly one of these:

| State | Meaning | Next |
|---|---|---|
| **No configuration** | No file loaded, or the file was refused (the reason is shown) | Load a file |
| **Connecting** | TLS handshake and MQTT CONNECT in progress | Subscribing, Waiting to reconnect or Stopped |
| **Subscribing** | Connected; subscribing to the commands topic | Online, Stopped if refused, or Waiting to reconnect if the connection closes first |
| **Online** | Telemetry and commands are live | Waiting to reconnect if the connection drops |
| **Waiting to reconnect** | The connection failed or dropped; the next attempt is counted down (about 1 s, 2 s, 4 s … 60 s) | Connecting |
| **Stopped** | A problem that retrying cannot fix: TLS check, API key refused, key not allowed, subscription refused (the reason is shown) | Fix it, then **Connect** or load a new file |
| **Disconnected** | You clicked **Disconnect** | **Connect** |

### Command outcomes

Each command packet gets exactly one outcome, checked in this order:

| # | Condition | Outcome | Result sent | Output tag |
|---|---|---|---|---|
| 1 | Packet unreadable or without an Id | **Dropped** | none | unchanged |
| 2 | Id already answered (a resend) | **Repeated** | the same result again | unchanged |
| 3 | Wrong field count or schema, expired, needs confirmation, unknown tag, Input tag, or wrong value type | **Invalid** | failure with the reason | unchanged |
| 4 | Option *Do not reply* | **Not answered** | none | unchanged |
| 5 | Option *Refuse* | **Refused** | failure with your reason | unchanged |
| 6 | The tag has an override | **Applied (override)** | success with the override value | set to the override |
| 7 | Otherwise | **Applied** | success with the commanded value | set to the commanded value |

The last 64 results are remembered by Id, so a resent command is never applied twice.

### Live metrics

| Group | Metric | Meaning |
|---|---|---|
| Connection | State | Current state and how long it has lasted; when waiting, the time to the next attempt |
| Connection | Attempts | Connection attempts and connections lost |
| Connection | Broker round-trip | Time from publishing a packet to the broker's acknowledgement (last, average, min, max) |
| Throughput (10 s) | Sent / Received | Bytes per second and messages per second over the last 10 seconds |
| Totals | Sent / Received | Messages and bytes since the session started |
| Telemetry | Batches | Batches per second, batches and values sent |
| Telemetry | Heartbeats | Heartbeats sent and when the next one is due |
| Telemetry | Held by policy | Times publishing was held back because the telemetry policy had no token left |
| Commands | Received, Outcomes, Results sent | Counts per outcome |
| Commands | Delivery time | Time from SCADALGERIA sending a command to it arriving here (includes any clock difference) |
| Packet size | Telemetry, Command, Command result | Last and largest packet |

**Respect telemetry policy** is on by default. Turn it off only to see what SCADALGERIA does with a device that floods: extra batches are discarded, and a sustained flood closes the connection for a 60 s cooldown.

## Protocol implemented

| Item | Value |
|---|---|
| Transport | MQTT **3.1.1** over TLS 1.2+, `CleanSession=true`, keep-alive 60 s, QoS 1 |
| Trust | Only `mqtt.caCertificatePem` from the file, hostname verified |
| Login | username = `mqtt.username`, password = `mqtt.password` (the API key) |
| ClientId | `emulator-<16 hex>`, new for each session |
| Packet | MessagePack `[ 2, Sequence, TransmitTimestampUnixMs, Body ]`, up to 1 MiB |
| Sequence | `max(last + 1, current Unix ms)`: always increasing, nothing written to disk |
| Telemetry | `[ Frames, null, 1 ]`, frame `[ Address, ValNum \| null, ValStr \| null, 0, Quality ]`, split at `maxOrdinaryFramesPerBatch` |
| Heartbeat | An empty batch after `heartbeatTimeoutSeconds / 2` without telemetry |
| Command | `[ Id, TagAddress, Value, Timestamp, Expiry, LeasedUntil, TraceId, RequiresConfirmation, Confirmed, 2 ]` |
| Result | `[ CommandId, Success, Error \| null, Data \| null, 1 ]` |

What SCADALGERIA does with every message is described in the [Examples README](https://github.com/SCADALGERIA/Examples#what-scadalgeria-does-with-each-message).

## Troubleshooting

| Message | Likely cause |
|---|---|
| `older format … does not include the API key` | The file comes from an earlier version of SCADALGERIA. Download it again. |
| `The API key in this file … must be 1 to 512 characters` | The file was edited or damaged. Download it again. |
| `TLS verification failed` | The broker certificate does not match the CA or host in the file. Download the file again. |
| `the API key in this file was rejected` | The API key does not match the username in the file: the file was edited or damaged. Download it again. |
| `not authorized` | The key was replaced, deleted, revoked or has expired, is bound to another connection or blocked by its IP allowlist, the connection is disabled, or the workspace has no active subscription. If the key was replaced, download the file again. |
| `Command subscription refused` or `Connection closed while subscribing to commands` | The key lacks the **Read commands** scope. |
| *Connection closed by SCADALGERIA or the network*, again and again right after Online | The key lacks the **Send telemetry** scope. |
| `service busy, or … cooldown` | Wait: the emulator retries by itself. |
| *Connection closed by SCADALGERIA or the network* right after another device connects | Only one client per connection: the newest one takes over. |
| `… value(s) were not confirmed before the connection was lost` | The connection dropped before SCADALGERIA acknowledged them. After reconnecting, the emulator sends the newest values of those tags again, within the telemetry policy. |
| `Not sent: the telemetry policy allows …` | You publish faster than the policy allows. The waiting values are sent automatically, with their newest value, as soon as the policy allows. For **Auto-publish**, raise the period to the value shown below it. |
| Values are published but the tag does not change | SCADALGERIA acknowledges a batch, then discards all of it if one value is outside its tag's engineering range, if a tag was changed or removed since the file was downloaded, or if this computer's clock is wrong by more than 60 s. |
| `Cannot open a window` (Linux) | Start it from a desktop session, not a bare SSH shell. |

A broker acknowledgement means the packet was received. To confirm that a value was accepted, look at the tag in SCADALGERIA.

## Run the tests

The tests check the configuration file rules, values for every data type, packet encoding, command answers, metrics, and what the Tags tab sends when you use it. They need no broker. The window tests are skipped when there is no display.

```bash
uv run --group test pytest
```

## Privacy

The configuration file contains the API key. Keep it private and delete copies you no longer need. The emulator uses the key only as the MQTT password: it never shows, logs or saves it. The screenshots show the real SCADALGERIA address and telemetry policy, with placeholder names, a local test broker and a simulated network delay.
