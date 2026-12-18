#!/usr/bin/env python3
"""
StoneTimer Central Server
Runs on the Pi 4 at the near hog line.
Collects timestamps, calculates times, and serves the web UI.
"""

import asyncio
import csv
import io
import re
import socket
import json
import time
import os
import yaml
import logging
import threading
import subprocess
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, FileResponse, Response
from pydantic import BaseModel, Field, ValidationError, field_validator
import uvicorn

from timing import DEVICE_IDS, FORWARD, Event, EventKind, SystemState, TimingCore, TimingRecord

# Try importing gpiozero
try:
    from gpiozero import Button
    from gpiozero.pins.lgpio import LGPIOFactory
    from gpiozero import Device
    Device.pin_factory = LGPIOFactory()
    GPIO_AVAILABLE = True
except ImportError:
    GPIO_AVAILABLE = False
    print("WARNING: gpiozero not available, running in simulation mode")

ROOT_DIR = Path(__file__).parent.parent
CONFIG_PATH = ROOT_DIR / "config.yaml"
STATIC_PATH = Path(__file__).parent / "static"

SPEAK_SCRIPT = '/opt/piper/speak.sh'
ESPEAK = '/usr/bin/espeak-ng'

AUTO_REARM_MAX_S = 30 * 60
# A beam blocked for longer than this is not a passing stone: misaligned or obstructed.
BEAM_STUCK_AFTER_S = 3.0
# A browser may correct our clock only if it differs by more than this (see sync_clock).
CLOCK_SYNC_MIN_DIFF_S = 120.0
PING_INTERVAL_S = 5.0

# Logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger('stonetimer-server')


class Settings(BaseModel):
    """Runtime settings, changeable via /api/settings and persisted across restarts."""
    # Speech on the Pi's own speaker. Browsers/phones keep their own local switch.
    speech_enabled: bool = False
    speak_tee_hog: bool = True
    speak_hog_hog: bool = False
    speak_ready: bool = True
    # Arm again by itself auto_rearm_after_s after a stone is done, i.e. after it
    # passed the far hog line or we stopped waiting for it (hog_far_timeout_s).
    auto_rearm_enabled: bool = False
    auto_rearm_after_s: int = 3
    # Also time stones thrown from the far end (far hog → near hog → tee). Off by
    # default: without a sensor at the far tee line those get no tee-hog split.
    two_way_enabled: bool = False
    # Speaker volume in percent, applied at startup. None = leave the mixer alone.
    speaker_volume: Optional[int] = Field(default=None, ge=0, le=100)

    @field_validator('auto_rearm_after_s', mode='before')
    @classmethod
    def _clamp_after_s(cls, value):
        # Clients send seconds as int or float; clamp to 0..30 min.
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return value
        return max(0, min(int(round(value)), AUTO_REARM_MAX_S))


class SettingsUpdate(BaseModel):
    """Partial update: fields left out keep their current value."""
    speech_enabled: Optional[bool] = None
    speak_tee_hog: Optional[bool] = None
    speak_hog_hog: Optional[bool] = None
    speak_ready: Optional[bool] = None
    auto_rearm_enabled: Optional[bool] = None
    auto_rearm_after_s: Optional[float] = None
    two_way_enabled: Optional[bool] = None


class ClockUpdate(BaseModel):
    epoch_ms: int = Field(gt=0)


class VolumeUpdate(BaseModel):
    volume: int = Field(ge=0, le=100)


def spoken_time(time_ms: float) -> str:
    """Format a time the way it is spoken, matching the two decimals in the UI.

    "3.18" -> "3 point 18", "3.06" -> "3 point oh 6", "3.00" -> "3 point 00"
    """
    whole, dec = f"{time_ms / 1000.0:.2f}".split('.')
    if dec != "00" and dec.startswith("0"):
        dec = f"oh {dec[1]}"
    return f"{whole} point {dec}"


def write_json_atomic(path: Path, payload) -> None:
    tmp = path.with_name(path.name + '.tmp')
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


class StoneTimerServer:
    """Main class for the StoneTimer server.

    Responsibilities:
    - Listen for UDP triggers and heartbeats from remote sensors (Pi Zero units)
    - Handle local GPIO sensor (hog_close timing sensor on Pi 4)
    - Drive the timing state machine (see timing.TimingCore)
    - Broadcast state, history, sensor status and settings to WebSocket clients
    - Optional: speak times via TTS
    - Persist measurement history and runtime settings

    Triggers arrive on the UDP thread and on gpiozero's callback thread, while
    arm/disarm come from the event loop. All access to the state machine goes
    through self._lock; side effects (speech, disk, broadcast) happen after it
    is released.
    """

    def __init__(self, config: Optional[dict] = None, config_path: Path = CONFIG_PATH,
                 data_dir: Optional[Path] = None):
        self.config = config if config is not None else self._load_config(config_path)
        server_cfg = self.config.get('server', {}) or {}

        data_dir = data_dir or server_cfg.get('data_dir') or ROOT_DIR
        self.data_dir = Path(data_dir)
        self.settings_path = self.data_dir / "runtime_settings.json"
        self.history_path = self.data_dir / "history.json"

        self._lock = threading.RLock()
        self._history_io_lock = threading.Lock()
        self.core = TimingCore(
            max_history=int(server_cfg.get('max_history', 100)),
            history=self._load_history(),
            now=self.now,
        )
        # The Pi has no battery-backed clock: without internet it starts at the time
        # it was last shut down. A phone that connects can supply the real time
        # (see sync_clock). Stored as (epoch, monotonic) at the moment of the sync.
        self._clock_base: Optional[tuple[float, float]] = None
        self._chrony_warned = False
        # Records with a higher id were made in this run of the server, i.e. with
        # the uncorrected clock, and are shifted when a phone corrects it.
        self._last_id_at_start = max((r.id for r in self.core.history), default=0)
        # Auto-rearm countdown shown in the UI: (monotonic deadline, record id)
        self._rearm_deadline: Optional[tuple[float, Optional[int]]] = None

        self.websocket_clients: list[WebSocket] = []
        self._loop = None  # Event loop reference, set when the server starts

        # Sensor liveness tracking (remote sensors send periodic heartbeats).
        # Map: device_id -> { last_seen_ts, ip, port, source, offsets_ms }
        self.sensor_last_seen: dict[str, dict] = {}
        self.sensor_timeout_s: float = float(server_cfg.get('sensor_timeout_s', 12.0))
        # Warn when a sensor's clock appears to be this far from ours (see _clock_offset_ms).
        self.clock_skew_warn_ms: float = float(server_cfg.get('clock_skew_warn_ms', 25.0))
        self._clock_warned: set[str] = set()
        # Beam state of the local hog_close sensor (None = unknown / no GPIO).
        self.local_beam: dict = {'blocked': None, 'since': None}

        # No hog_close this long after a tee trigger: it wasn't a stone, arm again. 0 = never.
        self.misfire_timeout_s: float = float(server_cfg.get('misfire_timeout_s', 8.0))
        # No hog_far this long after hog_close: the stone didn't get there. Also how
        # long a stone from the far end gets to travel from hog_far to hog_close.
        self.hog_far_timeout_s: float = float(server_cfg.get('hog_far_timeout_s', 25.0))
        # Stones from the far end: no tee trigger this long after hog_close means
        # the stone stopped before the tee line.
        self.hog_tee_timeout_s: float = float(server_cfg.get('hog_tee_timeout_s', 12.0))

        # Defaults come from config.yaml; the persisted runtime settings override them.
        speech_cfg = server_cfg.get('speech', {}) or {}
        auto_rearm_cfg = server_cfg.get('auto_rearm', {}) or {}
        defaults = Settings()
        self.settings = Settings(
            speech_enabled=server_cfg.get('enable_speech', defaults.speech_enabled),
            speak_tee_hog=speech_cfg.get('speak_tee_hog', defaults.speak_tee_hog),
            speak_hog_hog=speech_cfg.get('speak_hog_hog', defaults.speak_hog_hog),
            speak_ready=speech_cfg.get('speak_ready', defaults.speak_ready),
            auto_rearm_enabled=auto_rearm_cfg.get('enabled', defaults.auto_rearm_enabled),
            auto_rearm_after_s=auto_rearm_cfg.get('after_s', defaults.auto_rearm_after_s),
            two_way_enabled=server_cfg.get('two_way', defaults.two_way_enabled),
        )
        self._load_runtime_settings()
        self.core.two_way = self.settings.two_way_enabled

        # Pending named timers (concurrent.futures.Future from run_coroutine_threadsafe)
        self._timers: dict[str, object] = {}
        self._volume_control: Optional[str] = None

        self.udp_socket: Optional[socket.socket] = None
        self._udp_thread = None
        self._running = False

    @property
    def state(self) -> SystemState:
        return self.core.state

    def _load_config(self, config_path: Path) -> dict:
        if not config_path.exists():
            raise FileNotFoundError(f"Config file missing: {config_path}")
        with open(config_path, 'r') as f:
            return yaml.safe_load(f)

    # --- clock ----------------------------------------------------------

    def epoch(self) -> float:
        """Wall-clock time for display purposes (not used for timing stones)."""
        base = self._clock_base
        if base is None:
            return time.time()
        return base[0] + (time.monotonic() - base[1])

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.epoch())

    def _system_clock_trusted(self) -> bool:
        """True if chrony follows a real time source (or we can't tell).

        On its own Wi-Fi the Pi 4 serves its local clock at stratum 10
        ('local stratum 10' in chrony.conf), which is exactly the case where the
        date may be wrong.
        """
        try:
            # The systemd unit has a minimal PATH; _tts_env() adds the usual directories.
            out = subprocess.run(['chronyc', '-c', 'tracking'], capture_output=True, text=True,
                                 timeout=3, env=self._tts_env())
            stratum = int(out.stdout.strip().split(',')[2])
        except (OSError, subprocess.SubprocessError, ValueError, IndexError) as e:
            if not self._chrony_warned:
                self._chrony_warned = True
                logger.warning(f"Could not ask chrony about the clock ({e!r}); assuming it is right")
            return True
        return 1 <= stratum < 10

    def sync_clock(self, client_epoch: float) -> bool:
        """Take the time of day from a browser if our own clock can't be right.

        Only ever moves the clock forward (a Pi without a clock battery is behind,
        never ahead) and only while chrony has no real source. Affects the
        timestamps shown in the history, never the measured times.
        """
        diff = client_epoch - self.epoch()
        if diff < CLOCK_SYNC_MIN_DIFF_S or self._system_clock_trusted():
            return False
        with self._lock:
            self._clock_base = (client_epoch, time.monotonic())
            shift = timedelta(seconds=diff)
            for record in self.core.history:
                if record.id > self._last_id_at_start:
                    record.timestamp += shift
            for session in (self.core.session, self.core.previous):
                if session is not None and session.started_at is not None:
                    session.started_at += shift
        logger.info(f"Clock corrected by {diff:.0f} s from a connected browser")
        self._history_changed()
        self.broadcast_state()
        return True

    # --- GPIO -----------------------------------------------------------

    def setup_gpio(self):
        """Configure GPIO for local sensors."""
        if not GPIO_AVAILABLE:
            logger.warning("GPIO not available - running without local sensors")
            return

        try:
            # Hog close timing sensor
            sensor_pin = self.config['gpio']['sensor_pin']
            debounce_s = self.config['gpio']['debounce_ms'] / 1000.0

            self.sensor_button = Button(
                sensor_pin,
                pull_up=True,
                bounce_time=debounce_s
            )
            self.sensor_button.when_pressed = self._local_sensor_triggered
            self.sensor_button.when_released = self._local_beam_restored
            self._set_local_beam(bool(self.sensor_button.is_pressed))
            logger.info(f"Timing sensor on GPIO {sensor_pin}")

            # Arm sensor (IR) to arm the system
            arm_pin = self.config['gpio'].get('arm_pin')
            if arm_pin:
                self.arm_button = Button(
                    arm_pin,
                    pull_up=True,
                    bounce_time=0.5
                )
                self.arm_button.when_pressed = self._arm_sensor_triggered
                logger.info(f"Arm sensor (IR) on GPIO {arm_pin}")

        except Exception as e:
            logger.error(f"GPIO error: {e}")
            logger.warning("Continuing without local GPIO - using network sensors only")

    def _local_sensor_triggered(self):
        """Callback for local sensor (hog_close)."""
        trigger_time = time.time_ns()
        try:
            self.handle_trigger('hog_close', trigger_time)
            self._set_local_beam(True)
        except Exception:
            logger.exception("Error handling local trigger")

    def _local_beam_restored(self):
        try:
            self._set_local_beam(False)
        except Exception:
            logger.exception("Error handling local beam change")

    def _set_local_beam(self, blocked: bool) -> None:
        with self._lock:
            changed = self.local_beam['blocked'] != blocked
            if changed:
                self.local_beam = {'blocked': blocked, 'since': time.time()}
        if changed:
            self.push_sensors()

    def _arm_sensor_triggered(self):
        """Callback for arm sensor (IR)."""
        logger.info("Arm sensor triggered!")
        try:
            self.arm()
        except Exception:
            logger.exception("Error handling arm sensor")

    # --- UDP ------------------------------------------------------------

    def start_udp_listener(self):
        """Bind the UDP socket and start the listener thread."""
        port = self.config['server']['udp_port']
        self.udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.udp_socket.bind(('0.0.0.0', port))
        self._running = True
        self._udp_thread = threading.Thread(target=self._udp_listener_loop, daemon=True)
        self._udp_thread.start()
        logger.info(f"UDP listener started on port {self.udp_socket.getsockname()[1]}")

    def stop_udp_listener(self):
        self._running = False
        if self.udp_socket is not None:
            self.udp_socket.close()

    def _udp_listener_loop(self):
        """Receive UDP messages until the socket is closed.

        Nothing a sensor (or anything else on the network) sends may kill this
        thread: if it dies the server looks healthy but never sees a trigger.
        """
        while self._running:
            try:
                data, addr = self.udp_socket.recvfrom(1024)
            except OSError:
                if not self._running:
                    break
                logger.exception("UDP receive failed")
                time.sleep(0.1)
                continue

            received_ns = time.time_ns()
            try:
                self._handle_datagram(data, addr, received_ns)
            except Exception:
                logger.exception(f"Error handling UDP message from {addr}: {data[:200]!r}")

    def _handle_datagram(self, data: bytes, addr, received_ns: int):
        try:
            payload = json.loads(data.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            logger.warning(f"Invalid UDP message from {addr}: {e}")
            return
        if not isinstance(payload, dict):
            logger.warning(f"Invalid UDP message from {addr}: not a JSON object")
            return

        msg_type = payload.get('type')
        device_id = payload.get('device_id')
        timestamp_ns = payload.get('timestamp_ns')
        if msg_type not in ('trigger', 'heartbeat', 'beam'):
            return
        if device_id not in DEVICE_IDS:
            logger.warning(f"Ignoring {msg_type} from unknown device {device_id!r} ({addr})")
            return
        if isinstance(timestamp_ns, bool) or not isinstance(timestamp_ns, int):
            timestamp_ns = None

        # Only heartbeats feed the clock check: trigger resends are delayed on purpose.
        offset_ms = None
        if msg_type == 'heartbeat' and timestamp_ns is not None:
            offset_ms = (received_ns - timestamp_ns) / 1_000_000

        # Beam state: a trigger means the beam just broke; sensors report when it is
        # restored ('beam') and repeat the current state in every heartbeat.
        if msg_type == 'trigger':
            beam_blocked = True
        else:
            beam_blocked = payload.get('blocked' if msg_type == 'beam' else 'beam_blocked')
            if not isinstance(beam_blocked, bool):
                beam_blocked = None

        beam_changed = self._mark_sensor_seen(device_id, addr, source=msg_type,
                                              offset_ms=offset_ms, beam_blocked=beam_blocked)

        if msg_type == 'trigger' and timestamp_ns is not None:
            self.handle_trigger(device_id, timestamp_ns)
        if beam_changed:
            self.push_sensors()

    # --- sensor status --------------------------------------------------

    def _mark_sensor_seen(self, device_id: str, addr, source: str, offset_ms: Optional[float] = None,
                          beam_blocked: Optional[bool] = None) -> bool:
        """Record that a sensor was seen recently. Returns True if its beam state changed."""
        try:
            ip, port = addr
        except Exception:
            ip, port = None, None
        now = time.time()
        with self._lock:
            meta = self.sensor_last_seen.setdefault(device_id, {
                'offsets_ms': deque(maxlen=6), 'beam_blocked': None, 'beam_since': None,
                'reports_beam': False, 'heartbeat': False,
            })
            if source == 'heartbeat':
                meta['heartbeat'] = True
            # A trigger only tells us the beam broke. Unless the sensor also reports
            # when it is restored (older sensor software and the simulator don't),
            # we'd show it as blocked forever.
            if source == 'trigger':
                if not meta['reports_beam']:
                    beam_blocked = None
            elif beam_blocked is not None:
                meta['reports_beam'] = True
            meta.update({
                'last_seen_ts': now,
                'ip': ip,
                'port': port,
                'source': source,
            })
            if offset_ms is not None:
                meta['offsets_ms'].append(offset_ms)
            if beam_blocked is not None and beam_blocked != meta['beam_blocked']:
                meta['beam_blocked'] = beam_blocked
                meta['beam_since'] = now
                return True
        return False

    def _clock_ok(self, device_id: str) -> Optional[bool]:
        """False if the sensor is online with a flagged clock, None if unknown."""
        with self._lock:
            meta = self.sensor_last_seen.get(device_id)
            if meta is None or time.time() - meta['last_seen_ts'] > self.sensor_timeout_s:
                return None
            offset_ms = self._clock_offset_ms(meta)
        return None if offset_ms is None else abs(offset_ms) <= self.clock_skew_warn_ms

    @staticmethod
    def _clock_offset_ms(meta: dict) -> Optional[float]:
        """Estimate (server clock - sensor clock) from recent heartbeats.

        Each sample is receive time minus the sensor's send timestamp, i.e. clock
        offset plus network delay. The delay is never negative, so the smallest
        recent sample is the best estimate. It can't see offsets smaller than
        the network delay, but it catches a sensor whose clock never synced or
        was stepped, which is what silently produces wrong times.
        """
        offsets = meta.get('offsets_ms')
        if not offsets:
            return None
        return min(offsets)

    def get_sensors_status(self) -> dict:
        """Return sensor liveness and clock status for the UI."""
        now = time.time()
        # Always show these three sensors in the UI; hog_close is local on the Pi 4.
        sensors = [
            {'device_id': 'tee', 'label': 'Back'},
            {'device_id': 'hog_close', 'label': 'Hog near'},
            {'device_id': 'hog_far', 'label': 'Hog far'},
        ]

        out = []
        with self._lock:
            for s in sensors:
                device_id = s['device_id']
                meta = self.sensor_last_seen.get(device_id)

                # hog_close is wired to this machine and sends no heartbeats; show it
                # as "local" (neutral). A stray or simulated UDP trigger in its name
                # must not make it look like a remote sensor that went offline.
                is_local = device_id == 'hog_close' and (
                    getattr(self, 'sensor_button', None) is not None
                    or meta is None or not meta.get('heartbeat'))
                if meta is None or is_local:
                    local = device_id == 'hog_close'
                    blocked = self.local_beam['blocked'] if local else None
                    since = self.local_beam['since'] if local else None
                    out.append({
                        **s,
                        'status': 'local' if local else 'offline',
                        'last_seen_s_ago': None,
                        'ip': None,
                        'source': None,
                        'clock_offset_ms': None,
                        'clock_ok': None,
                        'beam_blocked': blocked,
                        'beam_stuck': bool(blocked) and now - since > BEAM_STUCK_AFTER_S,
                    })
                    continue

                age = now - meta['last_seen_ts']
                online = age <= self.sensor_timeout_s
                offset_ms = self._clock_offset_ms(meta) if online else None
                out.append({
                    **s,
                    'status': 'online' if online else 'offline',
                    'last_seen_s_ago': round(age, 1),
                    'ip': meta.get('ip'),
                    'source': meta.get('source'),
                    'clock_offset_ms': None if offset_ms is None else round(offset_ms, 1),
                    'clock_ok': None if offset_ms is None else abs(offset_ms) <= self.clock_skew_warn_ms,
                    # None: offline, or a sensor running software that doesn't report it
                    'beam_blocked': meta['beam_blocked'] if online else None,
                    'beam_stuck': (online and bool(meta['beam_blocked'])
                                   and now - meta['beam_since'] > BEAM_STUCK_AFTER_S),
                })

        return {
            'timeout_s': self.sensor_timeout_s,
            'clock_skew_warn_ms': self.clock_skew_warn_ms,
            'sensors': out,
        }

    def _log_clock_warnings(self, status: dict) -> None:
        for s in status['sensors']:
            device_id = s['device_id']
            if s['clock_ok'] is False and device_id not in self._clock_warned:
                self._clock_warned.add(device_id)
                logger.warning(
                    f"Clock offset for {device_id} is {s['clock_offset_ms']} ms "
                    f"(limit {self.clock_skew_warn_ms} ms) - times involving it are unreliable. "
                    f"Check chrony on the sensor."
                )
            elif s['clock_ok'] and device_id in self._clock_warned:
                self._clock_warned.discard(device_id)
                logger.info(f"Clock offset for {device_id} is back within limits")

    # --- state machine --------------------------------------------------

    def handle_trigger(self, device_id: str, timestamp_ns: int):
        """Handle a trigger from a sensor (any thread)."""
        # hog_close is our own clock; remote sensors may have theirs flagged.
        suspect = device_id != 'hog_close' and self._clock_ok(device_id) is False
        with self._lock:
            events = self.core.handle_trigger(device_id, timestamp_ns, suspect=suspect)
            token = self.core.measurement_token
        if events:
            logger.info(f"Trigger: {device_id}")
        else:
            # Resent duplicates, triggers while not armed, out-of-order sensors
            logger.debug(f"Trigger ignored: {device_id}")
        self._process_events(events, token)

    def arm(self) -> bool:
        """Arm the system. Returns False if it was already armed."""
        with self._lock:
            events = self.core.arm()
            token = self.core.measurement_token
        self._process_events(events, token)
        return bool(events)

    def disarm(self) -> bool:
        with self._lock:
            events = self.core.disarm()
            token = self.core.measurement_token
        self._process_events(events, token)
        return True

    def _process_events(self, events: list[Event], token: int) -> None:
        """Perform the side effects of state machine events (outside the lock)."""
        if not events:
            return

        # Broadcast first so the UI updates instantly; speech is non-blocking anyway.
        self.broadcast_state()

        for event in events:
            if event.kind == EventKind.ARMED:
                logger.info("ARMED")
                self._cancel_timer('misfire')
                self._cancel_timer('auto_rearm')
                if self.settings.speak_ready:
                    self._speak("ready to go")
            elif event.kind == EventKind.DISARMED:
                logger.info("DISARMED")
                self._cancel_timer('misfire')
                self._cancel_timer('auto_rearm')
            elif event.kind == EventKind.MEASURING_STARTED:
                # How long the stone gets to reach the near hog line: from the tee
                # it is a few seconds, from the far hog line most of the sheet.
                timeout_s = self.misfire_timeout_s if event.direction == FORWARD else self.hog_far_timeout_s
                if timeout_s > 0:
                    self._start_timer('misfire', timeout_s, self._misfire_timeout, token)
                else:
                    self._cancel_timer('misfire')
            elif event.kind == EventKind.MEASUREMENT_ABORTED:
                logger.info("Stone did not reach the near hog line - back to ARMED")
            elif event.kind in (EventKind.TEE_HOG, EventKind.HOG_HOG, EventKind.HOG_TEE):
                logger.info(f"{event.kind.value} ({event.direction}): {event.value:.1f}ms")
                self._history_changed()
                if self._should_speak(event):
                    self._speak_time(event.value)
                if event.final:
                    self._run_finished(event.record_id)
                else:
                    # First split of the run: now wait for the last sensor. Not
                    # cancelled by a rearm, since the stone is still on its way.
                    self._cancel_timer('misfire')
                    timeout_s = self.hog_far_timeout_s if event.direction == FORWARD else self.hog_tee_timeout_s
                    self._start_timer(None, timeout_s, self._final_timeout, event.record_id)
            elif event.kind == EventKind.FINAL_MISSED:
                logger.info(f"Stone ({event.direction}) did not reach the last sensor")
                self._history_changed()
                self._run_finished(event.record_id)

    def _should_speak(self, event: Event) -> bool:
        settings = self.settings
        if event.kind == EventKind.TEE_HOG:
            return settings.speak_tee_hog
        if event.kind == EventKind.HOG_HOG:
            # From the far end hog-hog is the first (and main) time of the run.
            return settings.speak_hog_hog or (not event.final and settings.speak_tee_hog)
        return False  # hog-tee is shown, not spoken

    def get_state(self) -> dict:
        with self._lock:
            state = self.core.state_dict()
            remaining = None
            deadline = self._rearm_deadline
            if (deadline is not None and self.core.state == SystemState.COMPLETED
                    and self.core.session.record_id == deadline[1]):
                remaining = round(max(0.0, deadline[0] - time.monotonic()), 1)
            # Seconds until the automatic rearm, None if none is pending.
            state['auto_rearm_in_s'] = remaining
            return state

    def get_session(self) -> dict:
        with self._lock:
            return self.core.session.to_dict()

    # --- timers ---------------------------------------------------------

    def _start_timer(self, name: Optional[str], delay_s: float, callback, *args) -> None:
        """Call callback(*args) on the event loop after delay_s.

        A named timer replaces any pending timer of the same name and can be
        cancelled; unnamed ones always fire. Callbacks re-check the state they
        care about, since anything may have happened in the meantime.
        """
        if name is not None:
            self._cancel_timer(name)
        if not (self._loop and self._loop.is_running()):
            return

        async def run():
            await asyncio.sleep(delay_s)
            try:
                callback(*args)
            except Exception:
                logger.exception(f"Timer {name or callback.__name__} failed")

        future = asyncio.run_coroutine_threadsafe(run(), self._loop)
        if name is not None:
            self._timers[name] = future

    def _cancel_timer(self, name: str) -> None:
        if name == 'auto_rearm':
            self._rearm_deadline = None
        future = self._timers.pop(name, None)
        if future is not None and not future.done():
            future.cancel()

    def _misfire_timeout(self, token: int) -> None:
        with self._lock:
            events = self.core.abort_measurement(token)
        self._process_events(events, token)

    def _final_timeout(self, record_id: int) -> None:
        with self._lock:
            events = self.core.give_up_final(record_id)
            token = self.core.measurement_token
        self._process_events(events, token)

    def _run_finished(self, record_id: Optional[int]) -> None:
        """The stone passed the last sensor, or isn't going to."""
        settings = self.settings
        if settings.auto_rearm_enabled:
            delay_s = float(settings.auto_rearm_after_s)
            self._start_timer('auto_rearm', delay_s, self._auto_rearm, record_id)
            self._rearm_deadline = (time.monotonic() + delay_s, record_id)
            self.broadcast_state()  # with the countdown

    def _auto_rearm(self, record_id: Optional[int]) -> None:
        # Only if that run is still the one on screen and nobody rearmed meanwhile.
        with self._lock:
            if self.core.state != SystemState.COMPLETED or self.core.session.record_id != record_id:
                return
        logger.info("Auto-rearm")
        self.arm()

    # --- speech ---------------------------------------------------------

    def _tts_env(self) -> dict:
        """Environment variables for TTS subprocesses.

        If you use the Pi 4 analog jack (bcm2835 Headphones), you typically want:
        ALSA_DEVICE=hw:0,0
        """
        env = dict(os.environ)
        env.setdefault('HOME', os.path.expanduser('~'))
        # systemd units often set a very minimal PATH; make sure common tools exist for speak.sh
        path = env.get('PATH', '')
        for directory in ('/usr/bin', '/bin'):
            if directory not in path.split(':'):
                path = f"{directory}:{path}" if path else directory
        env['PATH'] = path
        server_cfg = self.config.get('server', {}) or {}
        alsa_device = server_cfg.get('alsa_device')
        if alsa_device:
            env['ALSA_DEVICE'] = str(alsa_device)
        # Optional: only set ALSA_CARD if explicitly configured.
        alsa_card = server_cfg.get('alsa_card')
        if alsa_card is not None:
            env['ALSA_CARD'] = str(alsa_card)
        return env

    def _tts_debug_log_path(self) -> str:
        return (self.config.get('server', {}) or {}).get('tts_debug_log', '/var/log/stonetimer-tts-spawn.log')

    def _spawn_piper(self, text: str, env: dict) -> None:
        """Spawn the Piper helper script, sending its output to the TTS debug log."""
        debug_log = self._tts_debug_log_path()
        try:
            log_file = open(debug_log, 'a')
        except OSError as e:
            # Not being able to write the debug log must not silence speech.
            logger.warning(f"Cannot open TTS debug log {debug_log}: {e}")
            subprocess.Popen([SPEAK_SCRIPT, text], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, env=env, start_new_session=True)
            return

        with log_file as f:
            f.write(f"{datetime.now().isoformat()} spawn speak.sh text={text!r} "
                    f"ALSA_DEVICE={env.get('ALSA_DEVICE')!r} ALSA_CARD={env.get('ALSA_CARD')!r}\n")
            f.flush()
            # speak.sh stdout/stderr go to the same file to catch ALSA/aplay errors.
            subprocess.Popen([SPEAK_SCRIPT, text], stdout=f, stderr=f, env=env,
                             start_new_session=True)

    def _speak(self, text: str, force: bool = False) -> None:
        """Speak a phrase on the Pi's speaker via Piper, falling back to espeak-ng.

        Non-blocking, so UI updates aren't delayed while TTS plays.
        `force` speaks even when speech is disabled (used by the test button).
        """
        if not text or not (force or self.settings.speech_enabled):
            return

        logger.info(f"Speaking: '{text}'")
        try:
            env = self._tts_env()
            if os.path.exists(SPEAK_SCRIPT):
                self._spawn_piper(text, env)
            else:
                subprocess.Popen(
                    [ESPEAK, '-v', 'en', '-s', '150', text],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env
                )
        except FileNotFoundError:
            logger.warning("TTS not installed")
        except Exception:
            logger.exception("TTS error")

    def _speak_time(self, time_ms: Optional[float]) -> None:
        if time_ms is None or time_ms <= 0:
            return
        self._speak(spoken_time(time_ms))

    def test_speech(self) -> None:
        self._speak("testing. 3 point 18", force=True)

    # --- speaker volume -------------------------------------------------

    def _amixer(self, *args: str) -> Optional[str]:
        """Run amixer against the configured sound card. None if it fails."""
        server_cfg = self.config.get('server', {}) or {}
        card = server_cfg.get('alsa_card')
        if card is None:
            # e.g. alsa_device: "default:CARD=Headphones"
            match = re.search(r'CARD=([^,\s]+)', str(server_cfg.get('alsa_device') or ''))
            card = match.group(1) if match else None
        cmd = ['amixer', '-M']
        if card is not None:
            cmd += ['-c', str(card)]
        try:
            result = subprocess.run(cmd + list(args), capture_output=True, text=True,
                                    timeout=3, env=self._tts_env())
        except (OSError, subprocess.SubprocessError):
            return None
        return result.stdout if result.returncode == 0 else None

    def _find_volume_control(self) -> Optional[str]:
        """Name of the mixer control to use: server.volume_control, or the first common one."""
        if self._volume_control is None:
            configured = (self.config.get('server', {}) or {}).get('volume_control')
            if configured:
                self._volume_control = str(configured)
            else:
                controls = re.findall(r"Simple mixer control '([^']+)'", self._amixer('scontrols') or '')
                for name in ('PCM', 'Master', 'Headphone', 'Speaker', 'Digital'):
                    if name in controls:
                        self._volume_control = name
                        break
        return self._volume_control

    def get_speaker_volume(self) -> Optional[int]:
        """Current speaker volume in percent, or None if there's no usable mixer."""
        control = self._find_volume_control()
        if control is None:
            return None
        match = re.search(r'\[(\d+)%\]', self._amixer('sget', control) or '')
        return int(match.group(1)) if match else None

    def set_speaker_volume(self, volume: int, persist: bool = True) -> Optional[int]:
        """Set the speaker volume. Returns the resulting volume, None if it failed."""
        control = self._find_volume_control()
        if control is None or self._amixer('sset', control, f'{volume}%') is None:
            return None
        if persist:
            with self._lock:
                self.settings = self.settings.model_copy(update={'speaker_volume': volume})
            self._save_settings()
        return self.get_speaker_volume()

    def apply_saved_volume(self) -> None:
        """Mixer levels can be lost when power is cut; restore the saved one at start."""
        volume = self.settings.speaker_volume
        if volume is not None and self.set_speaker_volume(volume, persist=False) is None:
            logger.warning("Could not restore speaker volume (no usable mixer control)")

    # --- settings -------------------------------------------------------

    def _load_runtime_settings(self) -> None:
        """Load persisted settings overrides (best-effort)."""
        try:
            if not self.settings_path.exists():
                return
            data = json.loads(self.settings_path.read_text(encoding='utf-8') or '{}')
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
            known = {k: v for k, v in data.items() if k in Settings.model_fields}
            self.settings = Settings(**{**self.settings.model_dump(), **known})
            logger.info(f"Loaded runtime settings from {self.settings_path}: {known}")
        except (OSError, ValueError, ValidationError) as e:
            logger.warning(f"Failed to load runtime settings: {e}")

    def get_settings(self) -> dict:
        return self.settings.model_dump()

    def update_settings(self, update: SettingsUpdate) -> dict:
        """Apply a partial settings update, persist it and tell the clients."""
        changes = update.model_dump(exclude_none=True)
        with self._lock:
            self.settings = Settings(**{**self.settings.model_dump(), **changes})
            self.core.two_way = self.settings.two_way_enabled
        payload = self._save_settings()
        logger.info(f"Settings updated: {payload}")
        # A countdown that is already running follows the new delay (or stops).
        pending = self._rearm_deadline
        if pending is not None and ('auto_rearm_enabled' in changes or 'auto_rearm_after_s' in changes):
            self._cancel_timer('auto_rearm')
            self._run_finished(pending[1])
            self.broadcast_state()
        return payload

    def _save_settings(self) -> dict:
        payload = self.settings.model_dump()
        try:
            write_json_atomic(self.settings_path, payload)
        except OSError as e:
            logger.warning(f"Failed to save runtime settings: {e}")
        self._broadcast('settings', payload)
        return payload

    # --- history --------------------------------------------------------

    def _load_history(self) -> list[TimingRecord]:
        """Load persisted history (best-effort; a corrupt file must not stop the server)."""
        try:
            if not self.history_path.exists():
                return []
            data = json.loads(self.history_path.read_text(encoding='utf-8') or '[]')
            records = [TimingRecord.from_dict(item) for item in data]
            logger.info(f"Loaded {len(records)} measurements from {self.history_path}")
            return records
        except (OSError, ValueError, KeyError, TypeError) as e:
            logger.warning(f"Failed to load history from {self.history_path}: {e}")
            return []

    def _history_changed(self) -> None:
        """Persist the history and push it to the clients."""
        # Snapshot inside the I/O lock so the last writer always has the newest data.
        with self._history_io_lock:
            with self._lock:
                snapshot = self.core.history_dicts()
            try:
                write_json_atomic(self.history_path, snapshot)
            except OSError as e:
                logger.warning(f"Failed to save history: {e}")
        self._broadcast('history', snapshot)

    def get_history(self, limit: Optional[int] = 50) -> list[dict]:
        with self._lock:
            return self.core.history_dicts(limit)

    def delete_record(self, record_id: int) -> bool:
        with self._lock:
            deleted = self.core.delete_record(record_id)
        if deleted:
            self._history_changed()
            self.broadcast_state()  # the deleted run may have been the one on screen
        return deleted

    def clear_history(self):
        with self._lock:
            self.core.clear_history()
        self._history_changed()
        self.broadcast_state()

    def history_csv(self) -> str:
        """The whole history as CSV, oldest first, times in seconds."""
        def seconds(ms):
            return '' if ms is None else f"{ms / 1000:.3f}"

        out = io.StringIO()
        writer = csv.writer(out)
        # direction: forward = thrown from the near (tee sensor) end, reverse = from the far end.
        # reached_last_sensor: far hog line (forward) / tee line (reverse); empty while travelling.
        writer.writerow(['id', 'timestamp', 'direction', 'tee_hog_s', 'hog_hog_s', 'hog_tee_s', 'total_s',
                         'reached_last_sensor', 'tee_suspect', 'hog_hog_suspect'])
        for r in reversed(self.get_history(None)):
            final_ms = r['hog_to_hog_ms'] if r['direction'] == FORWARD else r['hog_to_tee_ms']
            writer.writerow([
                r['id'], r['timestamp'], r['direction'],
                seconds(r['tee_to_hog_close_ms']), seconds(r['hog_to_hog_ms']),
                seconds(r['hog_to_tee_ms']), seconds(r['total_ms']),
                '' if final_ms is None and not r['final_missed'] else int(final_ms is not None),
                int(r['tee_hog_suspect']), int(r['hog_hog_suspect']),
            ])
        return out.getvalue()

    # --- WebSocket broadcast ---------------------------------------------

    def snapshot_messages(self) -> list[str]:
        """Everything a newly connected client needs."""
        return [
            json.dumps({'type': 'state_update', 'data': self.get_state()}),
            json.dumps({'type': 'history', 'data': self.get_history(None)}),
            json.dumps({'type': 'sensors', 'data': self.get_sensors_status()}),
            json.dumps({'type': 'settings', 'data': self.get_settings()}),
        ]

    def broadcast_state(self):
        self._broadcast('state_update', self.get_state())

    def push_sensors(self):
        """Push sensor status right away (beam changes shouldn't wait for the next tick)."""
        self._broadcast('sensors', self.get_sensors_status())

    def _broadcast(self, msg_type: str, data) -> None:
        """Send a message to all WebSocket clients (thread-safe)."""
        if self._loop and self._loop.is_running():
            message = json.dumps({'type': msg_type, 'data': data})
            asyncio.run_coroutine_threadsafe(self._send_to_all(message), self._loop)

    async def _send_to_all(self, message: str):
        # Iterate over a snapshot so connect/disconnect can't break iteration.
        dead: list[WebSocket] = []
        for ws in list(self.websocket_clients):
            try:
                await ws.send_text(message)
            except Exception:
                dead.append(ws)

        # Drop dead sockets so the list does not grow forever.
        for ws in dead:
            try:
                self.websocket_clients.remove(ws)
            except ValueError:
                pass

    async def watch_sensors(self, interval_s: float = 1.0):
        """Push sensor status to the clients whenever it changes.

        Sensors go offline by timing out, so this has to be checked periodically.
        Also sends a ping every few seconds so clients can tell a dead connection
        from a quiet one.
        """
        last = None
        last_ping = 0.0
        while True:
            try:
                status = self.get_sensors_status()
                summary = [(s['device_id'], s['status'], s['clock_ok'], s['beam_blocked'], s['beam_stuck'])
                           for s in status['sensors']]
                if summary != last:
                    last = summary
                    self._log_clock_warnings(status)
                    await self._send_to_all(json.dumps({'type': 'sensors', 'data': status}))
                if time.monotonic() - last_ping >= PING_INTERVAL_S:
                    last_ping = time.monotonic()
                    await self._send_to_all(json.dumps({'type': 'ping', 'time': self.epoch()}))
            except Exception:
                logger.exception("Sensor watch failed")
            await asyncio.sleep(interval_s)


def create_app(server: StoneTimerServer) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        server._loop = asyncio.get_running_loop()
        server.setup_gpio()
        server.start_udp_listener()
        server.apply_saved_volume()
        sensor_task = asyncio.create_task(server.watch_sensors())
        # Optional: arm immediately on boot so you don't need to press Rearm the first time.
        if (server.config.get('server', {}) or {}).get('auto_arm_on_start', False):
            server.arm()
        yield
        sensor_task.cancel()
        server.stop_udp_listener()
        # gpiozero cleans up after itself

    app = FastAPI(title="StoneTimer", version="1.0.0", lifespan=lifespan)
    app.state.server = server

    @app.post("/api/arm")
    async def arm_system():
        success = server.arm()
        return {"success": success, "state": server.state.value}

    @app.post("/api/disarm")
    async def disarm_system():
        success = server.disarm()
        return {"success": success, "state": server.state.value}

    @app.get("/api/status")
    async def get_status():
        return server.get_state()

    @app.get("/api/sensors")
    async def get_sensors():
        return server.get_sensors_status()

    @app.get("/api/current")
    async def get_current():
        return server.get_session()

    @app.get("/api/times")
    async def get_times(limit: int = 50):
        return server.get_history(limit)

    @app.get("/api/times.csv")
    async def get_times_csv():
        filename = f"stonetimer-{server.now():%Y%m%d-%H%M}.csv"
        return Response(
            content=server.history_csv(),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.delete("/api/times/{record_id}")
    async def delete_time(record_id: int):
        return {"success": server.delete_record(record_id)}

    @app.delete("/api/times")
    async def clear_times():
        server.clear_history()
        return {"success": True}

    @app.post("/api/clear")
    async def clear_times_legacy():
        server.clear_history()
        return {"success": True}

    @app.get("/api/settings")
    async def get_settings():
        return server.get_settings()

    @app.post("/api/settings")
    async def update_settings(update: SettingsUpdate):
        return {"success": True, "settings": server.update_settings(update)}

    # Sync handlers: amixer is a blocking subprocess, so run these in the threadpool.
    @app.post("/api/clock")
    async def sync_clock(update: ClockUpdate):
        accepted = await asyncio.to_thread(server.sync_clock, update.epoch_ms / 1000)
        return {"accepted": accepted, "time": server.epoch()}

    @app.get("/api/speaker")
    def get_speaker():
        volume = server.get_speaker_volume()
        return {"available": volume is not None, "volume": volume}

    @app.post("/api/speaker")
    def set_speaker(update: VolumeUpdate):
        volume = server.set_speaker_volume(update.volume)
        return {"success": volume is not None, "available": volume is not None, "volume": volume}

    @app.post("/api/speaker/test")
    def test_speaker():
        server.test_speech()
        return {"success": True}

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        await websocket.accept()
        server.websocket_clients.append(websocket)

        try:
            for message in server.snapshot_messages():
                await websocket.send_text(message)

            while True:
                data = await websocket.receive_text()
                try:
                    message = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if not isinstance(message, dict):
                    continue

                if message.get('type') == 'arm':
                    server.arm()
                elif message.get('type') == 'disarm':
                    server.disarm()

        except WebSocketDisconnect:
            pass
        except Exception:
            logger.exception("WebSocket error")
        finally:
            try:
                server.websocket_clients.remove(websocket)
            except ValueError:
                pass

    if STATIC_PATH.exists():
        app.mount("/static", StaticFiles(directory=STATIC_PATH), name="static")

    @app.get("/favicon.ico")
    async def favicon():
        # Serve a tiny SVG favicon (text-based) so kiosk loading probes can reliably detect "server up".
        svg = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <rect width="64" height="64" rx="12" fill="#000"/>
  <circle cx="32" cy="32" r="18" fill="#fff"/>
  <circle cx="32" cy="32" r="10" fill="#111"/>
</svg>"""
        return Response(content=svg, media_type="image/svg+xml")

    @app.get("/", response_class=HTMLResponse)
    async def root():
        index_path = STATIC_PATH / "index.html"
        if index_path.exists():
            return FileResponse(index_path)
        return HTMLResponse("<h1>StoneTimer</h1>")

    return app


def main():
    server = StoneTimerServer()
    uvicorn.run(
        create_app(server),
        host=server.config['server']['host'],
        port=server.config['server']['http_port'],
        log_level="info"
    )


if __name__ == '__main__':
    main()
