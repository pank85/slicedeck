import fcntl
import os
import select
import struct
import sys
import termios
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from terminal import DEFAULT_TERMINAL_COMMAND, TerminalProcess, is_same_origin


def test_terminal_loads_bundled_litellm_provider():
    import json

    root = Path(__file__).resolve().parents[1]
    package = json.loads((root / "pi-cli/package.json").read_text())
    lock = json.loads((root / "pi-cli/package-lock.json").read_text())
    version = package["dependencies"]["pi-provider-litellm"]
    assert version == "4.10.0"
    assert lock["packages"]["node_modules/pi-provider-litellm"]["version"] == version
    assert DEFAULT_TERMINAL_COMMAND == (
        "pi", "--no-session", "--extension",
        "/opt/pi/node_modules/pi-provider-litellm/src/index.ts",
    )


def read_until(terminal, expected):
    result = b""
    deadline = time.monotonic() + 3
    while expected not in result and time.monotonic() < deadline:
        ready, _, _ = select.select([terminal.master_fd], [], [], 0.1)
        if ready:
            result += terminal.read()
    assert expected in result


def test_pty_round_trip_and_resize():
    with TerminalProcess(["sh", "-c", "printf ready; cat"]) as terminal:
        read_until(terminal, b"ready")
        for cols, rows, expected in [(0, 0, (1, 1)), (10000, 10000, (200, 500))]:
            terminal.resize(cols, rows)
            result = fcntl.ioctl(terminal.master_fd, termios.TIOCGWINSZ, b"\0" * 8)
            assert struct.unpack("HHHH", result)[:2] == expected
        terminal.write(b"hello\n")
        read_until(terminal, b"hello")
        pid = terminal.pid
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_empty_command():
    with pytest.raises(ValueError):
        TerminalProcess([])


@pytest.mark.parametrize("origin,host,allowed", [
    (None, None, True), ("http://portal:8088", "portal:8088", True),
    ("https://evil.example", "portal:8088", False),
    ("http://portal", None, False), ("null", "portal", False),
    ("http://[", "portal", False),
])
def test_origin(origin, host, allowed):
    assert is_same_origin(origin, host) is allowed
