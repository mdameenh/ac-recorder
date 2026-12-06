"""Read-only access to Assetto Corsa shared memory.

Layers
* MemoryBackend   - raw bytes of the three pages (Windows API, or a simulator/fake).
* AcPages         - one parsed snapshot of the three pages.
* AcConnection    - connection lifecycle: open, detect a dead game, reconnect.

The game and Content Manager are never modified: the pages are opened read-only
(FILE_MAP_READ) with OpenFileMappingW, which fails if the game has not created them. We
deliberately do not use mmap.mmap(tagname=...), which would *create* an empty mapping when
the game is not running and make a missing game look connected.
"""

from __future__ import annotations

import ctypes
import logging
import math
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Protocol

from recorder.shm_layout import (
    MAP_NAMES,
    PAGE_STRUCTS,
    SPageFileGraphic,
    SPageFilePhysics,
    SPageFileStatic,
    decode_wstr,
)

log = logging.getLogger(__name__)

PAGES = ("physics", "graphics", "static")


class MemoryBackend(Protocol):
    def open(self) -> bool: ...

    def close(self) -> None: ...

    def read(self, page: str) -> Optional[bytes]: ...


class LayoutError(ValueError):
    """A shared-memory page is shorter than the declared structure."""


@dataclass(frozen=True)
class AcPages:
    """One snapshot of the physics, graphics and static pages."""

    physics: SPageFilePhysics
    graphics: SPageFileGraphic
    static: SPageFileStatic

    @classmethod
    def from_bytes(cls, raw: Mapping[str, bytes]) -> "AcPages":
        parsed = {}
        for page in PAGES:
            struct = PAGE_STRUCTS[page]
            data = raw[page]
            if len(data) < ctypes.sizeof(struct):
                raise LayoutError(
                    f"{page} page has {len(data)} bytes, expected at least {ctypes.sizeof(struct)}"
                )
            parsed[page] = struct.from_buffer_copy(data[: ctypes.sizeof(struct)])
        return cls(**parsed)

    # Static strings. Player identity fields are intentionally not exposed.
    @property
    def track(self) -> str:
        return decode_wstr(self.static.track)

    @property
    def layout(self) -> Optional[str]:
        return decode_wstr(self.static.trackConfiguration) or None

    @property
    def car(self) -> str:
        return decode_wstr(self.static.carModel)

    @property
    def sm_version(self) -> str:
        return decode_wstr(self.static.smVersion)

    @property
    def ac_version(self) -> str:
        return decode_wstr(self.static.acVersion)

    @property
    def track_length_m(self) -> Optional[float]:
        value = self.static.trackSPlineLength
        return float(value) if math.isfinite(value) and value > 0 else None

    def layout_warnings(self) -> list[str]:
        """Plausibility checks that catch a mis-aligned structure layout.

        If the declared layout is wrong, fields read as garbage; these checks make that visible
        in the log instead of silently recording nonsense.
        """
        warnings: list[str] = []
        sm = self.sm_version
        if not sm or not sm.isprintable() or not sm.isascii():
            warnings.append(f"static.smVersion looks wrong: {sm!r}")
        length = self.static.trackSPlineLength
        if not (math.isfinite(length) and 50 <= length <= 200_000):
            warnings.append(f"static.trackSPlineLength implausible: {length!r}")
        if not 0 <= self.static.sectorCount <= 20:
            warnings.append(f"static.sectorCount implausible: {self.static.sectorCount}")
        if not 0 <= self.static.maxRpm <= 30_000:
            warnings.append(f"static.maxRpm implausible: {self.static.maxRpm}")
        speed = self.physics.speedKmh
        if not (math.isfinite(speed) and -100 <= speed <= 700):
            warnings.append(f"physics.speedKmh implausible: {speed!r}")
        pos = self.graphics.normalizedCarPosition
        if not (math.isfinite(pos) and -0.01 <= pos <= 1.01):
            warnings.append(f"graphics.normalizedCarPosition implausible: {pos!r}")
        return warnings


class WindowsBackend:
    """Maps the three AC pages read-only through kernel32 (Windows only)."""

    FILE_MAP_READ = 0x0004

    def __init__(self, kernel32: Any = None) -> None:
        self._k32 = kernel32 if kernel32 is not None else _load_kernel32()
        self._views: dict[str, tuple[Any, Any]] = {}  # page -> (handle, address)

    def open(self) -> bool:
        if self._views:
            return True
        opened: dict[str, tuple[Any, Any]] = {}
        for page, name in MAP_NAMES.items():
            handle = self._k32.OpenFileMappingW(self.FILE_MAP_READ, False, name)
            if not handle:
                self._release(opened)
                return False
            address = self._k32.MapViewOfFile(handle, self.FILE_MAP_READ, 0, 0, 0)
            if not address:
                self._k32.CloseHandle(handle)
                self._release(opened)
                return False
            opened[page] = (handle, address)
        self._views = opened
        return True

    def close(self) -> None:
        self._release(self._views)
        self._views = {}

    def read(self, page: str) -> Optional[bytes]:
        entry = self._views.get(page)
        if entry is None:
            return None
        return ctypes.string_at(entry[1], ctypes.sizeof(PAGE_STRUCTS[page]))

    def _release(self, views: Mapping[str, tuple[Any, Any]]) -> None:
        for handle, address in views.values():
            self._k32.UnmapViewOfFile(address)
            self._k32.CloseHandle(handle)


def _load_kernel32() -> Any:
    if sys.platform != "win32":
        raise RuntimeError(
            "Reading Assetto Corsa shared memory only works on Windows. "
            "Use --simulate for a dry run on other systems."
        )
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k32.OpenFileMappingW.restype = wintypes.HANDLE
    k32.MapViewOfFile.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_size_t,
    ]
    k32.MapViewOfFile.restype = ctypes.c_void_p
    k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
    k32.UnmapViewOfFile.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


class AcConnection:
    """Owns the backend: opens it, reads snapshots, and notices when the game is gone.

    Our own handle keeps the mapping object alive after the game exits, so a closed game does
    not make reads fail. Instead we watch the packet ids: when neither changes for
    ``stale_timeout_s`` (game paused, in a menu, or gone) we close and re-open the mapping.
    If the game is gone and nobody else holds the mapping, the re-open fails and we report a
    disconnect. (If another program keeps the mapping alive, this cannot see the game exit;
    the live test must confirm that does not happen with Content Manager.)
    """

    def __init__(
        self,
        backend: MemoryBackend,
        *,
        reconnect_interval_s: float = 1.0,
        stale_timeout_s: float = 3.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._backend = backend
        self._reconnect_interval_s = reconnect_interval_s
        self._stale_timeout_s = stale_timeout_s
        self._clock = clock
        self._open = False
        self._last_attempt = -math.inf
        self._last_ids: Optional[tuple[int, int]] = None
        self._last_change = 0.0
        self._warned_layout = False

    @property
    def is_open(self) -> bool:
        return self._open

    def poll(self) -> Optional[AcPages]:
        """Return a fresh snapshot, or None when the game is not available."""
        now = self._clock()
        if not self._open:
            if now - self._last_attempt < self._reconnect_interval_s:
                return None
            self._last_attempt = now
            if not self._backend.open():
                return None
            self._open = True
            self._last_ids = None
            self._last_change = now
            log.info("shared memory opened")

        raw = {page: self._backend.read(page) for page in PAGES}
        if any(data is None for data in raw.values()):
            log.warning("shared memory read failed; treating the game as disconnected")
            self._drop(now)
            return None
        try:
            pages = AcPages.from_bytes(raw)  # type: ignore[arg-type]
        except LayoutError as exc:
            if not self._warned_layout:
                log.error("layout mismatch, cannot parse shared memory: %s", exc)
                self._warned_layout = True
            self._drop(now)
            return None

        ids = (pages.physics.packetId, pages.graphics.packetId)
        if ids != self._last_ids:
            self._last_ids = ids
            self._last_change = now
        elif now - self._last_change >= self._stale_timeout_s:
            self._backend.close()
            if not self._backend.open():
                log.info("shared memory no longer available; game appears to have exited")
                self._open = False
                self._last_attempt = now
                self._last_ids = None
                return None
            self._last_change = now  # still there (paused or in a menu); check again later
        return pages

    def close(self) -> None:
        self._backend.close()
        self._open = False

    def _drop(self, now: float) -> None:
        self._backend.close()
        self._open = False
        self._last_attempt = now
        self._last_ids = None
