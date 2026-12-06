"""R-01: game connection tracking and automatic Practice/Race classification.

The detector is a pure state machine: feed it one AcPages snapshot (or None when the game is not
available) per tick and it returns the events that happened. It never touches the game.

Events
* GAME_CONNECTED / GAME_DISCONNECTED
* SESSION_STARTED   - a Practice or Race session began (the only event that should start recording)
* SESSION_IGNORED   - a session of another type began (qualifying, hotlap, drift, ...); not recorded
* SESSION_RESTARTED - the same session restarted (lap counter dropped); in-progress lap must be dropped
* SESSION_ENDED     - the session ended (menu, different session, game gone)

A new session_id is issued when the session type, track, layout or car changes, when the game goes
back to the menu (status OFF), or when the game reconnects. A restart keeps the session_id.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Mapping, Optional

from recorder.ac_shared_memory import AcPages
from recorder.config import Config
from recorder.shm_layout import AcSessionType, AcStatus

log = logging.getLogger(__name__)

_CATEGORY = {
    int(AcSessionType.PRACTICE): "practice",
    int(AcSessionType.RACE): "race",
}


def classify_session(raw_type: int) -> Optional[str]:
    """Map AC's session-type value to 'practice' or 'race'; anything else is not recorded."""
    return _CATEGORY.get(int(raw_type))


def session_type_name(raw_type: int) -> str:
    try:
        return AcSessionType(raw_type).name
    except ValueError:
        return f"UNKNOWN({raw_type})"


class EventKind(str, Enum):
    GAME_CONNECTED = "game_connected"
    GAME_DISCONNECTED = "game_disconnected"
    SESSION_STARTED = "session_started"
    SESSION_IGNORED = "session_ignored"
    SESSION_RESTARTED = "session_restarted"
    SESSION_ENDED = "session_ended"


@dataclass(frozen=True)
class SessionInfo:
    session_id: str
    category: Optional[str]  # 'practice' | 'race' | None (not recorded)
    raw_type: int
    raw_type_name: str
    track: str
    layout: Optional[str]
    car: str
    started_at: str  # ISO-8601, UTC
    sm_version: str
    ac_version: str
    track_length_m: Optional[float]
    penalties_enabled: Optional[bool] = None  # the game's penalties setting (validity evidence)

    @property
    def recordable(self) -> bool:
        return self.category is not None


@dataclass(frozen=True)
class SessionEvent:
    kind: EventKind
    info: Optional[SessionInfo] = None
    reason: Optional[str] = None
    detail: Mapping[str, Any] = field(default_factory=dict)

    def describe(self) -> str:
        parts = [self.kind.value]
        if self.info is not None:
            layout = f"/{self.info.layout}" if self.info.layout else ""
            parts.append(
                f"type={self.info.category or 'not recorded'} "
                f"(raw {self.info.raw_type}={self.info.raw_type_name}) "
                f"track={self.info.track}{layout} car={self.info.car} id={self.info.session_id}"
            )
        if self.reason:
            parts.append(f"reason={self.reason}")
        if self.detail:
            parts.append(" ".join(f"{k}={v}" for k, v in self.detail.items()))
        return " | ".join(parts)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _default_session_id(now: datetime) -> str:
    return f"{now:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}"


class SessionDetector:
    def __init__(
        self,
        config: Config,
        *,
        wall_clock: Callable[[], datetime] = _utc_now,
        id_factory: Callable[[datetime], str] = _default_session_id,
    ) -> None:
        self._config = config
        self._wall_clock = wall_clock
        self._id_factory = id_factory
        self._connected = False
        self._status = AcStatus.OFF
        self._info: Optional[SessionInfo] = None
        self._key: Optional[tuple] = None
        self._restarts = 0
        self._last_laps: Optional[int] = None
        self._last_distance: Optional[float] = None

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def status(self) -> AcStatus:
        return self._status

    @property
    def info(self) -> Optional[SessionInfo]:
        """The active session (recordable or not), or None."""
        return self._info

    @property
    def restart_count(self) -> int:
        return self._restarts

    @property
    def recording_allowed(self) -> bool:
        """True while a Practice/Race session is live (not paused, not in replay)."""
        return self._info is not None and self._info.recordable and self._status == AcStatus.LIVE

    def update(self, pages: Optional[AcPages]) -> list[SessionEvent]:
        events: list[SessionEvent] = []

        if pages is None:
            if self._connected:
                self._end(events, "game_disconnected")
                self._connected = False
                self._status = AcStatus.OFF
                self._emit(events, SessionEvent(EventKind.GAME_DISCONNECTED))
            return events

        if not self._connected:
            self._connected = True
            self._emit(
                events,
                SessionEvent(
                    EventKind.GAME_CONNECTED,
                    detail={"sm_version": pages.sm_version, "ac_version": pages.ac_version},
                ),
            )

        status = _status_of(pages.graphics.status)
        self._status = status
        key = self._identity(pages)

        if self._info is not None:
            if status == AcStatus.OFF:
                self._end(events, "status_off")
            elif key is not None and key != self._key:
                self._end(events, "session_changed")

        if self._info is None and status in (AcStatus.LIVE, AcStatus.PAUSE) and key is not None:
            self._start(pages, key, events)

        if self._info is not None and self._info.recordable and status == AcStatus.LIVE:
            self._check_restart(pages, events)

        return events

    # -- internals ---------------------------------------------------------------------------

    @staticmethod
    def _identity(pages: AcPages) -> Optional[tuple]:
        """Identity of the running session, or None while the game has not filled it in yet."""
        raw_type = pages.graphics.session
        track, car = pages.track, pages.car
        if raw_type == AcSessionType.UNKNOWN or not track or not car:
            return None
        return (raw_type, track, pages.layout, car)

    def _start(self, pages: AcPages, key: tuple, events: list[SessionEvent]) -> None:
        now = self._wall_clock()
        raw_type = pages.graphics.session
        category = classify_session(raw_type)
        self._info = SessionInfo(
            session_id=self._id_factory(now),
            category=category,
            raw_type=raw_type,
            raw_type_name=session_type_name(raw_type),
            track=pages.track,
            layout=pages.layout,
            car=pages.car,
            started_at=now.isoformat(timespec="seconds"),
            sm_version=pages.sm_version,
            ac_version=pages.ac_version,
            track_length_m=pages.track_length_m,
            penalties_enabled=bool(pages.static.penaltiesEnabled),
        )
        self._key = key
        self._restarts = 0
        self._last_laps = None
        self._last_distance = None
        kind = EventKind.SESSION_STARTED if category else EventKind.SESSION_IGNORED
        self._emit(events, SessionEvent(kind, self._info))

    def _end(self, events: list[SessionEvent], reason: str) -> None:
        if self._info is None:
            return
        self._emit(events, SessionEvent(EventKind.SESSION_ENDED, self._info, reason=reason))
        self._info = None
        self._key = None

    def _check_restart(self, pages: AcPages, events: list[SessionEvent]) -> None:
        laps = pages.graphics.completedLaps
        distance = pages.graphics.distanceTraveled
        threshold = self._config.restart_distance_drop_m
        why = None
        if self._last_laps is not None and laps < self._last_laps:
            why = f"lap counter {self._last_laps}->{laps}"
        elif (
            threshold is not None
            and self._last_distance is not None
            and distance < self._last_distance - threshold
        ):
            why = f"session distance {self._last_distance:.0f}->{distance:.0f} m"
        self._last_laps = laps
        self._last_distance = distance
        if why:
            self._restarts += 1
            self._emit(
                events,
                SessionEvent(
                    EventKind.SESSION_RESTARTED,
                    self._info,
                    detail={"restart_count": self._restarts, "why": why},
                ),
            )

    @staticmethod
    def _emit(events: list[SessionEvent], event: SessionEvent) -> None:
        log.info("%s", event.describe())
        events.append(event)


def _status_of(value: int) -> AcStatus:
    try:
        return AcStatus(value)
    except ValueError:
        return AcStatus.OFF  # unknown status values are treated as "not in a session"
