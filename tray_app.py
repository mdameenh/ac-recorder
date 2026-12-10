"""Entry point for the packaged application (PyInstaller needs a plain script)."""

from recorder.tray import run

if __name__ == "__main__":
    run()
