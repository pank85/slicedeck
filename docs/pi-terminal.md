# Pi terminal in Settings

**Status:** implemented; this page also records the original implementation guide. The optional `/data/settings.env` and restart endpoint are not implemented. Container settings remain deployment-owned; update the host Compose environment or `.env` and run `docker compose up -d`.

The image bundles `pi-provider-litellm` 4.10.0 and loads it in each terminal session without modifying persistent Pi settings. Use `/login litellm` to configure the proxy URL and credentials; the provider is not configured automatically.

## Goal

Print-portal should have exactly one administrative surface: a Pi terminal in the
Settings tab. Once the container is running, the user talks to Pi and Pi changes the
project configuration. There are no printer forms, no option toggles and no separate
admin page to maintain.

Pi runs inside the same container as the FastAPI app. Every terminal connection is a
new, ephemeral Pi session (`pi --no-session`); nothing is resumed. Configuration that
must survive a recreate lives on the `/data` volume:

- Pi provider login, models and settings in `/data/pi-agent`
- the project skill in `/data/pi-agent/skills`
- printer store and encrypted secrets in `/data`
- optional container settings in `/data/settings.env`

`docker compose up -d --force-recreate` must not lose any of it.

## Non-goals

- No Pi chat UI, no agent HTTP API and no background Pi service.
- No second container and no second port.
- No session history or resume. Closing the tab ends the session.
- No Docker socket inside the container.
- No new authentication system. The terminal inherits the portal's trusted-network
  model.

## Design at a glance

```text
Browser (xterm.js)
   │  WebSocket /api/terminal/ws
   │  client -> {"type":"input","data":...} / {"type":"resize","cols":...,"rows":...}
   │  server -> binary UTF-8 terminal output
   ▼
FastAPI (app/main.py)
   │  pty.openpty() + subprocess.Popen(start_new_session=True)
   ▼
pi --no-session   (uid 1000, cwd /data/workspace)
   ├── /data/pi-agent/    auth.json, models.json, settings.json, skills/
   ├── /data/             printers.json, secret.key, jobs/, sliced/
   └── http://127.0.0.1:8088/api/...   app API for printer/config changes
```

Why this shape:

- A PTY per WebSocket gives a real interactive CLI without a session store.
- Running it in the app container avoids a second service, image and port.
- `/data` is already the persistent volume, so Pi config belongs there.
- `PI_CODING_AGENT_DIR` makes the config location explicit instead of depending on
  `HOME` (`docker/entrypoint.sh` already exports `HOME=/data/home`).
- `--no-session` makes the "new session every time" behaviour explicit.

## Reference implementation

HA-Pi-Voice-Satellite already implements this pattern. Local checkout on this machine:

```text
/home/pank/projects/hermes-voice-satellite
```

GitHub: <https://github.com/pank85/HA-Pi-Voice-Satellite>

Read these files before starting:

| File | What to take from it |
|---|---|
| `src/ha_pi_voice_satellite/terminal.py` | PTY process, resize clamping, WebSocket bridge, same-origin check, cleanup. |
| `src/ha_pi_voice_satellite/ui.py` | The `/terminal/ws` route, terminal environment and working-directory helpers. |
| `src/ha_pi_voice_satellite/templates/status.html` | xterm.js + fit addon wiring, binary frames, reconnect/clear toolbar. |
| `deploy/container-entrypoint.py` | `PI_CODING_AGENT_DIR`, skill seeding without overwriting user edits. |
| `tests/test_terminal.py` | PTY round-trip, resize clamp and origin tests. |
| `tests/test_ui.py` | Asserting the page ships the real terminal, not a styled transcript. |

One difference: the HA satellite terminal runs `pi --no-session; exec sh` so a shell
remains after Pi exits. For print-portal, run `pi --no-session` only unless a debugging
shell is explicitly wanted.

## Files to change in print-portal

| File | Change |
|---|---|
| `Dockerfile` | Add a Node build stage for the pinned Pi CLI, copy `node_modules`, add terminal assets and the skill. |
| `pi-cli/package.json`, `pi-cli/package-lock.json` | New. Pinned Pi CLI dependency and reproducible install. |
| `requirements.txt` | Add `websockets>=12`; plain `uvicorn` does not install a WebSocket implementation. |
| `docker/entrypoint.sh` | Create `/data/pi-agent`, seed the bundled skill only when absent, optionally source `/data/settings.env`. |
| `docker-compose.yml` | Set `PI_CODING_AGENT_DIR` and `PI_WORKSPACE`; keep `./data:/data`. |
| `app/terminal.py` | New. PTY process and WebSocket bridge, adapted from the reference. |
| `app/main.py` | Import `WebSocket`; add `/api/terminal/ws`. |
| `app/index.html` | Replace the Settings admin forms with the terminal; add xterm wiring and CSS. |
| `app/vendor/xterm/` | Vendored `xterm.js`, `xterm.css`, `addon-fit.js` and their notices. |
| `skills/print-portal/SKILL.md` | New. Tells Pi how to configure and operate this project. |
| `tests/test_terminal.py` | New. PTY and origin tests. |
| `tests/test_index_ui.py` | Assert the Settings page contains the terminal and no admin form. |
| `docs/README.md` | Link this page. |
| `README.md` | Mention that Settings is the Pi terminal. |

## Step 1: install Pi in the image

The runtime image already has a Node 22.23.4 binary copied in. Reuse it; do not add a
second Node runtime. The runtime image has no npm, so install the CLI in a Node stage
and copy only `node_modules`.

`pi-cli/package.json`:

```json
{
  "private": true,
  "dependencies": {
    "@earendil-works/pi-coding-agent": "1.8.0"
  }
}
```

Generate the lockfile on the host once:

```bash
cd pi-cli
npm install --package-lock-only
```

Dockerfile additions:

```dockerfile
FROM node:22.23.4-bookworm AS pi-cli
WORKDIR /opt/pi
COPY pi-cli/package.json pi-cli/package-lock.json ./
RUN npm ci --omit=dev

FROM ubuntu:24.04 AS runtime
# ... existing stages and packages ...

COPY --from=pi-cli /opt/pi/node_modules /opt/pi/node_modules

ENV PATH=/opt/pi/node_modules/.bin:$PATH \
    PI_CODING_AGENT_DIR=/data/pi-agent \
    PI_WORKSPACE=/data/workspace

# The skill is baked into the image and seeded into /data on first start.
COPY skills /opt/pi-skills
```

Notes:

- Pin the Pi version. Do not use `latest`.
- The `pi` bin is JavaScript with a `#!/usr/bin/env node` shebang, so
  `/usr/local/bin/node` must be on `PATH`.
- Keep the existing Node pin; Pi needs a Node with `node:sqlite`.
- The existing `mem_limit: 2g` is enough for the app plus one interactive Pi process.
- The runtime image does not install `curl` or `git`. Add `curl` if the skill uses the API examples below (or use Python's `urllib`), and add `git` only if Pi should inspect history.

## Step 2: persist configuration on `/data`

`docker-compose.yml` already mounts `./data:/data`. Add explicit Pi paths:

```yaml
services:
  print-portal:
    environment:
      - PI_CODING_AGENT_DIR=${PI_CODING_AGENT_DIR:-/data/pi-agent}
      - PI_WORKSPACE=${PI_WORKSPACE:-/data/workspace}
      # Keep deployment-owned values out of Pi-managed settings.
      - PORT=${PORT:-8088}
```

What persists across `docker compose up -d --force-recreate`:

| Path | Contents |
|---|---|
| `/data/pi-agent/auth.json` | Provider credentials from `pi` `/login`. |
| `/data/pi-agent/models.json` | Custom providers and model definitions. |
| `/data/pi-agent/settings.json` | Default provider/model and Pi preferences. |
| `/data/pi-agent/skills/` | Bundled and user skills. |
| `/data/pi-agent/NOTES.md` | Optional continuity notes, because sessions do not persist. |
| `/data/printers.json` | Printer store managed by the app API. |
| `/data/secret.key` | Encryption key for printer API keys. |
| `/data/jobs/`, `/data/sliced/` | Jobs and sliced output. |
| `/data/settings.env` | Optional Pi-managed container settings. |

Never bake `auth.json`, API keys, `printers.json`, `secret.key` or `/data` content into
the image or a Compose file.

## Step 3: seed the skill without overwriting user edits

`docker/entrypoint.sh` should create the directories and copy each bundled skill only
if the target does not exist:

```sh
DATA_DIR="${DATA_DIR:-/data}"
PI_AGENT_DIR="${PI_CODING_AGENT_DIR:-${DATA_DIR}/pi-agent}"
PI_WORKSPACE="${PI_WORKSPACE:-${DATA_DIR}/workspace}"

mkdir -p "$PI_AGENT_DIR/skills" "$PI_WORKSPACE"
if [ -d /opt/pi-skills ]; then
  for src in /opt/pi-skills/*; do
    [ -d "$src" ] || continue
    name="$(basename "$src")"
    if [ ! -e "$PI_AGENT_DIR/skills/$name" ]; then
      cp -R "$src" "$PI_AGENT_DIR/skills/$name"
    fi
  done
fi
export PI_CODING_AGENT_DIR="$PI_AGENT_DIR"
export PI_WORKSPACE
```

This is the same rule as the HA project: the image ships defaults, `/data` owns the
live copy, and a user edit is never overwritten on restart.

## Step 4: optional Pi-managed container settings

If Pi should change container-level settings without a human editing `.env`, add a
persistent env file that the entrypoint sources before `python -m config`:

```sh
# Source before computing PI_AGENT_DIR/PI_WORKSPACE so their overrides take effect.
SETTINGS_ENV="${DATA_DIR}/settings.env"
if [ -f "$SETTINGS_ENV" ]; then
  set -a
  . "$SETTINGS_ENV"
  set +a
fi
```

Precedence becomes: `/data/settings.env` > Compose environment > `config.py` defaults.
Document this, and keep `/data/settings.env` at mode `0600` because it may contain API keys. The skill must forbid changing bootstrap values such as `DATA_DIR`,
`PORT` and `ORCA_BIN` from Pi; they describe where the container itself lives.

Some values are read only at startup. For a true "no administration" flow, add a small
restart endpoint:

```python
@app.post("/api/admin/restart")
async def api_restart():
    # Validate first: a bad settings.env must not put the container in a restart loop.
    config.load_config()
    asyncio.get_running_loop().call_later(
        0.5, os.kill, os.getpid(), signal.SIGTERM
    )
    return {"ok": True, "restarting": True}
```

Compose already has `restart: unless-stopped`, so the container comes back. The delay
lets the response flush. This endpoint is as powerful as the terminal; do not expose it
more widely than the terminal. If you do not add it, Pi must print the exact host
command (`docker compose up -d`) and the user runs it.

## Step 5: the PTY bridge

Create `app/terminal.py`. Adapt the reference; the important parts are:

```python
"""Interactive PTY terminal bridged to the web UI."""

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

DEFAULT_TERMINAL_COMMAND: tuple[str, ...] = ("pi", "--no-session")
MAX_TERMINAL_COLS = 500
MAX_TERMINAL_ROWS = 200
READ_SIZE = 65536


def is_same_origin(origin: str | None, host: str | None) -> bool:
    """Allow non-browser clients and reject cross-site browser WebSockets."""
    if not origin:
        return True
    if not host:
        return False
    return urlsplit(origin).netloc == host


class TerminalProcess:
    def __init__(self, command: Sequence[str], *, cwd=None, env: Mapping[str, str] | None = None):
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

    def read(self, size: int = READ_SIZE) -> bytes:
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
        fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def close(self) -> None:
        if self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGHUP)
            except ProcessLookupError:
                pass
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
```

The WebSocket bridge:

```python
async def serve_terminal(websocket: WebSocket, *, command=DEFAULT_TERMINAL_COMMAND, cwd=None, env=None):
    await websocket.accept()
    loop = asyncio.get_running_loop()
    terminal = TerminalProcess(command, cwd=cwd, env=env)
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()
    fd = terminal.master_fd

    def on_readable() -> None:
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
            await websocket.send_bytes(data)

    loop.add_reader(fd, on_readable)
    pump_task = asyncio.create_task(pump())
    try:
        while True:
            message = await websocket.receive_text()
            try:
                payload = json.loads(message)
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            if payload.get("type") == "input" and isinstance(payload.get("data"), str):
                terminal.write(payload["data"].encode("utf-8", "replace"))
            elif payload.get("type") == "resize":
                try:
                    terminal.resize(payload.get("cols", 80), payload.get("rows", 24))
                except (TypeError, ValueError):
                    continue
    except WebSocketDisconnect:
        pass
    finally:
        loop.remove_reader(fd)
        pump_task.cancel()
        terminal.close()
```

Add the route in `app/main.py`:

```python
from fastapi import WebSocket

from terminal import is_same_origin, serve_terminal

@app.websocket("/api/terminal/ws")
async def terminal_socket(websocket: WebSocket) -> None:
    if not is_same_origin(websocket.headers.get("origin"), websocket.headers.get("host")):
        await websocket.close(code=1008)
        return
    await serve_terminal(
        websocket,
        cwd=os.environ.get("PI_WORKSPACE") or "/data",
        env=terminal_environment(),
    )
```

with:

```python
def terminal_environment() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("TERM", "xterm-256color")
    env.setdefault("LANG", "C.UTF-8")
    env["COLORTERM"] = "truecolor"
    return env
```

`cwd` must be writable by uid 1000. Fall back to `/data` if `/data/workspace` is not
available.

## Step 6: the frontend

Vendor the assets rather than loading a CDN. Put them under `app/vendor/xterm/`, which
is already served at `/vendor` by `app.mount("/vendor", StaticFiles(...))` in
`app/main.py:1010`:

```text
app/vendor/xterm/xterm.js
app/vendor/xterm/xterm.css
app/vendor/xterm/addon-fit.js
app/vendor/xterm/NOTICE
```

The reference uses `xterm.js 6.0.0` and `@xterm/addon-fit 0.11.0`.

Replace the Settings view body in `app/index.html` (currently around lines 1622-1695)
with:

```html
<section class="view" id="viewSettings" aria-labelledby="settingsTitle" hidden>
  <h1 id="settingsTitle" tabindex="-1">Settings</h1>
  <p class="view-sub">
    Everything is configured from Pi. Ask it to change a printer, a model or a container
    setting; there is no separate administration page.
  </p>
  <p class="secret-note">
    This terminal is a shell inside the container. Keep the portal on a trusted network.
  </p>
  <div class="terminal-toolbar">
    <span class="terminal-status" id="terminalStatus" role="status" aria-live="polite">Not connected</span>
    <button type="button" class="btn" id="terminalCtrlC">Ctrl+C</button>
    <button type="button" class="btn" id="terminalClear">Clear</button>
    <button type="button" class="btn" id="terminalReconnect">Reconnect</button>
  </div>
  <div class="terminal-shell">
    <div id="piTerminal" aria-label="Pi terminal"></div>
  </div>
</section>
```

Include the assets near the other scripts:

```html
<link rel="stylesheet" href="/vendor/xterm/xterm.css">
<script src="/vendor/xterm/xterm.js"></script>
<script src="/vendor/xterm/addon-fit.js"></script>
```

Minimal wiring, adapted from the reference:

```js
const term = new Terminal({
  cursorBlink: true,
  convertEol: false,
  scrollback: 5000,
  fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace',
  fontSize: 13,
});
const fit = new FitAddon.FitAddon();
term.loadAddon(fit);
term.open(document.getElementById('piTerminal'));
fit.fit();

let socket = null;
function connect() {
  if (socket) {
    socket.onclose = null;
    socket.close();
  }
  socket = new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/api/terminal/ws`);
  socket.binaryType = 'arraybuffer';
  socket.onopen = () => sendResize();
  socket.onmessage = (event) => {
    term.write(event.data instanceof ArrayBuffer ? new Uint8Array(event.data) : String(event.data));
  };
  socket.onclose = () => term.write('\r\n\x1b[33mTerminal disconnected. Press Reconnect.\x1b[0m\r\n');
}
function sendResize() {
  if (socket?.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({ type: 'resize', cols: term.cols, rows: term.rows }));
  }
}
term.onData((data) => {
  if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: 'input', data }));
});
new ResizeObserver(() => { fit.fit(); sendResize(); }).observe(document.querySelector('.terminal-shell'));
connect();
```

There is deliberately no `localStorage` for terminal content or Pi session state. A
reconnect, page refresh or tab close starts a new Pi process and a new conversation.

### UI notes

The terminal is a command surface, so the usual interface rules still apply:

- Give the terminal region and the hidden xterm textarea accessible names.
- Move focus into the terminal when the Settings view opens, and keep a visible focus
  ring on the toolbar buttons.
- Toolbar buttons are touch targets: at least 44x44 px, with pressed/disabled states.
- Test at 320 px width. The terminal must not cause horizontal page scroll; xterm
  handles its own overflow.
- Keep body text at 16 px; terminal font can be 13-14 px but must remain legible.
- Maintain 4.5:1 contrast for status text and buttons.
- Add a `Ctrl+C` button for mobile users who cannot send the key combination.
- Respect `prefers-reduced-motion`; avoid animated terminal chrome.
- A skip link to the terminal is useful if the page navigation is long.

## Step 7: make Settings terminal-only

After the terminal works:

1. Remove the printer list, printer form and interface-options card from
   `#viewSettings` in `app/index.html`.
2. Remove the `loadPrinters()` call from `setView()` (`app/index.html:1829`) and delete
   front-end printer-admin code that is no longer referenced.
3. Keep the `/api/printers` routes in `app/main.py`; Pi uses them.
4. Keep the confirm/preview dialogs; they are not settings.
5. Pi manages printers through the local API, for example:

```bash
curl -fsS http://127.0.0.1:8088/api/printers
curl -fsS -X POST http://127.0.0.1:8088/api/printers \
  -H 'content-type: application/json' \
  -d '{"name":"Voron","url":"http://voron.lan:7125","api_key":"...","ui_url":"http://voron.lan/"}'
curl -fsS -X POST http://127.0.0.1:8088/api/printers/<id>/select
```

Using the API keeps the printer key encrypted at rest. Do not hand-edit
`/data/printers.json` while the app is running.

## Step 8: the project skill

Pi needs to know how this project works. Create `skills/print-portal/SKILL.md`; it is
baked into the image and seeded into `/data/pi-agent/skills/print-portal` on first
start. A starter:

```markdown
---
name: print-portal
description: Configure and operate the SliceDeck print-portal container from inside it. Use for printers, settings, jobs and troubleshooting.
---

# Print portal

You are running inside the print-portal container, reached through the Settings
terminal. There is no separate admin UI; you are the admin UI.

## Facts
- FastAPI app in `/app`, listening on `http://127.0.0.1:${PORT:-8088}`.
- Persistent state: `/data`. Never delete it.
- Pi state: `/data/pi-agent` (auth.json, models.json, settings.json, skills/).
- Container settings: `/data/settings.env`, read at startup.
- Code in `/app` comes from the image; edits there are lost on recreate.

## Printers
Use the API, not printers.json:
- `curl -fsS http://127.0.0.1:8088/api/printers`
- `curl -fsS -X POST .../api/printers -H 'content-type: application/json' -d '{...}'`
- `curl -fsS -X POST .../api/printers/<id>/select`
Never echo an API key back to the user.

## Settings
Edit `/data/settings.env` for container settings, then either call
`POST /api/admin/restart` (if implemented) or tell the user the exact host command.
Do not change DATA_DIR, PORT or ORCA_BIN.

## Verify
- `curl -fsS http://127.0.0.1:8088/api/health`
- `curl -fsS http://127.0.0.1:8088/api/printers`

## Do not
- Print secrets from auth.json, secret.key or printers.json.
- Delete /data or run destructive git commands.
- Edit /app and expect persistence.
```

Extend it with the real printer API schema, the slicing job flow and the project's
failure modes once you have read `app/main.py` and `docs/`.

## Step 9: tests

Add `tests/test_terminal.py`, adapted from the reference:

- PTY round-trip: `TerminalProcess(["sh", "-c", "printf ready; cat"])`; read `ready`,
  resize, write `hello\n`, read `hello`.
- Empty command raises `ValueError`.
- Resize clamps `(0, 0)` and `(10000, 10000)` to sane bounds.
- `is_same_origin` table: no Origin allowed, matching origin allowed, cross-site
  rejected, missing Host rejected when Origin exists.

Extend `tests/test_index_ui.py`:

- `/` contains `id="piTerminal"`, `xterm.js`, `addon-fit.js` and
  `/api/terminal/ws`.
- The Settings view no longer contains `id="printerForm"` or `id="printerList"`.

A WebSocket integration test can stub `serve_terminal` and assert the route rejects a
cross-origin handshake with code 1008. Avoid spawning a real interactive `pi` in CI.

## Step 10: security

The terminal is remote code execution for anyone who can reach the portal. The portal
has no login, so:

- Bind to a trusted network or put it behind an authenticating reverse proxy.
- Run Pi as uid 1000 (`USER app`), never root.
- Keep the same-origin WebSocket check; it stops cross-site browser connections, but
  it is not authentication.
- Do not log keystrokes or terminal output.
- Kill the whole process group on disconnect (`start_new_session=True` plus
  `os.killpg`).
- Do not mount the Docker socket. If container restarts are needed, use the narrow
  restart endpoint above.
- If exposed through a reverse proxy, verify `Origin` and `Host` still match, or the
  WebSocket will be rejected with 1008.

## Definition of done

- [ ] Settings tab shows the Pi terminal and no printer/option admin forms.
- [ ] `pi --no-session` starts as uid 1000 in `/data/workspace` (or `/data`).
- [ ] Closing the tab kills the Pi process; reconnecting starts a fresh session.
- [ ] `/login` and `/model` changes survive `docker compose up -d --force-recreate`.
- [ ] The bundled skill appears on first start and a user edit survives restart.
- [ ] No new container, port or Docker socket.
- [ ] `websockets` is installed and the WebSocket handshake works under uvicorn.
- [ ] Tests pass; the amd64 image builds; a manual terminal round-trip works on desktop
      and mobile width.
- [ ] `docs/README.md` and `README.md` link this page.
