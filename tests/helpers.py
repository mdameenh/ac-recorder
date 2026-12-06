"""Test helpers: build raw page bytes and a scripted backend with a manual clock."""

from __future__ import annotations

from typing import Optional

from recorder.ac_shared_memory import AcPages
from recorder.shm_layout import (
    AcSessionType,
    AcStatus,
    SPageFileGraphic,
    SPageFilePhysics,
    SPageFileStatic,
    set_wstr,
)


class FakeClock:
    def __init__(self, t: float = 0.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


def make_pages(
    *,
    status: int = AcStatus.LIVE,
    session: int = AcSessionType.PRACTICE,
    track: str = "monza",
    layout: str = "gp",
    car: str = "ks_car",
    laps: int = 0,
    distance: float = 0.0,
    physics_packet: int = 1,
    graphics_packet: int = 1,
    speed: float = 120.5,
    **physics_fields,
) -> AcPages:
    st = SPageFileStatic()
    set_wstr(st.smVersion, "1.7")
    set_wstr(st.acVersion, "1.16.4")
    set_wstr(st.track, track)
    set_wstr(st.trackConfiguration, layout)
    set_wstr(st.carModel, car)
    st.sectorCount = 3
    st.maxRpm = 9000
    st.trackSPlineLength = 5793.0

    gr = SPageFileGraphic()
    gr.packetId = graphics_packet
    gr.status = int(status)
    gr.session = int(session)
    gr.completedLaps = laps
    gr.distanceTraveled = distance
    gr.normalizedCarPosition = 0.25

    ph = SPageFilePhysics()
    ph.packetId = physics_packet
    ph.speedKmh = speed
    ph.rpms = 7000
    ph.gear = 4
    ph.gas = 0.8
    for name, value in physics_fields.items():
        setattr(ph, name, value)
    return AcPages(physics=ph, graphics=gr, static=st)


def pages_to_raw(pages: AcPages) -> dict[str, bytes]:
    return {
        "physics": bytes(pages.physics),
        "graphics": bytes(pages.graphics),
        "static": bytes(pages.static),
    }


class ScriptedBackend:
    """MemoryBackend whose content and availability the test controls."""

    def __init__(self) -> None:
        self.available = True
        self.raw: Optional[dict[str, bytes]] = None
        self.open_calls = 0
        self.close_calls = 0
        self._open = False

    def set_pages(self, pages: AcPages) -> None:
        self.raw = pages_to_raw(pages)

    def open(self) -> bool:
        self.open_calls += 1
        self._open = self.available
        return self._open

    def close(self) -> None:
        self.close_calls += 1
        self._open = False

    def read(self, page: str) -> Optional[bytes]:
        if not self._open or self.raw is None:
            return None
        return self.raw[page]
