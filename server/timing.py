"""
StoneTimer timing state machine.

Pure logic, no I/O: no sockets, GPIO, speech or files. The server feeds it
triggers and arm/disarm requests and acts on the events it returns. Not
thread-safe on its own; the caller serializes access.

Sensor layout along the sheet:

    near end:  tee ──── hog_close ─────────────── hog_far  :far end

A stone delivered from the near end ("forward") passes tee, hog_close, hog_far
and gives a tee→hog and a hog→hog time. A stone delivered from the far end
("reverse") passes hog_far, hog_close, tee and gives a hog→hog and a hog→tee
time. There is no sensor at the far tee line, so there is no tee→hog split
for reverse stones.
"""

from collections import deque
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Callable, Optional

DEVICE_IDS = ('tee', 'hog_close', 'hog_far')

FORWARD = 'forward'
REVERSE = 'reverse'


class SystemState(str, Enum):
    IDLE = "idle"
    ARMED = "armed"
    MEASURING = "measuring"
    COMPLETED = "completed"


class EventKind(str, Enum):
    ARMED = "armed"
    DISARMED = "disarmed"
    MEASURING_STARTED = "measuring_started"
    # Split times (value = ms). The first one of a run creates its history
    # record, the last one (Event.final) finishes the run:
    #   forward: TEE_HOG, then HOG_HOG (final)
    #   reverse: HOG_HOG, then HOG_TEE (final)
    # A final event may belong to the previous run if it arrives after a rearm.
    TEE_HOG = "tee_hog"
    HOG_HOG = "hog_hog"
    HOG_TEE = "hog_tee"
    # MEASURING was abandoned (the stone never got to hog_close); ARMED again.
    MEASUREMENT_ABORTED = "measurement_aborted"
    # The stone never reached the last sensor; the record was marked accordingly.
    FINAL_MISSED = "final_missed"


@dataclass(frozen=True)
class Event:
    kind: EventKind
    value: Optional[float] = None
    record_id: Optional[int] = None
    direction: Optional[str] = None
    final: bool = False


@dataclass
class TimingRecord:
    id: int
    timestamp: datetime
    direction: str = FORWARD
    tee_to_hog_close_ms: Optional[float] = None  # forward only
    hog_to_hog_ms: Optional[float] = None
    hog_to_tee_ms: Optional[float] = None        # reverse only
    total_ms: Optional[float] = None
    # True once we stopped waiting for the last sensor (hog_far when forward,
    # tee when reverse): the stone did not get there.
    final_missed: bool = False
    # A sensor involved had its clock flagged as out of sync when it triggered.
    # tee_hog_suspect covers the leg that involves the tee sensor in either direction.
    tee_hog_suspect: bool = False
    hog_hog_suspect: bool = False

    @property
    def final_ms(self) -> Optional[float]:
        """The time that completes the record."""
        return self.hog_to_hog_ms if self.direction == FORWARD else self.hog_to_tee_ms

    def to_dict(self) -> dict:
        return {
            'id': self.id,
            'timestamp': self.timestamp.isoformat(),
            'direction': self.direction,
            'tee_to_hog_close_ms': self.tee_to_hog_close_ms,
            'hog_to_hog_ms': self.hog_to_hog_ms,
            'hog_to_tee_ms': self.hog_to_tee_ms,
            'total_ms': self.total_ms,
            'final_missed': self.final_missed,
            'tee_hog_suspect': self.tee_hog_suspect,
            'hog_hog_suspect': self.hog_hog_suspect,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "TimingRecord":
        def opt_float(value):
            return None if value is None else float(value)

        record = cls(
            id=int(data['id']),
            timestamp=datetime.fromisoformat(data['timestamp']),
            direction=REVERSE if data.get('direction') == REVERSE else FORWARD,
            tee_to_hog_close_ms=opt_float(data.get('tee_to_hog_close_ms')),
            hog_to_hog_ms=opt_float(data.get('hog_to_hog_ms')),
            hog_to_tee_ms=opt_float(data.get('hog_to_tee_ms')),
            total_ms=opt_float(data.get('total_ms')),
            tee_hog_suspect=bool(data.get('tee_hog_suspect', False)),
            hog_hog_suspect=bool(data.get('hog_hog_suspect', False)),
        )
        # Loaded records are never still waiting: nothing will complete them.
        record.final_missed = record.final_ms is None
        return record


class TimingSession:
    """Timestamps for one run."""

    def __init__(self, direction: str = FORWARD):
        self.direction = direction
        self.tee_time_ns: Optional[int] = None
        self.hog_close_time_ns: Optional[int] = None
        self.hog_far_time_ns: Optional[int] = None
        self.started_at: Optional[datetime] = None
        # History record created for this run (set once hog_close is seen).
        self.record_id: Optional[int] = None
        # No longer waiting for the last sensor (it triggered, or we gave up on it).
        self.final_closed: bool = False
        # The sensor's clock was flagged as out of sync when it triggered.
        self.tee_suspect: bool = False
        self.hog_far_suspect: bool = False

    @staticmethod
    def _diff_ms(start_ns: Optional[int], end_ns: Optional[int]) -> Optional[float]:
        if start_ns is None or end_ns is None:
            return None
        return (end_ns - start_ns) / 1_000_000

    @property
    def forward(self) -> bool:
        return self.direction == FORWARD

    @property
    def tee_to_hog_close_ms(self) -> Optional[float]:
        if not self.forward:
            return None
        return self._diff_ms(self.tee_time_ns, self.hog_close_time_ns)

    @property
    def hog_to_hog_ms(self) -> Optional[float]:
        if self.forward:
            return self._diff_ms(self.hog_close_time_ns, self.hog_far_time_ns)
        return self._diff_ms(self.hog_far_time_ns, self.hog_close_time_ns)

    @property
    def hog_to_tee_ms(self) -> Optional[float]:
        if self.forward:
            return None
        return self._diff_ms(self.hog_close_time_ns, self.tee_time_ns)

    @property
    def total_ms(self) -> Optional[float]:
        if self.forward:
            return self._diff_ms(self.tee_time_ns, self.hog_far_time_ns)
        return self._diff_ms(self.hog_far_time_ns, self.tee_time_ns)

    @property
    def has_record(self) -> bool:
        """True once the run produced its first split time (hog_close was reached)."""
        return self.record_id is not None

    @property
    def waiting_for_final(self) -> bool:
        return self.has_record and not self.final_closed

    def to_dict(self) -> dict:
        return {
            'direction': self.direction,
            'tee_time_ns': self.tee_time_ns,
            'hog_close_time_ns': self.hog_close_time_ns,
            'hog_far_time_ns': self.hog_far_time_ns,
            'tee_to_hog_close_ms': self.tee_to_hog_close_ms,
            'hog_to_hog_ms': self.hog_to_hog_ms,
            'hog_to_tee_ms': self.hog_to_tee_ms,
            'total_ms': self.total_ms,
            'has_hog_close': self.hog_close_time_ns is not None,
            'has_hog_far': self.hog_far_time_ns is not None,
            'started_at': self.started_at.isoformat() if self.started_at else None,
            'record_id': self.record_id,
            # Which sensor, if any, the run is still expected to reach
            'waiting_for_hog_far': self.forward and self.waiting_for_final,
            'waiting_for_tee': not self.forward and self.waiting_for_final,
            'tee_hog_suspect': self.tee_suspect,
            'hog_hog_suspect': self.hog_far_suspect,
        }


class TimingCore:
    """State machine for one sheet.

        IDLE → ARMED (arm)
        ARMED → MEASURING (tee trigger: forward run; hog_far trigger: reverse run)
        MEASURING → COMPLETED (hog_close)
        MEASURING → ARMED (abort_measurement: the stone never got to hog_close)
        MEASURING/COMPLETED → ARMED (arm)
        any → IDLE (disarm)

    A stone can't get anywhere without first passing the sensor at the end it
    was thrown from, so hog_close never starts a measurement: on its own it is
    a person or a broom. Reverse runs only start when `two_way` is set.

    The last sensor of a run (hog_far forward, tee reverse) triggers in
    COMPLETED, or after a rearm, in which case it still belongs to the previous
    run and updates that. The previous run is kept (see `previous`) so clients
    can keep showing its times until the next stone.
    """

    def __init__(
        self,
        max_history: int = 100,
        history: Optional[list[TimingRecord]] = None,
        now: Callable[[], datetime] = datetime.now,
        two_way: bool = True,
    ):
        self.state = SystemState.IDLE
        self.session = TimingSession()
        # Last run that produced a time, kept across rearm.
        self.previous: Optional[TimingSession] = None
        self.two_way = two_way
        self.max_history = max_history
        self.history: list[TimingRecord] = list(history or [])[:max_history]
        self._next_id = max((r.id for r in self.history), default=0) + 1
        self._now = now
        # Incremented each time a measurement starts; lets timers tell runs apart.
        self.measurement_token = 0
        # Sensors send each trigger several times; remember what we've seen.
        self._recent_triggers: deque = deque(maxlen=64)

    # --- commands -----------------------------------------------------

    def _new_session(self) -> None:
        if self.session.has_record:
            self.previous = self.session
        self.session = TimingSession()

    def arm(self) -> list[Event]:
        """Arm the system. Allowed from IDLE, COMPLETED or MEASURING."""
        if self.state == SystemState.ARMED:
            return []
        self._new_session()
        self.state = SystemState.ARMED
        return [Event(EventKind.ARMED)]

    def disarm(self) -> list[Event]:
        self._new_session()
        self.state = SystemState.IDLE
        return [Event(EventKind.DISARMED)]

    def abort_measurement(self, token: int) -> list[Event]:
        """Go back to ARMED if run `token` is still waiting for hog_close.

        Used when nothing follows the first trigger within the time a stone
        needs to reach the near hog line: it was a foot or a broom, or the
        stone stopped short.
        """
        if self.state != SystemState.MEASURING or token != self.measurement_token:
            return []
        direction = self.session.direction
        self.session = TimingSession()
        self.state = SystemState.ARMED
        return [Event(EventKind.MEASUREMENT_ABORTED, direction=direction)]

    def give_up_final(self, record_id: int) -> list[Event]:
        """Stop waiting for the last sensor for the run that created `record_id`."""
        session = self._session_for_record(record_id)
        if session is None or session.final_closed:
            return []
        session.final_closed = True
        record = self._record(record_id)
        if record is not None:
            record.final_missed = True
        return [Event(EventKind.FINAL_MISSED, record_id=record_id, direction=session.direction)]

    def handle_trigger(self, device_id: str, timestamp_ns: int, suspect: bool = False) -> list[Event]:
        """Process a sensor trigger. Returns the resulting events (possibly none).

        `suspect` marks a trigger from a sensor whose clock is flagged as out of sync.
        """
        if device_id not in DEVICE_IDS:
            return []

        key = (device_id, timestamp_ns)
        if key in self._recent_triggers:
            return []
        self._recent_triggers.append(key)

        if self.state == SystemState.IDLE:
            return []

        if device_id == 'hog_close':
            return self._handle_hog_close(timestamp_ns)

        # tee and hog_far are each the first sensor in one direction and the
        # last in the other. A run waiting for this sensor as its last one gets
        # it: the current run, or the previous one if someone rearmed while the
        # stone was still travelling.
        final_direction = REVERSE if device_id == 'tee' else FORWARD
        for session in (self.session, self.previous):
            if session is not None and session.direction == final_direction and session.waiting_for_final:
                return self._record_final(session, timestamp_ns, suspect)

        return self._start_measurement(device_id, timestamp_ns, suspect)

    def _start_measurement(self, device_id: str, timestamp_ns: int, suspect: bool) -> list[Event]:
        direction = FORWARD if device_id == 'tee' else REVERSE
        if direction == REVERSE and not self.two_way:
            return []

        if self.state == SystemState.MEASURING:
            # A reverse run that hasn't reached hog_close yet gives way to a tee
            # trigger: far more likely a stray far-hog trigger followed by a real
            # delivery from the near end than a stone arriving out of order.
            if not (direction == FORWARD and self.session.direction == REVERSE):
                return []
        elif self.state != SystemState.ARMED:
            return []

        session = TimingSession(direction)
        session.started_at = self._now()
        if direction == FORWARD:
            session.tee_time_ns = timestamp_ns
            session.tee_suspect = suspect
        else:
            session.hog_far_time_ns = timestamp_ns
            session.hog_far_suspect = suspect
        self.session = session
        self.state = SystemState.MEASURING
        self.measurement_token += 1
        return [Event(EventKind.MEASURING_STARTED, direction=direction)]

    def _handle_hog_close(self, timestamp_ns: int) -> list[Event]:
        """hog_close after the first sensor: the run has its first split time."""
        session = self.session
        if self.state != SystemState.MEASURING or session.hog_close_time_ns is not None:
            return []
        first_ns = session.tee_time_ns if session.forward else session.hog_far_time_ns
        if first_ns is None or timestamp_ns <= first_ns:
            return []

        session.hog_close_time_ns = timestamp_ns
        self.state = SystemState.COMPLETED

        record = TimingRecord(
            id=self._next_id,
            timestamp=session.started_at or self._now(),
            direction=session.direction,
            tee_to_hog_close_ms=session.tee_to_hog_close_ms,
            hog_to_hog_ms=session.hog_to_hog_ms,
            tee_hog_suspect=session.forward and session.tee_suspect,
            hog_hog_suspect=not session.forward and session.hog_far_suspect,
        )
        self._next_id += 1
        session.record_id = record.id
        self.history.insert(0, record)
        del self.history[self.max_history:]

        if session.forward:
            return [Event(EventKind.TEE_HOG, record.tee_to_hog_close_ms,
                          record_id=record.id, direction=FORWARD)]
        return [Event(EventKind.HOG_HOG, record.hog_to_hog_ms,
                      record_id=record.id, direction=REVERSE)]

    def _record_final(self, session: TimingSession, timestamp_ns: int, suspect: bool) -> list[Event]:
        if timestamp_ns <= session.hog_close_time_ns:
            return []

        if session.forward:
            session.hog_far_time_ns = timestamp_ns
            session.hog_far_suspect = suspect
        else:
            session.tee_time_ns = timestamp_ns
            session.tee_suspect = suspect
        session.final_closed = True

        # The record may have been deleted or the history cleared in the meantime.
        record = self._record(session.record_id)
        if record is not None:
            record.hog_to_hog_ms = session.hog_to_hog_ms
            record.hog_to_tee_ms = session.hog_to_tee_ms
            record.total_ms = session.total_ms
            if session.forward:
                record.hog_hog_suspect = suspect
            else:
                record.tee_hog_suspect = suspect

        if session.forward:
            return [Event(EventKind.HOG_HOG, session.hog_to_hog_ms,
                          record_id=session.record_id, direction=FORWARD, final=True)]
        return [Event(EventKind.HOG_TEE, session.hog_to_tee_ms,
                      record_id=session.record_id, direction=REVERSE, final=True)]

    def _session_for_record(self, record_id: Optional[int]) -> Optional[TimingSession]:
        if record_id is None:
            return None
        for session in (self.session, self.previous):
            if session is not None and session.record_id == record_id:
                return session
        return None

    def _record(self, record_id: Optional[int]) -> Optional[TimingRecord]:
        for record in self.history:
            if record.id == record_id:
                return record
        return None

    # --- history ------------------------------------------------------

    def delete_record(self, record_id: int) -> bool:
        record = self._record(record_id)
        if record is None:
            return False
        self.history.remove(record)
        # Don't keep showing a time the user just removed (typically a misfire).
        if self.previous is not None and self.previous.record_id == record_id:
            self.previous = None
        return True

    def clear_history(self) -> None:
        # Ids are not reused: timers and sessions may still refer to old records.
        self.history.clear()
        self.previous = None

    def history_dicts(self, limit: Optional[int] = None) -> list[dict]:
        records = self.history if limit is None else self.history[:max(0, limit)]
        return [r.to_dict() for r in records]

    def state_dict(self) -> dict:
        return {
            'state': self.state.value,
            'session': self.session.to_dict(),
            # Last run that produced a time; shown until the next stone does.
            'previous': self.previous.to_dict() if self.previous else None,
        }
