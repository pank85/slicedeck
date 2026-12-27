"""Run the configured Pi agent to suggest print options, without printer access."""
from __future__ import annotations

import json
import os
import subprocess
import threading
from typing import Any

PI_BIN = os.environ.get("PI_BIN", "/opt/pi/node_modules/.bin/pi")
PI_EXTENSION = "/opt/pi/node_modules/pi-provider-litellm/src/index.ts"
_SYSTEM_PROMPT = (
    "Give concise 3D printing advice based only on the supplied JSON context. "
    "Return a JSON object with exactly these fields: summary (string), options "
    "(object containing boolean supports, brim, auto_orient, shrink_to_fit, "
    "support_fins), suggested_process (string or null), preset_notes (array of "
    "strings), warnings (array of strings). Do not use tools."
)
_OPTIONS = frozenset({"supports", "brim", "auto_orient", "shrink_to_fit", "support_fins"})
_FIELDS = frozenset({"summary", "options", "suggested_process", "preset_notes", "warnings"})
_SEMAPHORE = threading.BoundedSemaphore(2)
_MAX_OUTPUT_CHARS = 256 * 1024
_MAX_JSON_CANDIDATES = 100


class AdviceError(RuntimeError):
    """The advice request failed or produced invalid output."""


class AdviceUnavailable(AdviceError):
    """Pi is missing or has no configured model."""


def _valid_result(value: Any) -> bool:
    if not isinstance(value, dict) or set(value) != _FIELDS:
        return False
    options = value["options"]
    return (
        isinstance(value["summary"], str)
        and isinstance(options, dict)
        and set(options) == _OPTIONS
        and all(type(option) is bool for option in options.values())
        and (value["suggested_process"] is None or isinstance(value["suggested_process"], str))
        and all(isinstance(value[key], list) and all(isinstance(item, str) for item in value[key])
                for key in ("preset_notes", "warnings"))
    )


def _parse_result(output: str) -> dict[str, Any]:
    if len(output) > _MAX_OUTPUT_CHARS:
        raise AdviceError("Pi returned invalid advice JSON")
    decoder = json.JSONDecoder()
    candidates = 0
    for index, character in enumerate(output):
        if character != "{":
            continue
        candidates += 1
        if candidates > _MAX_JSON_CANDIDATES:
            break
        try:
            value, _ = decoder.raw_decode(output, index)
        except (json.JSONDecodeError, RecursionError):
            continue
        if _valid_result(value):
            return value
    raise AdviceError("Pi returned invalid advice JSON")


def get_advice(context: dict[str, Any], timeout: float = 60) -> dict[str, Any]:
    """Return validated advice; the caller is responsible for filtering context."""
    prompt = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
    env = {key: os.environ[key] for key in ("PATH", "HOME", "PI_CODING_AGENT_DIR")
           if key in os.environ}
    command = [PI_BIN, "--print", "--no-session", "--no-tools", "--extension", PI_EXTENSION,
               "--system-prompt", _SYSTEM_PROMPT, prompt]
    if not _SEMAPHORE.acquire(timeout=timeout):
        raise AdviceError("Pi advice request timed out waiting for an available slot")
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, env=env,
                                check=False)
    except FileNotFoundError as exc:
        raise AdviceUnavailable("Pi executable is not available") from exc
    except subprocess.TimeoutExpired as exc:
        raise AdviceError("Pi advice request timed out") from exc
    except OSError as exc:
        raise AdviceError("Could not run Pi advice") from exc
    finally:
        _SEMAPHORE.release()
    if result.returncode:
        error = (result.stderr or result.stdout).lower()
        if any(phrase in error for phrase in ("no model", "no api key", "not authenticated", "not logged in")):
            raise AdviceUnavailable("Pi has no configured model or login")
        raise AdviceError("Pi advice request failed")
    return _parse_result(result.stdout)
