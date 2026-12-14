"""Interactive PTY terminal bridged to the web UI.

The terminal runs the Pi CLI inside the same container, so provider login and
model selection use the same ``PI_CODING_AGENT_DIR`` as the embedded agent.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import pty
import select
import signal
import struct
import subprocess
import termios
from collections.abc import Mapping, Sequence
from urllib.parse import urlsplit

from fastapi import WebSocket, WebSocketDisconnect

DEFAULT_TERMINAL_COMMAND: tuple[str, ...] = (
    "pi",
    "--no-session",
    "--extension",
    "/opt/pi/node_modules/pi-provider-litellm/src/index.ts",
)
MAX_TERMINAL_COLS = 500
MAX_TERMINAL_ROWS = 200
READ_SIZE = 65536


def is_same_origin(origin: str | None, host: str | None) -> bool:
    """Allow non-browser clients and reject cross-site browser WebSockets."""
    if not origin:
        return True
    if not host:
        return False
    try:
        parsed = urlsplit(origin)
        return parsed.scheme in ("http", "https") and parsed.netloc.lower() == host.lower()
    except ValueError:
        return False


class TerminalProcess:
    """A child process attached to a PTY master."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        if not command:
            raise ValueError("terminal command must not be empty")
        self.master_fd, slave_fd = pty.openpty()
        try:
            self.process = subprocess.Popen(
                list(command),
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                cwd=cwd,
                env=dict(env) if env is not None else None,
                close_fds=True,
                start_new_session=True,
            )
        except BaseException:
            os.close(self.master_fd)
            raise
        finally:
            os.close(slave_fd)
        os.set_blocking(self.master_fd, False)

    @property
    def pid(self) -> int:
        return self.process.pid

    def read(self, size: int = READ_SIZE) -> bytes:
        """Read available output; raises BlockingIOError when nothing is ready."""
        return os.read(self.master_fd, size)

    def write(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            try:
                written = os.write(self.master_fd, view)
            except BlockingIOError:
                select.select([], [self.master_fd], [], 0.05)
                continue
            view = view[written:]

    def resize(self, cols: int, rows: int) -> None:
        cols = max(1, min(int(cols), MAX_TERMINAL_COLS))
        rows = max(1, min(int(rows), MAX_TERMINAL_ROWS))
        fcntl.ioctl(
            self.master_fd,
            termios.TIOCSWINSZ,
            struct.pack("HHHH", rows, cols, 0, 0),
        )
        if self.process.returncode is None:
            try:
                os.killpg(self.process.pid, signal.SIGWINCH)
            except ProcessLookupError:
                pass

    def close(self) -> None:
        # The group may outlive its leader, so signal it even if Pi already exited.
        try:
            os.killpg(self.process.pid, signal.SIGHUP)
        except ProcessLookupError:
            pass
        if self.process.poll() is None:
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                self.process.wait()
        try:
            os.close(self.master_fd)
        except OSError:
            pass

    def __enter__(self) -> "TerminalProcess":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


async def serve_terminal(
    websocket: WebSocket,
    *,
    command: Sequence[str] = DEFAULT_TERMINAL_COMMAND,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> None:
    """Bridge a WebSocket to a PTY until either side closes.

    Client messages are JSON objects:
      {"type": "input", "data": "..."}      keystrokes
      {"type": "resize", "cols": 120, "rows": 30}
    Server output is sent as binary UTF-8 terminal bytes.
    """
    await websocket.accept()
    loop = asyncio.get_running_loop()
    try:
        terminal = TerminalProcess(command, cwd=cwd, env=env)
    except OSError:
        await websocket.close(code=1011, reason="Unable to start Pi")
        return
    queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=32)
    fd = terminal.master_fd

    def on_readable() -> None:
        if queue.full():
            loop.remove_reader(fd)
            return
        try:
            data = terminal.read()
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if data:
            queue.put_nowait(data)
        else:
            loop.remove_reader(fd)
            queue.put_nowait(None)

    async def pump() -> None:
        while True:
            data = await queue.get()
            if data is None:
                return
            loop.add_reader(fd, on_readable)
            await websocket.send_bytes(data)

    loop.add_reader(fd, on_readable)
    pump_task = asyncio.create_task(pump())
    async def receive() -> None:
        while True:
            message = await websocket.receive_text()
            try:
                payload = json.loads(message)
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            if payload.get("type") == "input" and isinstance(payload.get("data"), str):
                await asyncio.to_thread(terminal.write, payload["data"].encode("utf-8", "replace"))
            elif payload.get("type") == "resize":
                try:
                    terminal.resize(payload.get("cols", 80), payload.get("rows", 24))
                except (TypeError, ValueError, OverflowError):
                    continue
    receive_task = asyncio.create_task(receive())
    try:
        done, _ = await asyncio.wait((pump_task, receive_task), return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            try:
                task.result()
            except (WebSocketDisconnect, OSError, RuntimeError):
                pass
    finally:
        loop.remove_reader(fd)
        pump_task.cancel()
        receive_task.cancel()
        terminal.close()
        await asyncio.gather(pump_task, receive_task, return_exceptions=True)
        try:
            await websocket.close()
        except (RuntimeError, WebSocketDisconnect):
            pass
