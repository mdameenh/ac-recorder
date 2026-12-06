import ctypes

import pytest

from recorder.ac_shared_memory import AcConnection, AcPages, LayoutError, WindowsBackend
from recorder.shm_layout import (
    SPageFileGraphic,
    SPageFilePhysics,
    SPageFileStatic,
    decode_wstr,
    set_wstr,
)

from helpers import FakeClock, ScriptedBackend, make_pages, pages_to_raw


def test_struct_sizes_match_the_documented_layout():
    # Sizes follow from the field order with 4-byte packing and 2-byte wide chars.
    assert ctypes.sizeof(SPageFilePhysics) == 248
    assert ctypes.sizeof(SPageFileGraphic) == 280
    assert ctypes.sizeof(SPageFileStatic) == 592


def test_key_field_offsets():
    assert SPageFilePhysics.speedKmh.offset == 28
    assert SPageFilePhysics.rpms.offset == 20
    # 3 ints (12 bytes) + four 15-code-unit time strings (4 x 30 bytes) = 132
    assert SPageFileGraphic.completedLaps.offset == 132
    assert SPageFileGraphic.normalizedCarPosition.offset == 248


def test_wide_string_roundtrip_including_non_ascii_and_truncation():
    st = SPageFileStatic()
    set_wstr(st.track, "Nürburgring")
    assert decode_wstr(st.track) == "Nürburgring"
    set_wstr(st.track, "x" * 100)  # longer than the 33 code units available
    assert decode_wstr(st.track) == "x" * 32


def test_from_bytes_parses_and_exposes_metadata():
    pages = AcPages.from_bytes(pages_to_raw(make_pages(track="spa", layout="", car="rss")))
    assert pages.track == "spa"
    assert pages.layout is None  # empty layout string means "default layout"
    assert pages.car == "rss"
    assert pages.track_length_m == pytest.approx(5793.0)
    assert pages.layout_warnings() == []


def test_short_page_is_rejected():
    raw = pages_to_raw(make_pages())
    raw["physics"] = raw["physics"][:100]
    with pytest.raises(LayoutError):
        AcPages.from_bytes(raw)


def test_layout_warnings_catch_garbage():
    pages = make_pages(speed=float("nan"))
    pages.static.trackSPlineLength = -3.0
    warnings = pages.layout_warnings()
    assert any("speedKmh" in w for w in warnings)
    assert any("trackSPlineLength" in w for w in warnings)


def test_player_identity_is_not_exposed():
    pages = make_pages()
    set_wstr(pages.static.playerName, "Secret Name")
    public = {n for n in dir(AcPages) if not n.startswith("_")}
    assert not any("player" in n.lower() for n in public)


# -- connection lifecycle --------------------------------------------------------------------


def make_connection(backend, clock, **kw):
    return AcConnection(backend, clock=clock, **kw)


def test_not_connected_while_game_is_absent_and_retries_are_throttled():
    backend, clock = ScriptedBackend(), FakeClock(100.0)
    backend.available = False
    conn = make_connection(backend, clock, reconnect_interval_s=1.0)
    assert conn.poll() is None
    assert conn.poll() is None  # same instant: no second attempt
    assert backend.open_calls == 1
    clock.advance(1.0)
    assert conn.poll() is None
    assert backend.open_calls == 2


def test_connects_when_game_appears():
    backend, clock = ScriptedBackend(), FakeClock(100.0)
    backend.available = False
    conn = make_connection(backend, clock, reconnect_interval_s=1.0)
    assert conn.poll() is None
    backend.available = True
    backend.set_pages(make_pages())
    clock.advance(1.0)
    pages = conn.poll()
    assert pages is not None and conn.is_open


def test_detects_game_exit_when_packets_stop_and_reopen_fails():
    backend, clock = ScriptedBackend(), FakeClock(100.0)
    backend.set_pages(make_pages(physics_packet=5, graphics_packet=5))
    conn = make_connection(backend, clock, stale_timeout_s=3.0)
    assert conn.poll() is not None
    clock.advance(2.0)
    assert conn.poll() is not None  # not stale long enough yet
    backend.available = False  # the game exits: mapping can no longer be opened
    clock.advance(1.5)
    assert conn.poll() is None
    assert not conn.is_open


def test_paused_game_stays_connected():
    backend, clock = ScriptedBackend(), FakeClock(100.0)
    backend.set_pages(make_pages(physics_packet=5, graphics_packet=5))
    conn = make_connection(backend, clock, stale_timeout_s=3.0)
    conn.poll()
    clock.advance(3.5)
    assert conn.poll() is not None  # packets frozen, but the mapping still opens
    assert conn.is_open


def test_changing_packets_never_count_as_stale():
    backend, clock = ScriptedBackend(), FakeClock(100.0)
    conn = make_connection(backend, clock, stale_timeout_s=3.0)
    for i in range(1, 20):
        backend.set_pages(make_pages(physics_packet=i, graphics_packet=i))
        assert conn.poll() is not None
        clock.advance(1.0)
    assert backend.close_calls == 0


def test_read_failure_is_treated_as_disconnect():
    backend, clock = ScriptedBackend(), FakeClock(100.0)
    backend.set_pages(make_pages())
    conn = make_connection(backend, clock)
    assert conn.poll() is not None
    backend.raw = None
    assert conn.poll() is None
    assert not conn.is_open


# -- Windows backend against a fake kernel32 -------------------------------------------------


class FakeKernel32:
    def __init__(self, present: set[str]) -> None:
        self.present = present
        self.buffers = {}
        self.unmapped = []
        self.closed = []

    def OpenFileMappingW(self, access, inherit, name):
        assert access == 0x0004 and inherit is False  # read-only, as promised
        return 1000 + len(self.buffers) if name in self.present else 0

    def MapViewOfFile(self, handle, access, hi, lo, size):
        assert access == 0x0004
        name = next(n for n in self.present)  # simple: content not needed here
        buf = ctypes.create_string_buffer(8192)
        self.buffers[handle] = buf
        return ctypes.addressof(buf)

    def UnmapViewOfFile(self, address):
        self.unmapped.append(address)
        return True

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return True


def test_windows_backend_fails_cleanly_when_a_page_is_missing():
    from recorder.shm_layout import MAP_NAMES

    present = {MAP_NAMES["physics"], MAP_NAMES["graphics"]}  # static missing
    k32 = FakeKernel32(present)
    backend = WindowsBackend(kernel32=k32)
    assert backend.open() is False
    assert len(k32.unmapped) == len(k32.closed) == 2  # partial opens are released
    assert backend.read("physics") is None


def test_windows_backend_reads_all_pages_and_releases_on_close():
    from recorder.shm_layout import MAP_NAMES

    k32 = FakeKernel32(set(MAP_NAMES.values()))
    backend = WindowsBackend(kernel32=k32)
    assert backend.open() is True
    assert len(backend.read("physics")) == ctypes.sizeof(SPageFilePhysics)
    assert len(backend.read("static")) == ctypes.sizeof(SPageFileStatic)
    backend.close()
    assert len(k32.unmapped) == 3 and len(k32.closed) == 3
    assert backend.read("physics") is None
