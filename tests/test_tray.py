"""Tray pieces that do not need a screen: paths, icon images, menu, single instance, startup."""

import logging
import os
import sys

import pytest

os.environ.setdefault("PYSTRAY_BACKEND", "dummy")  # no display needed
pytest.importorskip("pystray")
pytest.importorskip("PIL")

from recorder import tray  # noqa: E402
from recorder.config import Config  # noqa: E402
from recorder.service import (  # noqa: E402
    IDLE, PAUSED, PROBLEM, RECORDING, WAITING, RecorderService,
)


def test_paths_are_relative_to_the_program_folder(tmp_path, monkeypatch):
    assert tray.resolve("data", tmp_path) == tmp_path / "data"
    absolute = tmp_path / "elsewhere"
    assert tray.resolve(absolute, tmp_path / "x") == absolute
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "ACRecorder.exe"))
    assert tray.base_dir() == tmp_path.resolve()
    monkeypatch.delattr(sys, "frozen")
    monkeypatch.chdir(tmp_path)
    assert tray.base_dir() == tmp_path


def test_icons_differ_by_state_and_have_the_requested_size():
    images = {s: tray.make_icon_image(s, 32) for s in (WAITING, IDLE, RECORDING, PAUSED, PROBLEM)}
    assert all(img.size == (32, 32) and img.mode == "RGBA" for img in images.values())
    centre = {s: img.getpixel((16, 16)) for s, img in images.items()}
    assert centre[RECORDING][:3] == (46, 184, 114)  # green, filled
    assert centre[PROBLEM][:3] == (240, 140, 50)  # orange, filled
    assert centre[PAUSED][:3] != centre[WAITING][:3]  # paused is a ring: the middle is the tile
    assert tray.make_icon_image("nonsense", 16).size == (16, 16)  # unknown state: falls back


def test_logging_goes_to_a_file_only(tmp_path):
    path = tray.setup_logging(tmp_path / "logs", "INFO")
    assert path == tmp_path / "logs" / "recorder.log"
    logging.getLogger("recorder.test").info("hello tray")
    for handler in logging.getLogger().handlers:
        handler.flush()
    assert "hello tray" in path.read_text(encoding="utf-8")
    assert not any(type(h) is logging.StreamHandler for h in logging.getLogger().handlers)


class FakeKernel32:
    def __init__(self, already_running):
        self.already_running = already_running
        self.closed = []

    def CreateMutexW(self, attrs, owner, name):
        self.name = name
        return 1234

    def GetLastError(self):
        return 183 if self.already_running else 0

    def CloseHandle(self, handle):
        self.closed.append(handle)


def test_a_second_instance_is_detected_and_the_first_is_not():
    first = tray.SingleInstance(FakeKernel32(False))
    assert first.acquired
    second = tray.SingleInstance(FakeKernel32(True))
    assert not second.acquired
    kernel = FakeKernel32(False)
    guard = tray.SingleInstance(kernel)
    guard.release()
    guard.release()  # idempotent
    assert kernel.closed == [1234] and kernel.name == tray.MUTEX_NAME


def test_no_guard_is_needed_off_windows():
    if sys.platform != "win32":
        assert tray.SingleInstance().acquired


class StubService:
    def __init__(self):
        self.running = True
        self.toggled = 0
        self._status = RecorderService(Config(), "x").status()

    def status(self):
        return self._status

    def toggle(self):
        self.toggled += 1
        self.running = not self.running


def test_menu_has_the_expected_items_and_actions():
    import pystray

    calls = []
    service = StubService()
    menu = tray.build_menu(service, on_open_data=lambda: calls.append("data"),
                           on_open_log=lambda: calls.append("log"), on_quit=lambda: calls.append("quit"))
    items = [i for i in menu.items if i is not pystray.Menu.SEPARATOR]
    labels = [i.text for i in items]
    assert labels[0] == "Recording paused" and labels[1].startswith("0 saved")
    assert labels[2:] == ["Pause recording", "Open data folder", "Open log file", "Quit"]
    assert not items[0].enabled and not items[1].enabled  # status lines are not clickable

    by_text = {i.text: i for i in items}
    for name in ("Open data folder", "Open log file", "Quit"):
        by_text[name](None)
    toggle = by_text["Pause recording"]
    toggle(None)
    assert calls == ["data", "log", "quit"] and service.toggled == 1
    assert toggle.text == "Resume recording"  # the label follows the service state


class _Guard:
    def __init__(self, acquired=True):
        self.acquired = acquired

    def release(self):
        pass


@pytest.fixture
def no_dialogs_and_no_real_mutex(monkeypatch):
    """main() must never open a real dialog (Windows blocks on it) or take the real single-instance
    mutex (it would fail whenever the actual recorder is running). Dialogs are captured instead."""
    boxes = []
    monkeypatch.setattr(tray, "message_box", lambda title, text: boxes.append(text))
    monkeypatch.setattr(tray, "SingleInstance", lambda: _Guard(True))
    return boxes


def test_main_refuses_to_start_twice(tmp_path, monkeypatch, no_dialogs_and_no_real_mutex):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tray, "SingleInstance", lambda: _Guard(False))
    assert tray.main(["--data-dir", str(tmp_path / "d")]) == 1
    assert any("already running" in text for text in no_dialogs_and_no_real_mutex)


def test_main_reports_a_broken_settings_file(tmp_path, monkeypatch, no_dialogs_and_no_real_mutex):
    bad = tmp_path / "ac-recorder.json"
    bad.write_text('{"sample_rate_hz": 9999}')
    monkeypatch.chdir(tmp_path)
    assert tray.main([]) == 2
    assert any("settings file" in text for text in no_dialogs_and_no_real_mutex)


def test_main_starts_the_service_runs_the_tray_and_stops(tmp_path, monkeypatch, no_dialogs_and_no_real_mutex):
    seen = {}

    def fake_run_tray(service, data_dir, log_path):
        seen["running"] = service.running
        seen["data_dir"] = data_dir
        seen["log"] = log_path

    monkeypatch.setattr(tray, "run_tray", fake_run_tray)
    monkeypatch.chdir(tmp_path)
    assert tray.main(["--simulate", "practice"]) == 0
    assert seen["running"] is True
    assert seen["data_dir"] == tmp_path / "data" and seen["log"] == tmp_path / "logs" / "recorder.log"


def test_settings_file_next_to_the_program_is_used(tmp_path, monkeypatch):
    (tmp_path / "ac-recorder.json").write_text('{"data_dir": "laps", "sample_rate_hz": 10}')
    monkeypatch.chdir(tmp_path)
    captured = {}
    monkeypatch.setattr(tray, "run_tray", lambda service, data_dir, log_path: captured.update(d=data_dir, hz=service._config.sample_rate_hz))
    assert tray.main(["--simulate", "practice"]) == 0
    assert captured == {"d": tmp_path / "laps", "hz": 10}


def test_the_example_settings_file_is_valid():
    from pathlib import Path

    example = Path(__file__).resolve().parents[1] / "ac-recorder.example.json"
    assert Config.from_file(example) == Config()  # it documents the defaults


def test_build_script_command_line(tmp_path):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("build_exe", Path(__file__).resolve().parents[1] / "scripts" / "build_exe.py")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    one = build.pyinstaller_command(onedir=False, icon=tmp_path / "i.ico")
    assert "--onefile" in one and "--noconsole" in one and "pystray._win32" in one
    assert one[-1].endswith("tray_app.py") and "--onedir" not in one
    assert "--onedir" in build.pyinstaller_command(onedir=True, icon=tmp_path / "i.ico")
    build.make_icon(tmp_path / "x.ico")
    assert (tmp_path / "x.ico").stat().st_size > 1000
