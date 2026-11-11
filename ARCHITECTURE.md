# Stone Timer System Architecture

This document describes the technical architecture of Stone Timer.

## System Overview

```
┌─────────────────────────────────────────────────────────────────────┐
│                         CURLING SHEET                               │
│                                                                     │
│  TEE LINE          NEAR HOG LINE (back)      FAR HOG LINE (front)   │
│     │                     │                       │                 │
│     ▼                     ▼                       ▼                 │
│  ┌──────┐              ┌──────┐                ┌──────┐             │
│  │Laser │◄────────────►│Laser │◄──────────────►│Laser │             │
│  └──┬───┘              └──┬───┘                └──┬───┘             │
│     v                     v                       v                 │
│     v                     v                       v                 │
│     v                     v                       v                 │
│  ┌──────┐              ┌──────┐                ┌──────┐             │
│  │Sensor│◄────────────►│Sensor│◄──────────────►│Sensor│             │
│  │      │  ~10m        │      │    ~30m        │      │             │
│  └──┬───┘              └──┬───┘                └──┬───┘             │
│     │                     │                       │                 │
└─────┼─────────────────────┼───────────────────────┼─────────────────┘
      │                     │                       │
      │ GPIO 17             │ GPIO 17 + 27          │ GPIO 17
      │                     │ (IR sensor)           │
      ▼                     ▼                       ▼
   ┌─────────┐         ┌─────────┐             ┌─────────┐
   │Pi Zero 2│         │ Pi 4    │             │Pi Zero 2│
   │  "tee"  │         │"hog_close"            │"hog_far"│
   │         │         │         │             │         │
   │  UDP    │────────►│ SERVER  │◄────────────│  UDP    │
   │ Client  │  :5000  │         │   :5000     │ Client  │
   └─────────┘         │   Web   │             └─────────┘
                       │   :8080 │
                       │         │
                       │ Display │
                       │ Speaker │
                       └────┬────┘
                            │
                            │ WebSocket + HTTP
                            ▼
                      ┌──────────────┐
                      │  Web Browser │
                      │ (Touchscreen │
                      │  or Phone)   │
                      └──────────────┘
```

## Component Responsibilities

### Pi 4 (Central Server)

**Location:** Near hog line (back line)

**Hardware:**
- Raspberry Pi 4 Model B
- Touch display (5" recommended)
- Speaker + amplifier (optional)
- LM393 timing sensor (hog_close)
- IR proximity sensor (arm trigger)
- Power bank

**Software Components:**

1. **`server/main.py`** - FastAPI server
   - HTTP API endpoints (`/api/*`)
   - WebSocket server (`/ws`)
   - UDP listener (port 5000)
   - State machine (idle → armed → measuring → completed)
   - History tracking
   - TTS integration

2. **Kiosk Mode** (`stonetimer-kiosk.service`)
   - Chromium in fullscreen
   - Auto-start on boot
   - Touch-optimized

3. **Network Services**
   - `hostapd` - Wi-Fi Access Point
   - `dnsmasq` - DHCP + DNS
   - `chrony` - NTP time server

**State Machine:**

```
┌──────┐  arm()   ┌───────┐  first   ┌───────────┐  hog_close  ┌───────────┐
│ IDLE ├─────────►│ ARMED ├─trigger─►│ MEASURING ├────────────►│ COMPLETED │
└──────┘          └───────┘          └───────────┘             └─────┬─────┘
   ▲                                                                 │
   └─────────────────────────────────────────────────────────────────┘
                          rearm() or timeout
```

### Pi Zero 2 W (Remote Sensors)

**Locations:**
- Tee line (device_id: "tee")
- Far hog line (device_id: "hog_far")

**Hardware:**
- Raspberry Pi Zero 2 W
- LM393 timing sensor
- Power bank

**Software Components:**

1. **`sensor/sensor_daemon.py`** - Sensor daemon
   - GPIO monitoring (gpiozero)
   - Timestamp capture (nanosecond precision)
   - UDP message sender
   - Runs as systemd service

**Operation:**
- Continuously monitors GPIO 17
- On trigger (laser beam break):
  1. Capture `time.time_ns()`
  2. Build JSON payload
  3. Send via UDP to server
- No state management (stateless)

### Web UI (`server/static/index.html`)

**Features:**
- Real-time display via WebSocket
- Touch-optimized buttons (large targets)
- Responsive design (works on phones)
- History table with scrolling
- Settings modal (speech config)

**Technologies:**
- Vanilla JavaScript (no framework)
- CSS Grid/Flexbox layout
- WebSocket API
- Fetch API for HTTP requests (commands and initial load; updates arrive over the WebSocket)
- Web Speech API for optional voice on the viewing device (a per-device switch
  stored in `localStorage`, separate from the timer speaker setting)

## Data Flow

### Typical Measurement Sequence

```
1. USER arms system (via button or IR sensor)
   └─► Server state: IDLE → ARMED
       └─► WebSocket broadcast: state_update
           └─► UI: status dot turns green
               └─► Optional: TTS speaks "ready to go"

2. Stone released, breaks TEE sensor
   └─► Pi Zero "tee" captures timestamp (t1)
       └─► UDP → Server :5000
           └─► Server: ARMED → MEASURING
               └─► Session.tee_time_ns = t1
                   └─► WebSocket broadcast

3. Stone passes NEAR HOG sensor
   └─► Pi 4 local GPIO interrupt (t2)
       └─► Server calculates: t2 - t1 = tee_to_hog_ms
           └─► Server: MEASURING → COMPLETED
               └─► Save to history
                   └─► TTS speaks time: "3 point 18"
                       └─► WebSocket broadcast
                           └─► UI displays time

4. Stone passes FAR HOG sensor (optional)
   └─► Pi Zero "hog_far" captures timestamp (t3)
       └─► UDP → Server :5000
           └─► Server updates last measurement
               └─► Calculate: t3 - t2 = hog_to_hog_ms
                   └─► Optional: TTS speaks hog-hog time
                       └─► WebSocket broadcast
```

## Network Architecture

### Wi-Fi Access Point (Pi 4)

```
┌───────────────────────────────────────────────────────────┐
│ Pi 4 (192.168.50.1)                                       │
│                                                           │
│ ┌────────────┐  ┌──────────┐  ┌────────────┐              │
│ │  hostapd   │  │ dnsmasq  │  │   chrony   │              │
│ │ (AP mode)  │  │ DHCP+DNS │  │ NTP server │              │
│ └────────────┘  └──────────┘  └────────────┘              │
│       │                │               │                  │
│       └────────────────┴───────────────┘                  │
│                        │                                  │
│                     wlan0                                 │
│                   SSID: stonetimer                         │
│                   PSK: stonetimer                          │
└────────────────────────┬──────────────────────────────────┘
                         │
          ┌──────────────┴──────────────┬─────────────────┐
          │                             │                 │
    ┌─────▼─────┐                 ┌─────▼─────┐    ┌─────▼─────┐
    │ Pi Zero   │                 │ Pi Zero   │    │  Phone /  │
    │  "tee"    │                 │ "hog_far" │    │  Tablet   │
    │ .50.10    │                 │ .50.11    │    │  .50.15   │
    └───────────┘                 └───────────┘    └───────────┘
```

**Services:**
- **hostapd:** Creates "stonetimer" Wi-Fi network
- **dnsmasq:** 
  - DHCP: assigns 192.168.50.10-100
  - DNS: resolves "stonetimer" → 192.168.50.1
- **chrony:** Time synchronization (critical for accurate timing)

### Time Synchronization

**Why it matters:** Sensors are on different devices. If their clocks differ by 10ms, measurements will be off by 10ms.

**Solution:** chrony NTP

```
External NTP     ┌──────────────────┐
  (internet) ───►│ Pi 4 chrony      │ stratum 10 (local reference)
                 │ 192.168.50.1     │
                 └────────┬─────────┘
                          │ NTP
         ┌────────────────┴────────────────┐
         │                                 │
    ┌────▼────┐                      ┌────▼────┐
    │Pi Zero  │                      │Pi Zero  │
    │chrony   │                      │chrony   │
    │client   │                      │client   │
    └─────────┘                      └─────────┘
```

**Expected accuracy:** < 1ms offset after sync

**Check sync:**
```bash
chronyc tracking    # View current offset
chronyc sources -v  # View time sources
```

## Protocols

### UDP Trigger Message

**Format:** JSON over UDP

**Example:**
```json
{
  "type": "trigger",
  "device_id": "tee",
  "timestamp_ns": 1703265432123456789
}
```

**Why UDP?**
- Low latency (no TCP handshake)
- Fire-and-forget (sensor doesn't wait for ACK)
- Simple (no connection management)
- Reliable enough on local Wi-Fi (<1% packet loss)

**Packet loss handling:**
- Sensors send each trigger three times, 20 ms apart (`trigger_repeats`,
  `trigger_repeat_interval_ms`), with identical payloads
- The server drops duplicates by `(device_id, timestamp_ns)`
- If all copies of a tee trigger are lost, the stone simply won't be measured

### UDP Heartbeat Message

Sensors send a heartbeat every 5 s (`heartbeat_interval_s`):
```json
{
  "type": "heartbeat",
  "device_id": "tee",
  "timestamp_ns": 1703265432123456789
}
```

Heartbeats also carry `beam_blocked` (current beam state). When the beam is restored
after a trigger the sensor sends `{"type": "beam", "device_id": "tee", "blocked": false}`.
The server shows this live on the Sensor alignment screen and warns when a beam
stays blocked for more than a few seconds.

The server uses heartbeats for two more things:
- **Liveness:** a sensor not heard from for `sensor_timeout_s` is shown as offline
- **Clock check:** receive time minus `timestamp_ns` is the clock offset plus the
  network delay. The smallest of the last six samples is used as the estimate; if it
  exceeds `clock_skew_warn_ms` (default 25 ms) the sensor's dot turns orange and a
  warning is logged. This catches a sensor that never synced or whose clock was
  stepped. It cannot see offsets smaller than the network delay, so `chronyc tracking`
  is still the tool for checking fine sync.

### WebSocket State Updates

**Format:** JSON over WebSocket

**Example:**
```json
{
  "type": "state_update",
  "data": {
    "state": "completed",
    "session": {
      "tee_time_ns": 1703265432123456789,
      "hog_close_time_ns": 1703265435223456789,
      "hog_far_time_ns": 1703265445523456789,
      "tee_to_hog_close_ms": 3100.0,
      "hog_to_hog_ms": 10300.0,
      "total_ms": 13400.0,
      "has_hog_close": true,
      "has_hog_far": true,
      "started_at": "2024-12-22T15:30:32.123456"
    }
  }
}
```

The server also pushes `history`, `sensors` and `settings` messages (same payloads
as the corresponding `GET /api/...` endpoints) on connect and whenever they change,
so clients don't need to poll. A `ping` message every 5 s lets clients tell a dead
connection from a quiet one.

`data.previous` holds the last run that produced a time, so clients can keep it on
screen after a rearm.

### Timeouts

- **Misfire** (`misfire_timeout_s`, 8 s): if no near-hog trigger follows a tee
  trigger in time it wasn't a stone, and the server goes back to ARMED.
- **Far hog** (`hog_far_timeout_s`, 25 s): if the stone doesn't reach the far hog
  line the record is marked `final_missed`. A far-hog trigger that arrives after
  a rearm, but within this time, still completes the previous run.
- **Auto-rearm** (optional setting): arms again a few seconds after the run is done,
  i.e. after the last sensor triggered or its timeout.

### Two-way play (optional, off by default)

With `two_way_enabled` on in Settings, stones thrown from the far end are timed
too. The sensors stay where they are; the direction of a run follows from which
sensor triggers first while ARMED.

| | First | Then | Last | Times |
|---|---|---|---|---|
| From the near end (`forward`) | tee | hog_close | hog_far | tee-hog, hog-hog |
| From the far end (`reverse`) | hog_far | hog_close | tee | hog-hog, hog-tee |

There is no sensor at the far tee line, so far-end stones have no tee-hog split.
For those, `hog_far_timeout_s` is how long the stone gets to reach the near hog
line, and `hog_tee_timeout_s` (12 s) how long from there to the tee line. A lone
far-hog trigger (someone crossing the line) therefore shows MEASURING until it
times out, but a tee trigger in the meantime takes over as a near-end stone, so no
delivery is lost. hog_close never starts a measurement.

A fourth sensor at the far tee line would give far-end stones a real tee-hog split;
that is not implemented.

**Client → Server commands:**
```json
{"type": "arm"}
{"type": "disarm"}
```

## File Structure

```
stonetimer/
├── server/
│   ├── main.py              # FastAPI server (Pi 4): UDP, GPIO, API, TTS, persistence
│   ├── timing.py            # Timing state machine (pure logic, no I/O)
│   └── static/
│       └── index.html       # Web UI
├── sensor/
│   └── sensor_daemon.py     # Sensor daemon (Pi Zero)
├── setup/
│   ├── setup_network.sh     # Configure Wi-Fi AP
│   ├── setup_nginx_proxy.sh # Optional: port 80 reverse proxy
│   ├── setup_splash.sh      # Boot splash screen
│   ├── chrony-server.conf   # Time sync config (Pi 4)
│   └── chrony-client.conf   # Time sync config (Pi Zero)
├── configs/
│   ├── config-pi4-hog-close.yaml
│   ├── config-zero-tee.yaml
│   └── config-zero-hog-far.yaml
├── tools/
│   ├── simulate_triggers.py # UDP trigger simulator
│   └── test_sensor.py       # GPIO sensor test
├── tests/                   # pytest suite (state machine + server)
├── StoneTimer/               # iOS + Apple Watch companion (Xcode)
├── install_server.sh        # Pi 4 installer
├── install_sensor.sh        # Pi Zero installer
├── config.yaml.example      # Configuration template
├── requirements-server.txt  # Python deps (Pi 4)
├── requirements-sensor.txt  # Python deps (Pi Zero)
├── requirements-dev.txt     # Test deps
├── README.md                # Main documentation
├── QUICKSTART.md            # Getting started guide
└── ARCHITECTURE.md          # This file
```

## Systemd Services

### Server (Pi 4)

**`/etc/systemd/system/stonetimer-server.service`**
- Runs: `/opt/stonetimer/venv/bin/python /opt/stonetimer/server/main.py`
- User: the user who ran the installer, with supplementary groups `gpio` and `audio`
  (root if `STONETIMER_RUN_AS_ROOT=1` was set or the system has no `gpio` group)
- Writes: `/opt/stonetimer/history.json`, `/opt/stonetimer/runtime_settings.json`
- Restart: always
- Logs: `journalctl -u stonetimer-server`

**`/etc/systemd/system/stonetimer-kiosk.service`**
- Runs: Chromium in kiosk mode
- User: pi (regular user, for X11 access)
- After: graphical.target, stonetimer-server.service
- Restart: always

### Sensor (Pi Zero)

**`/etc/systemd/system/stonetimer-sensor.service`**
- Runs: `/opt/stonetimer/venv/bin/python /opt/stonetimer/sensor/sensor_daemon.py`
- User: the user who ran the installer, with supplementary group `gpio`
  (root under the same conditions as the server)
- Restart: always
- Logs: `journalctl -u stonetimer-sensor`

## Configuration Files

### `/opt/stonetimer/config.yaml`

**Used by:** Both server and sensor daemons

**Key settings:**
```yaml
device_id: "tee"              # Sensor identity
gpio:
  sensor_pin: 17              # GPIO for LM393
  debounce_ms: 50             # Debounce time
server:
  host: "192.168.50.1"        # Server IP
  port: 5000                  # UDP port
  http_port: 8080             # Web UI port
  enable_speech: true         # TTS on/off
  speech:
    speak_tee_hog: true       # Announce tee-hog time
```

### `/etc/hostapd/hostapd.conf`

**Used by:** hostapd (Wi-Fi AP)

**Created by:** `setup/setup_network.sh`

### `/etc/dnsmasq.conf`

**Used by:** dnsmasq (DHCP + DNS)

**Key features:**
- DHCP range: 192.168.50.10-100
- DNS: "stonetimer" → 192.168.50.1
- Captive portal bypass (for phones)

### `/etc/chrony/chrony.conf`

**Used by:** chrony (time sync)

**Pi 4 (server):**
```
allow 192.168.50.0/24    # Allow clients
local stratum 10         # Act as local time source
makestep 1.0 3          # Step clock if offset > 1s
```

**Pi Zero (clients):**
```
server 192.168.50.1 iburst prefer
makestep 1.0 3
```

## Performance Characteristics

### Timing Accuracy

**Factors affecting accuracy:**
1. **Clock sync:** chrony keeps clocks within ~0.5ms
2. **GPIO interrupt latency:** ~50-100μs on Linux
3. **Network latency:** ~1-5ms on local Wi-Fi
4. **Sensor response time:** ~1ms (LM393 module)

**Expected total error:** ±5-10ms

**Good enough?** Yes. For curling timing:
- 10ms error at 3000ms = 0.3% error
- Stone moves ~0.5cm in 10ms (negligible)

### System Latency

**Trigger → UI update:**
1. GPIO interrupt: <0.1ms
2. Python callback: ~1ms
3. WebSocket send: ~5ms
4. Browser render: ~16ms (60fps)

**Total:** ~25ms from beam break to screen update

### Throughput

**UDP triggers:** 1000+ per second (not a bottleneck)

**WebSocket clients:** Up to 100 simultaneous (FastAPI async)

**History storage:** In-memory (limited to 100 records by default)

## Security Considerations

### Wi-Fi Network

- **Default password:** "stonetimer" (change in setup script)
- **WPA2-PSK encryption**
- **No internet gateway** (isolated network)

### Web UI

- **No authentication** (local network only)
- **No HTTPS** (not needed on isolated network)
- **No user accounts** (single-user system)

### GPIO Access

- Server and sensors run as a regular user; GPIO access comes from the `gpio` group
- Installing with `STONETIMER_RUN_AS_ROOT=1` runs them as root instead

## Extensibility

### Alternative Displays

Replace touchscreen with:
- **Phone/tablet:** Connect to stonetimer Wi-Fi, open browser
- **Apple Watch:** Use companion app (see `StoneTimer/`)

## Testing

### Unit Tests

```bash
pip install -r requirements-dev.txt
pytest
```

- `tests/test_timing.py`: state machine transitions, trigger ordering, duplicates,
  late hog_far, history
- `tests/test_server.py`: HTTP API, settings, persistence, UDP message parsing,
  clock check, WebSocket pushes, auto-rearm

### Integration Tests

**Simulate full system:**
```bash
python tools/simulate_triggers.py --simulate --loop 10
```

**Test specific scenarios:**
```bash
# Stone that doesn't reach far hog
python tools/simulate_triggers.py --simulate --skip-far

# Very fast stone
python tools/simulate_triggers.py --simulate --tee-hog 2.5 --hog-hog 8.0

# Very slow stone
python tools/simulate_triggers.py --simulate --tee-hog 3.5 --hog-hog 15.0
```

### Hardware Tests

**Sensor test (on each Pi):**
```bash
sudo python /opt/stonetimer/tools/test_sensor.py
```

**Time sync test:**
```bash
# On all Pi's, check offset
chronyc tracking | grep "System time"
# Should be < 1ms
```

## Troubleshooting Tools

### Logs

```bash
# Server
sudo journalctl -u stonetimer-server -f

# Sensor
sudo journalctl -u stonetimer-sensor -f

# Kiosk
sudo journalctl -u stonetimer-kiosk -f

# TTS
tail -f /var/log/stonetimer-tts.log
```

### Network Debugging

```bash
# Check Wi-Fi AP
systemctl status hostapd

# Check DHCP
systemctl status dnsmasq

# See connected clients
cat /var/lib/misc/dnsmasq.leases

# Test UDP send (from Pi Zero to Pi 4)
echo '{"type":"trigger","device_id":"test","timestamp_ns":1234567890}' | nc -u 192.168.50.1 5000

# Monitor UDP traffic
sudo tcpdump -i wlan0 -n port 5000
```

### GPIO Debugging

```bash
# Test GPIO (manual trigger)
sudo python /opt/stonetimer/tools/test_sensor.py

# Check GPIO state
gpio readall  # If gpio command is installed
```


---

**For questions or contributions, see the main README.md**

