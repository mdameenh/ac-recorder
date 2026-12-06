"""ctypes mirrors of Assetto Corsa's shared-memory pages (physics, graphics, static).

STATUS: transcribed from AC's published shared-memory reference. NOT yet checked against a
running game (that is the live verification step). Only fields up to the last one the recorder
needs are declared; later fields are omitted on purpose, because every field declared must be
correct for the ones after it to line up.

Notes
* AC compiles these structs with 4-byte packing and a 2-byte wchar_t, so wide strings are
  declared as uint16 arrays (ctypes.c_wchar is 4 bytes on Linux/macOS) and decoded as UTF-16-LE.
* The player-identity fields in the static page are declared only to keep offsets correct.
  The recorder never reads them and they must not be logged or exported.
"""

from __future__ import annotations

import ctypes
import sys
from enum import IntEnum

_I32 = ctypes.c_int32
_F32 = ctypes.c_float
_W = ctypes.c_uint16  # one UTF-16 code unit (AC's wchar_t)

MAP_NAMES = {
    "physics": "Local\\acpmf_physics",
    "graphics": "Local\\acpmf_graphics",
    "static": "Local\\acpmf_static",
}


class AcStatus(IntEnum):
    OFF = 0
    REPLAY = 1
    LIVE = 2
    PAUSE = 3


class AcSessionType(IntEnum):
    UNKNOWN = -1
    PRACTICE = 0
    QUALIFY = 1
    RACE = 2
    HOTLAP = 3
    TIME_ATTACK = 4
    DRIFT = 5
    DRAG = 6


class SPageFilePhysics(ctypes.Structure):
    _pack_ = 4
    if sys.version_info >= (3, 14):
        _layout_ = "ms"
    _fields_ = [
        ("packetId", _I32),
        ("gas", _F32),
        ("brake", _F32),
        ("fuel", _F32),
        ("gear", _I32),  # 0 = reverse, 1 = neutral, 2 = first, ...
        ("rpms", _I32),
        ("steerAngle", _F32),
        ("speedKmh", _F32),
        ("velocity", _F32 * 3),
        ("accG", _F32 * 3),
        ("wheelSlip", _F32 * 4),  # wheel order: FL, FR, RL, RR
        ("wheelLoad", _F32 * 4),
        ("wheelsPressure", _F32 * 4),
        ("wheelAngularSpeed", _F32 * 4),
        ("tyreWear", _F32 * 4),
        ("tyreDirtyLevel", _F32 * 4),
        ("tyreCoreTemperature", _F32 * 4),
        ("camberRAD", _F32 * 4),
        ("suspensionTravel", _F32 * 4),
        ("drs", _F32),
        ("tc", _F32),
        ("heading", _F32),
        ("pitch", _F32),
        ("roll", _F32),
        ("cgHeight", _F32),
        ("carDamage", _F32 * 5),  # front, rear, left, right, centre
        ("numberOfTyresOut", _I32),
    ]


class SPageFileGraphic(ctypes.Structure):
    _pack_ = 4
    if sys.version_info >= (3, 14):
        _layout_ = "ms"
    _fields_ = [
        ("packetId", _I32),
        ("status", _I32),
        ("session", _I32),
        ("currentTime", _W * 15),
        ("lastTime", _W * 15),
        ("bestTime", _W * 15),
        ("split", _W * 15),
        ("completedLaps", _I32),
        ("position", _I32),
        ("iCurrentTime", _I32),
        ("iLastTime", _I32),
        ("iBestTime", _I32),
        ("sessionTimeLeft", _F32),
        ("distanceTraveled", _F32),
        ("isInPit", _I32),
        ("currentSectorIndex", _I32),
        ("lastSectorTime", _I32),
        ("numberOfLaps", _I32),
        ("tyreCompound", _W * 33),
        ("replayTimeMultiplier", _F32),
        ("normalizedCarPosition", _F32),
        ("carCoordinates", _F32 * 3),
        ("penaltyTime", _F32),
        ("flag", _I32),
        ("idealLineOn", _I32),
        ("isInPitLane", _I32),
    ]


class SPageFileStatic(ctypes.Structure):
    _pack_ = 4
    if sys.version_info >= (3, 14):
        _layout_ = "ms"
    _fields_ = [
        ("smVersion", _W * 15),
        ("acVersion", _W * 15),
        ("numberOfSessions", _I32),
        ("numCars", _I32),
        ("carModel", _W * 33),
        ("track", _W * 33),
        ("playerName", _W * 33),  # never read or logged
        ("playerSurname", _W * 33),  # never read or logged
        ("playerNick", _W * 33),  # never read or logged
        ("sectorCount", _I32),
        ("maxTorque", _F32),
        ("maxPower", _F32),
        ("maxRpm", _I32),
        ("maxFuel", _F32),
        ("suspensionMaxTravel", _F32 * 4),
        ("tyreRadius", _F32 * 4),
        ("maxTurboBoost", _F32),
        ("deprecated_1", _F32),
        ("deprecated_2", _F32),
        ("penaltiesEnabled", _I32),
        ("aidFuelRate", _F32),
        ("aidTireRate", _F32),
        ("aidMechanicalDamage", _F32),
        ("aidAllowTyreBlankets", _I32),
        ("aidStability", _F32),
        ("aidAutoClutch", _I32),
        ("aidAutoBlip", _I32),
        ("hasDRS", _I32),
        ("hasERS", _I32),
        ("hasKERS", _I32),
        ("kersMaxJ", _F32),
        ("engineBrakeSettingsCount", _I32),
        ("ersPowerControllerCount", _I32),
        ("trackSPlineLength", _F32),
        ("trackConfiguration", _W * 33),
    ]


PAGE_STRUCTS = {
    "physics": SPageFilePhysics,
    "graphics": SPageFileGraphic,
    "static": SPageFileStatic,
}

# Mapped views are page-granular (>= 4096 bytes), so copying sizeof(struct) bytes is always
# inside the mapping as long as every struct stays below one page.
if max(ctypes.sizeof(s) for s in PAGE_STRUCTS.values()) > 4096:  # pragma: no cover
    raise RuntimeError("shared-memory struct grew beyond one page; revisit the reader")


def decode_wstr(array) -> str:
    """Decode a UTF-16 code-unit array (NUL-terminated) to str."""
    raw = ctypes.string_at(ctypes.addressof(array), ctypes.sizeof(array))
    return raw.decode("utf-16-le", errors="replace").split("\x00", 1)[0].strip()


def set_wstr(array, text: str) -> None:
    """Write text into a UTF-16 code-unit array (used by the simulator and tests)."""
    capacity = ctypes.sizeof(array) - 2  # keep a terminating NUL
    data = text.encode("utf-16-le")[:capacity]
    ctypes.memset(array, 0, ctypes.sizeof(array))
    ctypes.memmove(array, data, len(data))
