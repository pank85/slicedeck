import base64
import fcntl
import os
import select
import signal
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


def test_resize_signals_process_group(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    process = TerminalProcess.__new__(TerminalProcess)
    process.master_fd = 123
    process.process = SimpleNamespace(pid=456, returncode=None)
    ioctl = Mock()
    killpg = Mock()
    monkeypatch.setattr("terminal.fcntl.ioctl", ioctl)
    monkeypatch.setattr("terminal.os.killpg", killpg)
    process.resize(80, 24)
    ioctl.assert_called_once_with(123, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    killpg.assert_called_once_with(456, signal.SIGWINCH)
    killpg.side_effect = ProcessLookupError
    process.resize(80, 24)
    process.process.returncode = 0
    killpg.reset_mock()
    process.resize(80, 24)
    killpg.assert_not_called()


def test_terminal_put(client, tmp_path, monkeypatch):
    import main

    monkeypatch.setattr(main.tempfile, "mkdtemp", lambda prefix: str(tmp_path))
    result = client.post("/api/terminal/put", json={
        "filename": "../hello.txt", "data_base64": base64.b64encode(b"hello").decode(),
    })
    assert result.status_code == 200
    assert result.json() == {"path": str(tmp_path / "hello.txt"), "filename": "hello.txt", "size": 5}
    assert (tmp_path / "hello.txt").read_bytes() == b"hello"
    assert (tmp_path / "hello.txt").stat().st_mode & 0o777 == 0o600


def test_terminal_put_rejects_invalid_and_oversize(client):
    assert client.post("/api/terminal/put", json={"filename": "x", "data_base64": "!"}).status_code == 400
    assert client.post("/api/terminal/put", json={"filename": "..", "data_base64": ""}).status_code == 400
    data = base64.b64encode(b"x" * (10 * 1024 * 1024 + 1)).decode()
    assert client.post("/api/terminal/put", json={"filename": "x", "data_base64": data}).status_code == 413
    assert client.post("/api/terminal/put", headers={"origin": "https://evil.example"}, json={}).status_code == 403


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
