#!/usr/bin/env python3
"""print-portal — upload a model, slice it with OrcaSlicer, print it over Moonraker.

Slicing runs on the host serving this app; the printer only receives the finished gcode
through Moonraker's HTTP API, so slicing never competes with klippy for CPU.

Endpoints
    GET    /                     upload UI
    GET    /api/health           process readiness — never touches the printer
    GET    /api/printer          live printer snapshot of the selected printer
    GET    /api/printers         configured printers (masked keys) + selection
    POST   /api/printers         add a printer
    PATCH  /api/printers/{id}    change name/url/api_key/pairing (env: pairing only)
    DELETE /api/printers/{id}    remove a printer
    POST   /api/printers/{id}/select  make it the active printer
    POST   /api/printers/{id}/test    reachability probe (never raises)
    POST   /api/upload           multipart file (+ optional output_name) -> queues the slice
    GET    /api/jobs             job list
    GET    /api/jobs/{id}        job status + stats
    GET    /api/jobs/{id}/gcode  download the sliced gcode
    GET    /api/jobs/{id}/stl    the job's own STL, for preview before slice
    GET    /api/jobs/{id}/3mf    the job's own 3MF archive, for the local viewer
    POST   /api/jobs/{id}/print  upload the gcode to Moonraker and start it
    DELETE /api/jobs/{id}        remove job directory and its sliced output
    DELETE /api/jobs             remove every finished job (skips active ones)
    GET    /api/profile          active presets + labels + effective settings
    GET    /api/profiles         selectable presets per type (``?machine=<rel>`` filters
                                 the process list to that machine's compatible presets)
    POST   /api/profile/upload   import an .orca_printer bundle or a single preset
    POST   /api/profile/select   choose the active presets
    POST   /api/profile/options  set the basic slicing options (supports, brim, hide selectors)
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import functools
import json
import logging
import math
import os
import queue
import re
import shutil
import subprocess
import threading
import tempfile
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

import archives
import config
import fit
import just_slicer_profiles as js_prof
import mesh
import moonraker
import preview
import shot
import printers
import profiles as prof
import supportfins
import threemf
from gcode import inspect_gcode_layers, parse_gcode_stats, rebase_gcode_to_bed

# The env printer is optional here: printers normally live in printers.json. An unconfigured
# instance still boots so the UI can be used, and printer traffic fails closed per request.
log = logging.getLogger(__name__)
CONFIG = config.load_config(printer_seed_required=False)
APP_DIR = Path(__file__).resolve().parent
ALLOWED = {".stl", ".3mf", ".obj", ".zip"}
PROFILE_BUNDLE_MAX = prof.BUNDLE_MAX_BYTES
PROFILE_BUNDLE_SUFFIXES = (".orca_printer", ".json", ".zip")
JOB_ID_RE = re.compile(r"[0-9a-f]{12}")
_SHOT_LOCKS: dict[str, threading.Lock] = {}
ACTIVE_STATUSES = ("queued", "slicing")
# `awaiting_confirm` is deliberately absent from ACTIVE_STATUSES: a staged job can still be
# deleted, individually or by "delete finished", exactly like a finished one. prune() has
# its own list however, so a staged job is not garbage-collected while its preview dialog
# may still be open.
PRUNE_KEEP_STATUSES = ACTIVE_STATUSES + ("awaiting_confirm",)
OUTPUT_NAME_MAX = 60
OUTPUT_NAME_ALLOWED_RE = re.compile(r"[A-Za-z0-9 ._-]+")
OUTPUT_NAME_SEPARATORS = "output_name must be a plain file name without path separators"
WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL",
     *(f"COM{index}" for index in range(1, 10)),
     *(f"LPT{index}" for index in range(1, 10))})
NO_PRINTER = ("no printer configured: add one in Settings or set PRINTER_URL and "
              "MOONRAKER_API_KEY")

JOBS = CONFIG.jobs_dir
TMP_DIR = CONFIG.data_dir / "tmp"
SLICED = CONFIG.sliced_dir
JOBS.mkdir(parents=True, exist_ok=True)
CONFIG.home_dir.mkdir(parents=True, exist_ok=True)
TMP_DIR.mkdir(parents=True, exist_ok=True)
SLICED.mkdir(parents=True, exist_ok=True)

STORE = printers.load_printers(CONFIG.printers_file, CONFIG.secret_key_file)
SEED = (printers.SeededPrinter(id=printers.ENV_PRINTER_ID, name=CONFIG.env_printer_name,
                               url=CONFIG.env_printer_url, api_key=CONFIG.env_printer_api_key,
                               ui_url=CONFIG.printer_ui_url)
        if CONFIG.env_printer_api_key else None)
job_queue: "queue.Queue[str]" = queue.Queue()

# Serializes lifecycle decisions and metadata updates. Never held across printer HTTP or
# the slicer subprocess; bounded file operations may temporarily block other requests.
STAGE_LOCK = threading.RLock()
_PRINT_PINS: dict[str, int] = {}

# The derived process preset is shared state: `run_slice` writes it and launches the slicer
# with it, `regenerate_derived` rewrites it from the options. Held across that whole span so
# a concurrent option save cannot replace the file the running slicer is loading, which
# would silently slice with the live options instead of the job's snapshot.
DERIVED_LOCK = threading.RLock()


# ---------------------------------------------------------------- printers
# One resolution path for every printer-touching request: the store is reloaded and the
# client is rebuilt per call, so switching printers in Settings takes effect immediately.
def active_target() -> printers.PrintTarget | None:
    """The printer this request should use, or None when nothing is configured."""
    try:
        return STORE.active(SEED)
    except printers.PrinterStoreError as exc:
        raise HTTPException(409, str(exc)) from exc


def current_target() -> printers.PrintTarget:
    target = active_target()
    if target is None:
        raise HTTPException(503, NO_PRINTER)
    return target


def active_ui_url() -> str:
    """The embedded printer UI of the ACTIVE printer, with the env var as the fallback.

    The address belongs to a printer, not to the deployment: switching printers in Settings
    has to switch the page the **Printer** tab frames. ``PRINTER_UI_URL`` only fills in when
    the active printer has no ``ui_url`` of its own — the env-seeded printer cannot store
    one, and neither can a store that cannot be read.

    Never raises: ``GET /api/ui`` answers 200 even when the store is unusable, because that
    is exactly the state where the Printer tab must not claim no UI is configured.
    """
    try:
        target = STORE.active(SEED)
    except printers.PrinterStoreError:
        target = None
    return (target.ui_url if target is not None else "") or CONFIG.printer_ui_url


def current_client() -> moonraker.MoonrakerClient:
    """A fresh client for the selected printer — never cached across requests."""
    target = current_target()
    return moonraker.MoonrakerClient(target.url, target.api_key, CONFIG.moonraker_root)


def printer_call(callback, *args, **kwargs):
    """Run one store-backed operation, mapping its errors onto the documented HTTP codes.

    Used for endpoint bodies too, so a domain error raised under an endpoint (a read-only
    row, a missing printer) gets the same status code as the same error raised by a store
    call: one condition, one code.
    """
    try:
        return callback(*args, **kwargs)
    except printers.PrinterNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except printers.PrinterReadOnly as exc:
        raise HTTPException(409, str(exc)) from exc
    except printers.PrinterError as exc:
        raise HTTPException(400, str(exc)) from exc
    except printers.PrinterStoreError as exc:
        raise HTTPException(409, str(exc)) from exc


def printer_view(printer_id: str) -> dict:
    """One PrinterView, taken from the same list GET /api/printers returns."""
    for view in STORE.views(SEED):
        if view["id"] == printer_id:
            return view
    raise HTTPException(404, f"printer {printer_id!r} not found")


def require_env_printer(printer_id: str) -> None:
    """The env id only exists while an env seed is configured.

    Without the seed there is no ``env`` row, so selecting it or pairing it would address
    a printer that resolves to nothing at all.
    """
    if printer_id == printers.ENV_PRINTER_ID and SEED is None:
        raise printers.PrinterNotFound(f"printer {printer_id!r} not found")


def select_printer(printer_id: str) -> None:
    """Persist the selection."""
    require_env_printer(printer_id)
    STORE.select(printer_id)


def printer_target(printer_id: str) -> printers.PrintTarget:
    """Resolve one printer by id (env seed included) for the test-connection endpoint."""
    if printer_id == printers.ENV_PRINTER_ID and SEED is not None:
        return printers.PrintTarget(id=SEED.id, name=SEED.name, url=SEED.url,
                                    api_key=SEED.api_key, source="env", ui_url=SEED.ui_url)
    stored = printer_call(STORE.get, printer_id)
    return printers.PrintTarget(id=stored.id, name=stored.name, url=stored.url,
                                api_key=printer_call(STORE.api_key, stored), source="store",
                                ui_url=stored.ui_url)


# ---------------------------------------------------------------- active presets
def relative_to_datadir(path: Path) -> str:
    """Preset paths are persisted relative to the datadir; keep absolutes for foreign files."""
    try:
        return str(path.relative_to(CONFIG.orca_datadir))
    except ValueError:
        return str(path)


def _preset_path(rel: object) -> Path | None:
    """The datadir file a relative preset path names, or None when it is not one."""
    if not isinstance(rel, str) or not rel:
        return None
    datadir = CONFIG.orca_datadir.resolve()
    try:
        target = (datadir / rel).resolve()
    except OSError:
        return None
    if not target.is_relative_to(datadir) or not target.is_file():
        return None
    return target


def _preset_type(path: Path) -> str | None:
    """The `type` a preset file declares, or None when it is unreadable or undeclared."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data.get("type") if isinstance(data, dict) else None


def _profile_rel(kind: str, rel: object) -> str | None:
    """A validated datadir-relative preset path, or None for "inherit the global profile".

    Shared by `/api/profile/select` and the printer pairing: the file has to exist inside
    the datadir *and* be a preset of the slot's own kind, so a bad value is a 400 here
    instead of a slicer failure (or a path outside the datadir) at slice time. Only the
    location and the declared type are checked; what a preset may contain is
    `app/printers.py`'s business.
    """
    if rel is None or rel == "":
        return None
    target = _preset_path(rel)
    if not isinstance(rel, str) or target is None or _preset_type(target) != kind:
        raise HTTPException(400, f"{kind}: '{rel}' is not a preset inside the datadir")
    try:
        prof.effective_preset(target, kind, CONFIG.orca_datadir)
    except prof.ProfileError as exc:
        raise HTTPException(400, f"{kind}: {exc}; import the correct parent preset") from exc
    return rel


def _preset_row(kind: str, rel: object) -> dict | None:
    """The summarised row of one datadir preset, or None when the path is not one."""
    target = _preset_path(rel)
    return prof.summarise(target, kind, CONFIG.orca_datadir) if target is not None else None


def _permits(machine: dict, process: dict | None) -> bool:
    """Whether ``process`` may be sliced with ``machine`` — the preset picker's own rule.

    A process that is missing or unreadable counts as not permitted, so the caller falls
    back rather than persisting a pairing the slicer refuses with `-17` — its process↔machine
    compatibility check ("The selected printer is not compatible with the process preset").
    An unreadable preset reaches this function as the error row `summarise` returns — no
    ``rel`` to persist and, with no ``compatible_printers`` either, a machine filter would
    call it universal — so the shape is checked before the compatibility rule.
    """
    if not isinstance(process, dict) or "rel" not in process:
        return False
    return bool(prof.filter_process_by_machine([process], machine))


def _paired_process(machine: dict | None, process: dict | None,
                    current_rel: object) -> dict | None:
    """The process to persist next to ``machine``: the 3MF's own, else the current one.

    ``None`` means no process this machine permits, which is the caller's cue to leave the
    stored pairing alone instead of writing a combination the slicer refuses.
    """
    if not isinstance(machine, dict):
        return None
    for candidate in (process, _preset_row("process", current_rel)):
        if _permits(machine, candidate):
            return candidate
    return None


def _reject_unpermitted_pair(chosen: dict[str, str], merged: dict[str, str], *,
                             status: int = 400) -> None:
    """Refuse a selection whose machine/process pair the datadir says the slicer refuses.

    The pair checked is the one ``merged`` is about to hold, not just the slots the body
    names: a machine-only select drags the stored process along and a process-only select
    lands under the stored machine, and either can store a combination the slicer answers
    with ``-17``, its process↔machine compatibility check.

    A filament-only pick is never refused, and a machine row that is missing or unreadable
    is a broken datadir — `GET /api/profile` reports it — rather than a selection error.
    The guard runs before anything is written, so a refusal leaves ``profile.json``, the
    stored pairing and the derived preset exactly as they were.

    :raises HTTPException: ``status`` (400 by default, 409 from the printer endpoints)
        when ``merged``'s machine/process pair is not permitted.
    """
    if "machine" not in chosen and "process" not in chosen:
        return
    machine_row = _preset_row("machine", merged.get("machine"))
    if not isinstance(machine_row, dict) or machine_row.get("error") == "unreadable":
        return
    if machine_row.get("error"):
        raise HTTPException(status, f"machine: {machine_row['error']}")
    if _permits(machine_row, _preset_row("process", merged.get("process"))):
        return
    raise HTTPException(status, f"process '{merged.get('process')}' is not permitted by "
                                f"machine '{merged.get('machine')}'")


def pairing_from_body(raw: object) -> dict[str, str | None]:
    """The ``{slot: rel}`` pairing in a request body, checked against the datadir.

    Every slot is returned, ``None`` meaning "inherit"; a slot the body leaves out is
    cleared, because a pairing is a complete statement about the printer, not a patch.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise HTTPException(400, printers.PROFILES_SHAPE_ERROR)
    return {slot: _profile_rel(slot, raw.get(slot)) for slot in printers.PROFILE_SLOTS}


def read_profile_document() -> dict:
    """The stored profile document; a missing, unreadable or non-object file reads as {}."""
    try:
        stored = json.loads(CONFIG.profile_file.read_text())
    except (OSError, ValueError):
        return {}
    return stored if isinstance(stored, dict) else {}


PRESET_KINDS = ("machine", "process", "filament")


def partial_selection() -> dict[str, Path]:
    """The presets this datadir can load right now; any of the three kinds may be absent.

    The machine comes from profiles.machine_slot() because that resolves on any datadir
    (MACHINE_SLOT env -> datadir default -> first instantiated machine). `process` and
    `filament` fall back to `DEFAULT_PROFILE` — the stock preset names — but only while the
    datadir still ships those files: a fresh install ships none, so no phantom path can be
    selected, while an upgraded datadir that still carries stock presets keeps the selection
    it had before an import.

    An unusable `MACHINE_SLOT` override degrades the selection instead of raising: a stale
    value (the old `.env.example` example named a preset the seed no longer ships) must not
    turn a read into a 500, so the machine kind is simply dropped. Actions still surface it
    as the usual 409 `no_printer_profile`, because the machine is what they need.

    The stored document wins over both, because it is what the operator picked: a stored
    machine is honoured while its file exists (a deleted one is not a selection), and a
    stored process/filament is honoured verbatim even when the file is gone, so
    `GET /api/profile` keeps reporting the preset that went missing instead of dropping it.
    """
    datadir = CONFIG.orca_datadir
    chosen = dict(prof.DEFAULT_PROFILE)
    try:
        slot = prof.machine_slot(datadir, CONFIG.machine_slot)
    except prof.ProfileError:
        # a bad override is operator configuration, not an empty datadir: never a 500 here
        slot = None
    if slot is None:
        # no machine resolved at all, so the stock name cannot stand in for one either
        chosen.pop("machine", None)
    else:
        chosen["machine"] = relative_to_datadir(slot)
    for kind in ("process", "filament"):
        if not (datadir / chosen[kind]).is_file():
            chosen.pop(kind)
    stored = read_profile_document()
    for kind in PRESET_KINDS:
        value = stored.get(kind)
        if kind in stored and value is None:
            chosen.pop(kind, None)
            continue
        if not isinstance(value, str) or not value:
            continue
        if kind == "machine" and not (datadir / value).is_file():
            continue
        chosen[kind] = value
    return {kind: datadir / rel for kind, rel in chosen.items()}


def missing_kinds(paths: dict[str, Path]) -> list[str]:
    """The preset kinds a selection does not have, in the order the UI shows them."""
    return [kind for kind in PRESET_KINDS if kind not in paths]


def active_paths() -> dict[str, Path]:
    """The three presets the slicer loads — the selection every action and `run_slice` needs.

    :raises profiles.ProfileError: the selection is incomplete; the message is the
        `", "`-joined kinds that are missing, so a caller can say which one to import.
    """
    paths = partial_selection()
    missing = missing_kinds(paths)
    if missing:
        raise prof.ProfileError(", ".join(missing))
    return paths


NO_PRINTER_HINT = ("upload an .orca_printer bundle exported from OrcaSlicer "
                   "(File \u2192 Export \u2192 Export Preset Bundle, tick Printer, Process "
                   "and Filament)")

# what one missing kind is called in `detail.detail`; the machine keeps `NO_MACHINE_MESSAGE`
MISSING_DETAIL = {"machine": prof.NO_MACHINE_MESSAGE,
                  "process": "no process preset imported yet",
                  "filament": "no filament preset imported yet"}


def no_printer_profile(missing: list[str] | None = None) -> HTTPException:
    """The 409 every preset-dependent **action** answers when the selection is incomplete.

    `detail.error` is the machine-readable half and stays a single code (the UI branches on
    it); `detail.missing` names the kinds, so an operator who imported a Printer-only bundle
    is told which preset is still needed. One body for every action, one UI case.
    Reads never get it: `api_profile` answers 200 with a partial selection.
    """
    kinds = list(missing or ["machine"])
    # a missing machine is the whole story — there is nothing to select a process from yet
    detail = (prof.NO_MACHINE_MESSAGE if "machine" in kinds
              else ", ".join(MISSING_DETAIL[kind] for kind in kinds))
    return HTTPException(409, {
        "error": "no_printer_profile",
        "detail": detail,
        "missing": kinds,
        "hint": NO_PRINTER_HINT,
    })


def require_machine() -> dict[str, Path]:
    """`partial_selection()`, or the 409 — the machine every preset-dependent action needs.

    Only the machine is required: an action that pairs a printer or switches a slot names the
    presets it wants itself, so a missing process or filament must not refuse it. The actions
    that would *slice* need the whole selection instead (`require_selection`).

    :raises HTTPException: 409, never a 500, when no machine resolves.
    """
    paths = partial_selection()
    if "machine" not in paths:
        raise no_printer_profile(["machine"])
    return paths


def require_selection() -> dict[str, Path]:
    """`active_paths()`, or the 409 above — what an action that would slice needs.

    `api_upload` only: a partial selection must not reach `profile_snapshot`, which stamps the
    job with the three presets the slicer is about to load.

    :raises HTTPException: 409, never a 500, when the selection is missing a preset.
    """
    try:
        return active_paths()
    except prof.ProfileError as exc:
        # the kinds themselves, not the exception text, are what the 409 names
        raise no_printer_profile(missing_kinds(partial_selection())) from exc


def profile_labels() -> dict:
    """The extra (non-preset) keys stored next to the selection, e.g. machine_label."""
    return {k: v for k, v in read_profile_document().items() if k not in prof.DEFAULT_PROFILE}


def profile_options() -> dict[str, bool]:
    """The basic slicing options, always fully populated (defaults applied)."""
    return prof.read_options(read_profile_document())


def write_profile_file(data: dict) -> None:
    prof.write_json_atomic(CONFIG.profile_file, data)


def resolve_pairing(profiles: object) -> dict | None:
    """The profile document a pairing resolves to, refused if the datadir forbids the pair.

    ``None`` means "inherit": the pairing names no slot, so ``profile.json`` is left alone.
    Returns the document *ready to write*, so every caller can refuse (409
    ``_reject_unpermitted_pair``) before it persists anything — the row, the env pairing or
    the file itself.

    :raises HTTPException: 409 when the merged machine/process pair is not permitted.
    """
    if not isinstance(profiles, dict):
        return None
    chosen = {slot: profiles.get(slot) for slot in printers.PROFILE_SLOTS
              if isinstance(profiles.get(slot), str) and profiles.get(slot)}
    if not chosen:
        return None
    merged = {k: relative_to_datadir(v) for k, v in require_machine().items()}
    merged.update(profile_labels())
    merged.update(chosen)
    _reject_unpermitted_pair(chosen, merged, status=409)
    machine = _preset_path(chosen.get("machine"))
    if machine is not None:
        merged["machine_label"] = prof.summarise(machine, "machine", CONFIG.orca_datadir)["name"]
    return merged


def apply_pairing(view: dict) -> dict | None:
    """Copy one printer's pairing onto the global profile selection.

    A printer without a pairing inherits whatever profile.json already holds, so the file
    is left untouched — byte-identical — rather than rewritten with the values it happens
    to have. That keeps "this printer's own presets" and "the global selection" two
    distinct states the operator can switch between. The pair is resolved (and refused) by
    ``resolve_pairing``, the rule the printer routes also use before they persist a row.
    """
    with DERIVED_LOCK:
        merged = resolve_pairing(view.get("profiles"))
        if merged is None:
            return None
        write_profile_file(merged)
    return merged


def apply_pairing_to_active(printer_id: str) -> None:
    """Re-apply an edited pairing when it belongs to the printer requests already use.

    Selecting a printer copies its pairing onto ``profile.json``; editing that printer's
    pairing in place has to reach the same file, or the saved setting and the presets the
    slicer loads drift apart. Any other printer keeps the global selection untouched.

    Never fails the caller for a write that landed: every caller has already persisted the
    row, so an error here would answer 409/500 and a retry would duplicate it. Exactly two
    states are absorbed — a stored key that no longer decrypts with this ``secret.key``
    (``STORE.active`` raises ``PrinterStoreError``) and a read-only datadir
    (``write_profile_file`` raises ``OSError``). The pairing is stored either way, and the
    next select of that printer applies it; the select path calls ``apply_pairing`` itself
    and keeps raising.

    ``printer_view``'s 404 (an empty or corrupt row set) and ``ProfileError`` (a machine
    slot this datadir cannot resolve) stay reachable: they also fail `GET /api/profile`,
    so hiding them here would make a broken deployment look healthy.
    """
    try:
        target = STORE.active(SEED)
    except printers.PrinterStoreError:
        return
    if target is not None and target.id == printer_id:
        try:
            apply_pairing(printer_view(printer_id))
        except OSError:
            return


def write_pairing_back(chosen: dict[str, str]) -> None:
    """Record a dashboard selection on the printer it now applies to.

    The pairing belongs to the printer, so a selection made on the dashboard has to reach
    the selected printer or the two views of "the active profile" drift apart: the stored
    pairing would keep saying one thing while ``profile.json`` says another, and the next
    save of that printer's pairing would revert the selection just made. Only the slots
    that were chosen are touched. The env seed has no printer record, so its pairing is
    merged into ``env_profiles`` — the one field of that row the operator owns.
    """
    slots = {slot: chosen[slot] for slot in printers.PROFILE_SLOTS if chosen.get(slot)}
    if not slots:
        return
    try:
        target = STORE.active(SEED)
        if target is None:
            return
        if target.source == "env":
            STORE.merge_env_pairing(slots)
            return
        stored = STORE.get(target.id)
        pairing = {slot: (stored.profiles or {}).get(slot)
                   for slot in printers.PROFILE_SLOTS}
        pairing.update(slots)
        STORE.update(target.id, profiles=pairing)
    except (printers.PrinterError, printers.PrinterStoreError, OSError):
        # A selection that cannot be written back must still succeed: the store is
        # best-effort here, and on some deployments printers.json is not writable even
        # while profile.json is (that write already happened).
        return


def regenerate_derived(document: dict) -> None:
    """Refresh the options-carrying process preset; never fails the request.

    Saving options is a UI action that has to succeed even when the selected process
    preset was deleted or the datadir is read-only: the stale preset then shows up as
    ``derived.stale`` on `GET /api/profile`, which is diagnosable, instead of a 500.

    Takes `DERIVED_LOCK` so it cannot rewrite the shared preset between `run_slice`
    writing it and the slicer reading it; both endpoints here are plain `def`, so the
    wait happens on the request's thread-pool thread, not on the event loop.
    """
    try:
        with DERIVED_LOCK:
            paths = active_paths()
            prof.write_derived_process(paths["process"], CONFIG.orca_datadir,
                                       prof.read_options(document))
    except Exception:  # noqa: BLE001 - best effort, reported through /api/profile
        pass


def profile_snapshot() -> dict:
    """The profile a job is queued with, frozen into job.json.

    Uploading a 3MF switches the global selection, so a queued job has to carry its own
    copy of the presets and options; otherwise it would be sliced with whatever was
    uploaded after it.
    """
    with DERIVED_LOCK:
        snapshot = {k: relative_to_datadir(v) for k, v in active_paths().items()}
        snapshot["options"] = profile_options()
        return snapshot


# ---------------------------------------------------------------- job storage
def job_dir(jid: str) -> Path:
    """Resolve a job directory. Only the 12-hex ids this app generates are accepted.

    The id arrives from the URL, so validating its shape here is what keeps `..` and
    friends from resolving outside JOBS before any caller can remove or read anything.
    """
    if not JOB_ID_RE.fullmatch(jid):
        raise HTTPException(404, "job not found")
    d = JOBS / jid
    if not d.is_dir():
        raise HTTPException(404, "job not found")
    return d


def read_job(jid: str) -> dict:
    try:
        return json.loads((job_dir(jid) / "job.json").read_text())
    except (OSError, ValueError):
        raise HTTPException(404, "job not found") from None


def write_job(jid: str, **fields) -> dict:
    """Merge ``fields`` into job.json through a sibling temp file + os.replace.

    A reader (the UI, `/api/jobs`) therefore sees either the old or the new file, never a
    half-written one.
    """
    with STAGE_LOCK:
        meta = job_dir(jid) / "job.json"
        try:
            data = json.loads(meta.read_text())
        except (OSError, ValueError):
            data = {"id": jid}
        data.update(fields)
        data["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        tmp = meta.with_name(meta.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        os.replace(tmp, meta)
        return data


# ---------------------------------------------------------------- slicer
def job_output_name(job: dict) -> str:
    """The gcode stem for a job: its output_name, else the upload stem for older jobs."""
    return job.get("output_name") or Path(job.get("filename") or "").stem or "model"


def gcode_path(jid: str, job: dict) -> Path | None:
    """SLICED/<jid>/<basename> when present, else the legacy JOBS/<jid>/out/<basename>.

    ``Path(name).name`` keeps a corrupted or hand-edited job.json from resolving outside
    the two directories this app owns.
    """
    name = Path(job.get("gcode") or "").name
    if not name:
        return None
    for candidate in (SLICED / jid / name, JOBS / jid / "out" / name):
        if candidate.is_file():
            return candidate
    return None


def job_stl_path(jid: str, job: dict) -> Path:
    """The job's own STL inside its upload directory.

    A missing, unreadable, or non-STL file is "this job has no STL". Sliced gcode is
    never returned, including a gcode file renamed to end in ``.stl``.
    """
    upload = job_dir(jid) / "upload"
    if upload.is_symlink() or not upload.is_dir():
        raise HTTPException(409, "this job has no STL")
    try:
        upload_root = upload.resolve()
    except OSError as exc:
        raise HTTPException(409, "this job has no STL") from exc
    gcode = gcode_path(jid, job)
    blocked = None
    if gcode is not None:
        try:
            blocked = gcode.resolve()
        except OSError:
            blocked = None

    def usable(path: Path) -> Path | None:
        try:
            if path.is_symlink() or not path.is_file() or path.suffix.lower() != ".stl":
                return None
            resolved = path.resolve()
            if resolved.parent != upload_root or resolved == blocked:
                return None
        except OSError:
            return None
        try:
            preview.read_scene(resolved)
        except (preview.PreviewError, OSError):
            return None
        return resolved

    names: list[str] = []
    for raw in (job.get("filename"), job.get("original")):
        name = Path(str(raw or "")).name
        if name and name not in names:
            names.append(name)
    for name in names:
        found = usable(upload / name)
        if found is not None:
            return found
    if any(name.lower().endswith(".stl") for name in names):
        raise HTTPException(409, "this job has no STL")
    matches: list[Path] = []
    try:
        children = list(upload.iterdir())
    except OSError as exc:
        raise HTTPException(409, "this job has no STL") from exc
    for child in children:
        found = usable(child)
        if found is not None and found not in matches:
            matches.append(found)
    if len(matches) == 1:
        return matches[0]
    raise HTTPException(409, "this job has no STL")


def job_3mf_path(jid: str, job: dict) -> Path:
    """The job's own 3MF archive inside its upload directory.

    The current filename wins over the original upload. A current name ending in ``.3mf``
    that is missing or unusable fails closed instead of showing stale original geometry;
    the original is only consulted when the current model is not a 3MF at all.
    """
    upload = job_dir(jid) / "upload"
    if upload.is_symlink() or not upload.is_dir():
        raise HTTPException(409, "this job has no 3MF model")
    try:
        upload_root = upload.resolve()
    except OSError as exc:
        raise HTTPException(409, "this job has no 3MF model") from exc
    gcode = gcode_path(jid, job)
    blocked = None
    if gcode is not None:
        try:
            blocked = gcode.resolve()
        except OSError:
            blocked = None

    def usable(path: Path) -> Path | None:
        try:
            if path.is_symlink() or not path.is_file() or path.suffix.lower() != ".3mf":
                return None
            resolved = path.resolve()
            if resolved.parent != upload_root or resolved == blocked:
                return None
        except OSError:
            return None
        return resolved

    for raw in (job.get("filename"), job.get("original")):
        if not raw:
            continue
        try:
            name = Path(str(raw)).name
        except ValueError as exc:
            raise HTTPException(409, "this job has no 3MF model") from exc
        if Path(name).suffix.lower() != ".3mf":
            continue
        found = usable(upload / name)
        if found is None:
            raise HTTPException(409, "this job has no 3MF model")
        return found
    raise HTTPException(409, "this job has no 3MF model")


def inline_disposition(name: str) -> str:
    """A header-safe inline filename; job.json is operator-editable, headers are not."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).name).strip("._-") or "model"
    if not safe.lower().endswith(".3mf"):
        safe += ".3mf"
    return f'inline; filename="{safe}"'


def slice_profile(job: dict) -> tuple[dict[str, Path], dict[str, bool]]:
    """The presets and options to slice with: the job's snapshot, else the live profile.

    A snapshot is only trusted when all three presets still resolve inside the datadir.
    Missing or invalid members fail closed; only legacy jobs without a snapshot use
    the current selection.
    """
    if "pinned_presets" in job:
        manifest = job.get("pinned_presets")
        if not isinstance(manifest, dict) or manifest.get("version") != 1:
            raise prof.ProfileError("pinned presets are not available")
        pinned = job_dir(job["id"]) / "pinned"
        if pinned.is_symlink() or not pinned.is_dir():
            raise prof.ProfileError("pinned presets are not available")
        paths = {}
        for kind in ("machine", "process", "filament"):
            path = pinned / f"{kind}.json"
            try:
                if path.is_symlink() or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != manifest["sha256"][kind]:
                    raise ValueError("hash mismatch")
            except (OSError, KeyError, TypeError, ValueError) as exc:
                raise prof.ProfileError(f"pinned {kind} is unavailable or changed") from exc
            paths[kind] = path
        return paths, prof.read_options({"options": manifest.get("options")})
    raise prof.ProfileError("job has no pinned presets; re-upload or reconfirm it")


# ---------------------------------------------------------------- slicer
def run_slice(jid: str) -> None:
    job = read_job(jid)
    d = job_dir(jid)
    # the 3MF pipeline may queue a rewritten copy; ``Path(...).name`` keeps a corrupted
    # job.json from resolving outside the job's own upload dir
    src = d / "upload" / Path(job.get("slicer_input") or job["filename"]).name
    out = d / "out"
    if out.exists():
        shutil.rmtree(out)
    out.mkdir()

    write_job(jid, status="slicing", error=None, started=time.time())
    try:
        with tempfile.TemporaryDirectory(prefix="effective-presets-", dir=TMP_DIR) as tmp:
            effective = {}
            with DERIVED_LOCK:
                paths, options = slice_profile(job)
                for kind in ("machine", "process", "filament"):
                    if "pinned_presets" in job:
                        # Validate exactly the bytes we copy, not an earlier read of the pin.
                        raw = paths[kind].read_bytes()
                        if hashlib.sha256(raw).hexdigest() != job["pinned_presets"]["sha256"][kind]:
                            raise prof.ProfileError(f"pinned {kind} is unavailable or changed")
                        data = json.loads(raw)
                        if not isinstance(data, dict) or data.get("inherits"):
                            raise prof.ProfileError(f"pinned {kind} is not fully resolved; re-upload or reconfirm the job")
                    effective[kind] = Path(tmp) / f"{kind}.json"
                    prof.write_json_atomic(effective[kind], data)
            _run_slice_effective(jid, job, d, src, out, effective, options)
    except (prof.ProfileError, OSError, ValueError) as exc:
        write_job(jid, status="failed", error=f"profile: {type(exc).__name__}: {exc}")


# Last-resort fallback speeds used ONLY when neither a process preset nor
# printer motion limits (Klipper snapshot max_velocity) are available.
_JUST_SLICER_FALLBACK_SPEEDS = {
    "speed_outer_wall": 40.0,
    "speed_inner_wall": 60.0,
    "speed_infill": 80.0,
    "speed_top": 30.0,
    "speed_travel": 150.0,
    "speed_first_layer": 20.0,
    "speed_bridge": 25.0,
    "speed_support": 60.0,
    "speed_ironing": 15.0,
}

# Proportional speed ratios derived from printer max_velocity when no process
# preset specifies speeds.
_JUST_SLICER_VELOCITY_RATIOS = {
    "speed_travel": (1.0, None),
    "speed_infill": (0.8, None),
    "speed_inner_wall": (0.7, None),
    "speed_support": (0.6, None),
    "speed_outer_wall": (0.5, None),
    "speed_top": (0.35, None),
    "speed_bridge": (0.3, None),
    "speed_first_layer": (0.25, 30.0),
    "speed_ironing": (0.15, 20.0),
}

_JUST_SLICER_ACCEL_KEYS = (
    "accel_default",
    "accel_outer_wall",
    "accel_inner_wall",
    "accel_infill",
    "accel_top",
    "accel_travel",
    "accel_first_layer",
)


SLICER_BACKENDS = ("orca", "just-slicer")


def _normalise_slicer_backend(raw: object, *, allow_none: bool = True) -> str | None:
    if raw is None:
        return None if allow_none else CONFIG.slicer_backend
    val = str(raw).strip().lower()
    if not val:
        return None if allow_none else CONFIG.slicer_backend
    if val not in SLICER_BACKENDS:
        raise HTTPException(
            400, f"slicer_backend must be 'orca' or 'just-slicer' (got {raw!r})"
        )
    return val


def default_slicer_backend() -> str:
    """Default slicer from profile.json if set, else CONFIG.slicer_backend."""
    try:
        stored = read_profile_document().get("slicer_backend")
    except Exception:
        stored = None
    if isinstance(stored, str) and stored.strip().lower() in SLICER_BACKENDS:
        return stored.strip().lower()
    return CONFIG.slicer_backend


def active_slicer_backend(job: dict | None = None) -> str:
    """Resolve effective slicer for a job: per-job override -> Settings -> env default."""
    if isinstance(job, dict):
        override = job.get("slicer_backend")
        if isinstance(override, str) and override.strip().lower() in SLICER_BACKENDS:
            return override.strip().lower()
    return default_slicer_backend()


def _first_number(value: object) -> float | None:
    if isinstance(value, (list, tuple)):
        if not value:
            return None
        value = value[0]
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(str(value).strip().rstrip("%").strip())
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def extract_just_slicer_filament(preset: dict | None) -> dict:
    """Map an Orca filament preset dict onto ``just-slicer`` profile filament keys."""
    if not isinstance(preset, dict):
        return {}
    out: dict = {}
    float_map = (
        ("nozzle_temperature", "nozzle_temp"),
        ("nozzle_temperature_initial_layer", "nozzle_temp_first_layer"),
        ("hot_plate_temp", "bed_temp"),
        ("hot_plate_temp_initial_layer", "bed_temp_first_layer"),
        ("filament_density", "filament_density"),
        ("filament_flow_ratio", "flow_ratio"),
        ("filament_diameter", "filament_diameter"),
        ("fan_min_speed", "fan_min"),
        ("fan_max_speed", "fan_max"),
        ("pressure_advance", "pressure_advance"),
    )
    for src_key, dst_key in float_map:
        num = _first_number(preset.get(src_key))
        if num is not None and (num >= 0.0 if dst_key.startswith("fan_") or dst_key == "pressure_advance" else num > 0.0):
            out[dst_key] = num
    fan_off = _first_number(preset.get("close_fan_the_first_x_layers"))
    if fan_off is not None and fan_off >= 0:
        out["fan_disable_first_layers"] = int(round(fan_off))
    return out


def _first_raw(value: object) -> object:
    if isinstance(value, (list, tuple)):
        return value[0] if value else None
    return value


def _first_bool(value: object) -> bool | None:
    raw = _first_raw(value)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return raw != 0
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text in ("1", "true", "yes"):
            return True
        if text in ("0", "false", "no"):
            return False
    return None


def _first_fraction(value: object) -> float | None:
    raw = _first_raw(value)
    if isinstance(raw, bool) or raw is None:
        return None
    text = str(raw).strip()
    is_pct = text.endswith("%")
    num = _first_number(raw)
    if num is None:
        return None
    frac = num / 100.0 if (is_pct or num > 1.0) else num
    return max(0.0, min(1.0, frac))


def extract_just_slicer_process(preset: dict | None) -> dict:
    """Map an Orca process preset dict onto ``just-slicer`` profile keys."""
    if not isinstance(preset, dict):
        return {}
    out: dict = {}

    pos_floats = (
        ("layer_height", "layer_height"),
        ("initial_layer_print_height", "first_layer_height"),
        ("line_width", "line_width"),
        ("outer_wall_line_width", "outer_wall_line_width"),
        ("support_threshold_angle", "support_threshold_angle"),
        ("support_line_width", "support_line_width"),
        ("bridge_flow", "bridge_flow"),
        # Speeds (mm/s)
        ("outer_wall_speed", "speed_outer_wall"),
        ("inner_wall_speed", "speed_inner_wall"),
        ("sparse_infill_speed", "speed_infill"),
        ("top_surface_speed", "speed_top"),
        ("travel_speed", "speed_travel"),
        ("initial_layer_speed", "speed_first_layer"),
        ("bridge_speed", "speed_bridge"),
        ("support_speed", "speed_support"),
        ("ironing_speed", "speed_ironing"),
        # Accelerations (mm/s^2)
        ("default_acceleration", "accel_default"),
        ("outer_wall_acceleration", "accel_outer_wall"),
        ("inner_wall_acceleration", "accel_inner_wall"),
        ("sparse_infill_acceleration", "accel_infill"),
        ("top_surface_acceleration", "accel_top"),
        ("travel_acceleration", "accel_travel"),
        ("initial_layer_acceleration", "accel_first_layer"),
    )
    for src_key, dst_key in pos_floats:
        num = _first_number(preset.get(src_key))
        if num is not None and num > 0.0:
            out[dst_key] = num

    nonneg_floats = (
        ("top_shell_thickness", "top_shell_thickness"),
        ("bottom_shell_thickness", "bottom_shell_thickness"),
        ("support_top_z_distance", "support_top_z_distance"),
        ("brim_width", "brim_width"),
        ("skirt_distance", "skirt_distance"),
        ("elefant_foot_compensation", "elephant_foot_compensation"),
        ("elephant_foot_compensation", "elephant_foot_compensation"),
        ("infill_direction", "infill_angle"),
    )
    for src_key, dst_key in nonneg_floats:
        num = _first_number(preset.get(src_key))
        if num is not None and num >= 0.0:
            out[dst_key] = num

    int_map = (
        ("wall_loops", "wall_loops", 1),
        ("top_shell_layers", "top_shell_layers", 0),
        ("bottom_shell_layers", "bottom_shell_layers", 0),
        ("support_interface_top_layers", "support_interface_layers", 0),
        ("skirt_loops", "skirt_loops", 0),
        ("skirt_height", "skirt_height_layers", 0),
    )
    for src_key, dst_key, minimum in int_map:
        num = _first_number(preset.get(src_key))
        if num is not None:
            out[dst_key] = max(minimum, int(round(num)))

    raw_density = preset.get("sparse_infill_density")
    if raw_density is None:
        raw_density = preset.get("infill_density")
    density = _first_fraction(raw_density)
    if density is not None:
        out["infill_density"] = density

    raw_pat = _first_raw(preset.get("sparse_infill_pattern") or preset.get("infill_pattern"))
    if isinstance(raw_pat, str) and raw_pat.strip():
        pat_key = raw_pat.strip().lower().replace(" ", "").replace("-", "").replace("_", "")
        mapped = threemf._INFILL_PATTERN_MAP.get(pat_key)
        if mapped:
            out["infill_pattern"] = mapped

    raw_overlap = _first_raw(preset.get("infill_wall_overlap"))
    if raw_overlap is not None and not isinstance(raw_overlap, bool):
        text = str(raw_overlap).strip()
        num = _first_number(raw_overlap)
        if num is not None and num >= 0.0:
            if text.endswith("%"):
                lw = out.get("line_width", 0.45)
                out["infill_wall_overlap"] = round(lw * (num / 100.0), 4)
            else:
                out["infill_wall_overlap"] = num

    raw_seam = _first_raw(preset.get("seam_position"))
    if isinstance(raw_seam, str):
        seam = raw_seam.strip().lower()
        if seam in ("aligned", "back", "random", "nearest"):
            out["seam_position"] = seam

    for src_key, dst_key in (
        ("enable_support", "enable_support"),
        ("spiral_mode", "spiral_vase"),
    ):
        flag = _first_bool(preset.get(src_key))
        if flag is not None:
            out[dst_key] = flag

    return out


def active_just_slicer_profile_id() -> str | None:
    """Active just-slicer profile id from profile.json, or None when unset/missing."""
    try:
        stored = read_profile_document().get("just_slicer_profile")
    except Exception:
        return None
    if not isinstance(stored, str) or not stored.strip():
        return None
    pid = stored.strip()
    try:
        js_prof.get_profile(CONFIG.data_dir, pid)
    except js_prof.JustSlicerProfileError:
        return None
    return pid


def build_just_slicer_profile(
    snapshot: dict | None,
    options: dict | None,
    bed_size: tuple[float, float],
    threemf_settings: dict | None = None,
    filament_settings: dict | None = None,
    process_settings: dict | None = None,
    just_slicer_profile: dict | None = None,
) -> dict:
    """Build a ``just-slicer`` JSON profile from selected just-slicer profile (or fallback Orca presets),
    Klipper snapshot limits, 3MF print settings, and explicit job options.

    Precedence:
    - When ``just_slicer_profile`` is provided, it supplies all slicer settings (pinned Orca
      process/filament presets are NOT used).
    - When ``just_slicer_profile`` is ``None``, falls back to pinned Orca process + filament presets.
    - Printer geometry/limits from the active printer's Moonraker Klipper snapshot (bed_x, bed_y,
      max_height, nozzle_diameter, filament_diameter, pressure_advance, retraction, lifecycle macros)
      override/cap speeds (max_velocity) and accelerations (max_accel).
    - Explicit job options (supports, brim, layer_height, infill_density, wall_loops, support_fins)
      apply last.
    """
    snap = snapshot if isinstance(snapshot, dict) else {}
    opts = options if isinstance(options, dict) else {}
    tmf = threemf_settings if isinstance(threemf_settings, dict) else {}
    fil = filament_settings if isinstance(filament_settings, dict) else {}
    proc = process_settings if isinstance(process_settings, dict) else {}
    js_selected = just_slicer_profile if isinstance(just_slicer_profile, dict) and just_slicer_profile else None

    if js_selected is not None:
        profile: dict = {
            k: js_selected[k]
            for k in js_prof.PROFILE_KEYS
            if k in js_selected and js_selected[k] is not None
        }
        profile.setdefault("flavor", "klipper")
        profile["bed_x"] = float(snap.get("bed_x") or profile.get("bed_x") or bed_size[0])
        profile["bed_y"] = float(snap.get("bed_y") or profile.get("bed_y") or bed_size[1])
    else:
        profile = {
            "flavor": "klipper",
            "bed_x": float(snap.get("bed_x") or bed_size[0]),
            "bed_y": float(snap.get("bed_y") or bed_size[1]),
        }

        # Pinned Orca process preset fallback (only when no just-slicer profile is selected)
        for key in (
            "layer_height",
            "first_layer_height",
            "wall_loops",
            "line_width",
            "outer_wall_line_width",
            "top_shell_layers",
            "bottom_shell_layers",
            "top_shell_thickness",
            "bottom_shell_thickness",
            "infill_density",
            "infill_pattern",
            "infill_angle",
            "infill_wall_overlap",
            "enable_support",
            "support_threshold_angle",
            "support_line_width",
            "support_top_z_distance",
            "support_interface_layers",
            "brim_width",
            "skirt_loops",
            "skirt_distance",
            "skirt_height_layers",
            "elephant_foot_compensation",
            "seam_position",
            "bridge_flow",
            "spiral_vase",
        ):
            if key in proc and proc[key] is not None:
                profile[key] = proc[key]

        for key in (
            "nozzle_temp",
            "nozzle_temp_first_layer",
            "bed_temp",
            "bed_temp_first_layer",
            "filament_density",
            "flow_ratio",
            "filament_diameter",
            "fan_min",
            "fan_max",
            "fan_disable_first_layers",
            "pressure_advance",
        ):
            if key in fil and fil[key] is not None:
                profile[key] = fil[key]

    # Safe, printer-agnostic settings imported from a 3MF (never machine/bed/nozzle/speeds)
    for key in (
        "layer_height",
        "first_layer_height",
        "wall_loops",
        "top_shell_layers",
        "bottom_shell_layers",
        "infill_density",
        "infill_pattern",
        "enable_support",
        "support_threshold_angle",
        "brim_width",
        "skirt_loops",
    ):
        if key in tmf and tmf[key] is not None:
            profile[key] = tmf[key]

    for key in (
        "max_height",
        "nozzle_diameter",
        "filament_diameter",
        "pressure_advance",
        "retraction_length",
        "retraction_speed",
        "deretraction_speed",
    ):
        val = snap.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            profile[key] = float(val)

    speed_source = js_selected if js_selected is not None else proc
    max_velocity = snap.get("max_velocity")
    vel_cap = (
        float(max_velocity)
        if isinstance(max_velocity, (int, float)) and not isinstance(max_velocity, bool) and max_velocity > 0
        else None
    )
    for speed_key, fallback_speed in _JUST_SLICER_FALLBACK_SPEEDS.items():
        preset_speed = speed_source.get(speed_key)
        if isinstance(preset_speed, (int, float)) and not isinstance(preset_speed, bool) and preset_speed > 0:
            speed = float(preset_speed)
            profile[speed_key] = min(speed, vel_cap) if vel_cap is not None else speed
        elif vel_cap is not None:
            ratio, hard_cap = _JUST_SLICER_VELOCITY_RATIOS[speed_key]
            derived = round(vel_cap * ratio, 3)
            if hard_cap is not None:
                derived = min(derived, hard_cap)
            profile[speed_key] = min(derived, vel_cap)
        else:
            profile[speed_key] = fallback_speed

    max_accel = snap.get("max_accel")
    accel_cap = (
        float(max_accel)
        if isinstance(max_accel, (int, float)) and not isinstance(max_accel, bool) and max_accel > 0
        else None
    )
    for accel_key in _JUST_SLICER_ACCEL_KEYS:
        preset_accel = speed_source.get(accel_key)
        if isinstance(preset_accel, (int, float)) and not isinstance(preset_accel, bool) and preset_accel > 0:
            accel = float(preset_accel)
            profile[accel_key] = min(accel, accel_cap) if accel_cap is not None else accel
        elif js_selected is not None and accel_key in profile and profile[accel_key] == 0:
            profile[accel_key] = 0.0
    if (not profile.get("accel_default")) and accel_cap is not None:
        profile["accel_default"] = accel_cap

    if opts.get("layer_height") is not None:
        try:
            profile["layer_height"] = float(opts["layer_height"])
        except (TypeError, ValueError):
            pass
    if opts.get("infill_density") is not None:
        try:
            val = float(opts["infill_density"])
            profile["infill_density"] = val / 100.0 if val > 1.0 else val
        except (TypeError, ValueError):
            pass
    if opts.get("enable_support") is not None:
        profile["enable_support"] = bool(opts["enable_support"])
    elif opts.get("supports") is not None:
        profile["enable_support"] = bool(opts["supports"])
    if opts.get("brim") is True and float(profile.get("brim_width") or 0.0) <= 0.0:
        profile["brim_width"] = 5.0
    elif opts.get("brim") is False:
        profile["brim_width"] = 0.0
    if opts.get("wall_loops") is not None:
        try:
            profile["wall_loops"] = max(1, int(opts["wall_loops"]))
        except (TypeError, ValueError):
            pass
    if opts.get("support_style") in ("grid", "fins"):
        profile["support_style"] = opts["support_style"]
    elif opts.get("support_fins"):
        profile["enable_support"] = True
        profile["support_style"] = "fins"

    # Auto-wire Klipper lifecycle macros when detected (no slicer options needed).
    start_macro = snap.get("start_macro")
    if isinstance(start_macro, str) and start_macro:
        profile["start_gcode"] = (
            f"{start_macro} BED={{bed_temp_first_layer}} EXTRUDER={{nozzle_temp_first_layer}}"
        )
    end_macro = snap.get("end_macro")
    if isinstance(end_macro, str) and end_macro:
        profile["end_gcode"] = end_macro
    before_layer = snap.get("before_layer_macro")
    if isinstance(before_layer, str) and before_layer:
        profile["before_layer_change_gcode"] = (
            f"{before_layer} LAYER={{layer_num}} HEIGHT={{layer_z}}"
        )
    after_layer = snap.get("after_layer_macro")
    if isinstance(after_layer, str) and after_layer:
        profile["after_layer_change_gcode"] = (
            f"{after_layer} LAYER={{layer_num}} HEIGHT={{layer_z}}"
        )
    return profile


def refresh_klipper_snapshot(pid: str) -> dict | None:
    """Refresh and persist a printer's Klipper snapshot; falls back to the stored copy."""
    try:
        target = printer_target(pid)
    except HTTPException:
        return None
    client = moonraker.MoonrakerClient(target.url, target.api_key, CONFIG.moonraker_root)
    try:
        snap = client.klipper_snapshot()
    except moonraker.MoonrakerError:
        return STORE.get_klipper_snapshot(pid)
    try:
        return STORE.set_klipper_snapshot(pid, snap)
    except printers.PrinterStoreError:
        return snap


def _run_slice_just_slicer(jid, job, d, src, out, paths, options):
    plate = job.get("plate")
    selector = 0
    if "plate" in job:
        if (not isinstance(plate, dict) or type(plate.get("index")) is not int
                or type(plate.get("count")) is not int
                or not 1 <= plate["index"] <= plate["count"] <= archives.ZIP_MAX_MEMBERS):
            write_job(jid, status="failed", error="invalid plate selector; re-upload the project")
            return
        selector = plate["index"]
    active = STORE.active(SEED)
    snapshot = refresh_klipper_snapshot(active.id) if active is not None else None
    tmf_settings = (
        threemf.read_print_settings(src) if src.suffix.lower() == ".3mf" else {}
    )
    js_profile_id = job.get("just_slicer_profile") or active_just_slicer_profile_id()
    js_profile = js_prof.get_profile_values(CONFIG.data_dir, js_profile_id)
    fil_settings: dict = {}
    proc_settings: dict = {}
    if js_profile is None:
        fil_path = (paths or {}).get("filament") if isinstance(paths, dict) else None
        if fil_path is not None:
            fil_file = Path(fil_path)
            try:
                # Pinned copies live inside the job directory (outside orca_datadir);
                # read them directly before falling back to effective_preset inheritance.
                raw_fil = json.loads(fil_file.read_text(encoding="utf-8"))
                if isinstance(raw_fil, dict) and (
                    "nozzle_temperature" in raw_fil or "hot_plate_temp" in raw_fil
                ):
                    fil_settings = extract_just_slicer_filament(raw_fil)
                else:
                    fil_preset = prof.effective_preset(fil_file, "filament", CONFIG.orca_datadir)
                    fil_settings = extract_just_slicer_filament(fil_preset)
            except Exception:
                try:
                    fil_preset = prof.effective_preset(fil_file, "filament", CONFIG.orca_datadir)
                    fil_settings = extract_just_slicer_filament(fil_preset)
                except Exception:
                    fil_settings = {}
        proc_path = (paths or {}).get("process") if isinstance(paths, dict) else None
        if proc_path is not None:
            proc_file = Path(proc_path)
            try:
                # Pinned copies live inside the job directory (outside orca_datadir)
                # and are already fully resolved (no ``inherits``).
                raw_proc = json.loads(proc_file.read_text(encoding="utf-8"))
                if isinstance(raw_proc, dict) and not raw_proc.get("inherits"):
                    proc_settings = extract_just_slicer_process(raw_proc)
                else:
                    proc_preset = prof.effective_preset(proc_file, "process", CONFIG.orca_datadir)
                    proc_settings = extract_just_slicer_process(proc_preset)
            except Exception:
                try:
                    proc_preset = prof.effective_preset(proc_file, "process", CONFIG.orca_datadir)
                    proc_settings = extract_just_slicer_process(proc_preset)
                except Exception:
                    proc_settings = {}
    effective_opts = dict(options) if isinstance(options, dict) else {}
    if job.get("support_fins") and "support_style" not in effective_opts:
        effective_opts["support_fins"] = True
    profile_data = build_just_slicer_profile(
        snapshot,
        effective_opts,
        CONFIG.bed_size,
        tmf_settings,
        fil_settings,
        proc_settings,
        just_slicer_profile=js_profile,
    )
    profile_path = d / "just_slicer_profile.json"
    profile_path.write_text(json.dumps(profile_data, indent=2), encoding="utf-8")

    target = SLICED / jid / f"{job_output_name(job)}.gcode"
    target.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(CONFIG.just_slicer_bin),
        "slice",
        str(src),
        "--profile", str(profile_path),
        "--output", str(target),
    ]
    if bool((options or {}).get("auto_orient")) and not job.get("support_fins"):
        cmd += ["--orient"]
    if selector >= 1:
        cmd += ["--plate", str(selector)]

    t0 = time.time()
    try:
        proc = subprocess.run(
            cmd, cwd=str(d), capture_output=True, text=True,
            timeout=CONFIG.slice_timeout,
        )
    except subprocess.TimeoutExpired:
        write_job(jid, status="failed", error=f"slice timed out after {CONFIG.slice_timeout}s")
        return
    except Exception as exc:  # noqa: BLE001 - surface anything to the UI
        write_job(jid, status="failed", error=f"{type(exc).__name__}: {exc}")
        return
    elapsed = round(time.time() - t0, 1)
    if proc.returncode != 0 or not target.exists():
        detail = (proc.stderr or proc.stdout or "")[-600:]
        write_job(jid, status="failed", elapsed=elapsed,
                  error=f"just-slicer failed (exit {proc.returncode}): {detail}")
        return
    try:
        stats = parse_gcode_stats(target)
        write_job(jid, status="sliced", elapsed=elapsed, gcode=target.name,
                  gcode_dir="sliced", gcode_bytes=target.stat().st_size, stats=stats,
                  layer_height=(profile_data.get("layer_height") or stats.get("layer_height")),
                  slicer_backend="just-slicer",
                  just_slicer_profile=js_profile_id if js_profile is not None else None)
    except Exception as exc:  # noqa: BLE001 - surface anything to the UI
        write_job(jid, status="failed", error=f"{type(exc).__name__}: {exc}")


def _run_slice_effective(jid, job, d, src, out, paths, options):
    if active_slicer_backend(job) == "just-slicer":
        _run_slice_just_slicer(jid, job, d, src, out, paths, options)
        return
    plate = job.get("plate")
    selector = 0
    if "plate" in job:
        if (not isinstance(plate, dict) or type(plate.get("index")) is not int
                or type(plate.get("count")) is not int
                or not 1 <= plate["index"] <= plate["count"] <= archives.ZIP_MAX_MEMBERS):
            write_job(jid, status="failed", error="invalid plate selector; re-upload the project")
            return
        selector = plate["index"]
    # The per-job effective presets are immutable here; fit uses the exact machine
    # passed to Orca, including any inherited area and the configured bed clamp.
    shrink = bool(options.get("shrink_to_fit"))
    plan = None
    try:
        plan = fit.plan_fit(src, paths["machine"], shrink_to_fit=shrink)
    except mesh.MeshError as exc:
        if shrink:                                  # advisory when shrink is off
            # the parser cannot know about the option, so the escapes live here
            write_job(jid, status="failed",
                      error=f"{exc} — turn shrink to fit off for this job, or export the "
                            f"model as STL and upload that",
                      auto_orient=bool(options.get("auto_orient")), shrink_to_fit=shrink)
            return
    except prof.ProfileError as exc:
        if shrink:                                  # a preset problem: point at the preset, not at the upload format
            write_job(jid, status="failed",
                      error=f"{exc} — the selected printer profile cannot be used for shrink "
                            f"to fit; import a preset with printable_area and printable_height, "
                            f"or turn shrink to fit off for this job",
                      auto_orient=bool(options.get("auto_orient")), shrink_to_fit=shrink)
            return
    except fit.FitError as exc:
        write_job(jid, status="failed", error=str(exc),
                  auto_orient=bool(options.get("auto_orient")), shrink_to_fit=shrink)
        return
    if job.get("support_fins"):
        orient = False
    else:
        orient = bool(options.get("auto_orient")) or (plan is not None and plan.scale < 1.0)
    write_job(jid, auto_orient=bool(options.get("auto_orient")) and not bool(job.get("support_fins")),
              auto_orient_used=orient,
              shrink_to_fit=shrink,
              fit_scale=(plan.scale if plan is not None else None),
              model_size=({"x": round(plan.bbox.size[0], 1), "y": round(plan.bbox.size[1], 1),
                           "z": round(plan.bbox.size[2], 1)} if plan is not None else None),
              bed_limits=({"x": round(plan.bed.xmax - plan.bed.xmin, 1),
                           "y": round(plan.bed.ymax - plan.bed.ymin, 1),
                           "z": round(plan.bed.zmax, 1)} if plan is not None else None))
    if job.get("support_fins") and plan is not None and plan.scale < 1.0:
        write_job(jid, status="failed",
                  error=("support-fins meshes cannot be auto-oriented safely: OrcaSlicer requires "
                         "--orient for --scale. Disable shrink to fit and scale the model "
                         f"manually to fit (measured fit scale {plan.scale:g}), then upload again"),
                  auto_orient=False, auto_orient_used=False, shrink_to_fit=shrink)
        return
    # Hand-built environment: the slicer runs headless and must not inherit the Moonraker
    # API key (or anything else) from this process.
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(CONFIG.home_dir),
        "QT_QPA_PLATFORM": "offscreen",
        "DISPLAY": "",
        "LC_ALL": "C.UTF-8",
        "TMPDIR": str(TMP_DIR),
    }
    t0 = time.time()
    # Private pin copies do not depend on the shared derived artifact, so the slicer
    # launch must not hold DERIVED_LOCK and block option saves for the whole slice.
    process = paths["process"]
    cmd = [
        str(CONFIG.orca_bin),
        "--datadir", str(CONFIG.orca_datadir),
        "--load-settings", f"{paths['machine']};{process}",
        "--load-filaments", str(paths["filament"]),
        "--slice", str(selector),
    ]
    if orient and not job.get("support_fins"):
        cmd += ["--orient", "1"]
    if plan is not None and plan.scale < 1.0:
        cmd += ["--scale", f"{plan.scale:g}"]
    cmd += ["--outputdir", str(out), str(src)]
    try:
        proc = subprocess.run(
            cmd, cwd=str(d), env=env, capture_output=True, text=True,
            timeout=CONFIG.slice_timeout,
        )
    except subprocess.TimeoutExpired:
        write_job(jid, status="failed", error=f"slice timed out after {CONFIG.slice_timeout}s")
        return
    except Exception as exc:  # noqa: BLE001 - surface anything to the UI
        write_job(jid, status="failed", error=f"{type(exc).__name__}: {exc}")
        return
    elapsed = round(time.time() - t0, 1)
    try:
        result_file = out / "result.json"
        result = json.loads(result_file.read_text()) if result_file.exists() else {}
        if not isinstance(result, dict):
            raise ValueError("invalid slicer result.json")
        gcodes = sorted(out.glob("*.gcode"))
        if proc.returncode != 0 or result.get("return_code", 0) != 0:
            detail = result.get("error_string") or (proc.stderr or proc.stdout or "")[-600:]
            write_job(jid, status="failed", elapsed=elapsed,
                      error=f"slicer failed (exit {proc.returncode}, result {result.get('return_code', 0)}): {detail}")
            return
        if len(gcodes) != 1:
            write_job(jid, status="failed", elapsed=elapsed,
                      error=f"slicer produced {len(gcodes)} G-code files; expected exactly one")
            return
        gcode = gcodes[0]
        stats = parse_gcode_stats(gcode)
        # The sliced dir is the single home for gcode; shutil.move survives a separate
        # SLICED_DIR mount, where os.replace would fail with EXDEV.
        target = SLICED / jid / f"{job_output_name(job)}.gcode"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(gcode), str(target))
        write_job(jid, status="sliced", elapsed=elapsed, gcode=target.name,
                  gcode_dir="sliced", gcode_bytes=target.stat().st_size, stats=stats,
                  layer_height=(result.get("layer_height") or stats.get("layer_height")))
    except Exception as exc:  # noqa: BLE001 - surface anything to the UI
        write_job(jid, status="failed", error=f"{type(exc).__name__}: {exc}")


def claim_queued_job(jid: str) -> bool:
    """Claim a queued item once, before touching its files; ignore stale queue entries."""
    with STAGE_LOCK:
        try:
            job = read_job(jid)
        except HTTPException:
            return False
        if job.get("status") != "queued":
            return False
        write_job(jid, status="slicing", error=None, started=time.time())
        return True


def worker() -> None:
    while True:
        jid = job_queue.get()
        try:
            if not claim_queued_job(jid):
                continue
            run_slice(jid)
        except Exception as exc:  # noqa: BLE001
            try:
                write_job(jid, status="failed", error=f"worker: {exc}")
            except Exception:
                pass
        finally:
            job_queue.task_done()
            try:
                prune()   # oldest finished jobs only; the queue never prunes its own work
            except OSError:
                pass


def prune() -> None:
    """Drop all but the KEEP_JOBS newest finished jobs. Active/staged jobs never go."""
    def is_kept(d: Path) -> bool:
        try:
            return (json.loads((d / "job.json").read_text()).get("status")
                    in PRUNE_KEEP_STATUSES)
        except (OSError, ValueError, AttributeError):
            return False        # a missing or corrupt job.json is not a reason to keep the dir

    with STAGE_LOCK:
        dirs = sorted([d for d in JOBS.iterdir() if d.is_dir() and JOB_ID_RE.fullmatch(d.name)],
                      key=lambda p: p.stat().st_mtime, reverse=True)
        finished = [d for d in dirs if not is_kept(d) and not _PRINT_PINS.get(d.name)]
        for old in finished[CONFIG.keep_jobs:]:
            shutil.rmtree(old, ignore_errors=True)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # The slicer worker is the only background thread; the printer is never contacted here.
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=prof.warm_resource_cache, daemon=True).start()
    yield


app = FastAPI(title="SliceDeck", lifespan=lifespan)
app.mount("/vendor", StaticFiles(directory=APP_DIR / "vendor"), name="vendor")

@app.post("/api/terminal/put")
async def terminal_put(request: Request) -> dict:
    from terminal import is_same_origin

    if not is_same_origin(request.headers.get("origin"), request.headers.get("host")):
        raise HTTPException(403, "Invalid origin")
    limit = 10 * 1024 * 1024
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 4 * ((limit + 2) // 3) + 4096:
            raise HTTPException(413, "File too large")
    try:
        payload = json.loads(body)
        filename = Path(payload["filename"].replace("\\", "/")).name
        encoded = payload["data_base64"]
        if not filename or filename in (".", "..") or "\x00" in filename:
            raise ValueError("Invalid filename")
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError, KeyError, AttributeError, binascii.Error):
        raise HTTPException(400, "Invalid attachment") from None
    if len(data) > limit:
        raise HTTPException(413, "File too large")
    directory = Path(tempfile.mkdtemp(prefix="terminal-put-"))
    path = directory / filename
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
    return {"path": str(path), "filename": filename, "size": len(data)}


@app.websocket("/api/terminal/ws")
async def terminal_socket(websocket: WebSocket) -> None:
    from terminal import is_same_origin, serve_terminal
    if not is_same_origin(websocket.headers.get("origin"), websocket.headers.get("host")):
        await websocket.close(code=1008)
        return
    workspace = os.environ.get("PI_WORKSPACE") or "/data/workspace"
    if not os.path.isdir(workspace) or not os.access(workspace, os.W_OK):
        workspace = os.environ.get("DATA_DIR", "/data")
    env = dict(os.environ)
    env["TERM"] = "xterm-256color"
    env.setdefault("LANG", "C.UTF-8")
    env["COLORTERM"] = "truecolor"
    await serve_terminal(websocket, cwd=workspace, env=env)



def reject_oversize(request: Request, limit: int, message: str) -> None:
    """413 straight from the declared Content-Length, before any body byte is buffered.

    The streaming cap inside the upload loop stays as the second line of defence: a
    chunked request declares no length at all.
    """
    try:
        declared = int(request.headers.get("content-length", ""))
    except ValueError:
        return
    if declared > limit:
        raise HTTPException(413, message)


# ---------------------------------------------------------------- API
@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return (APP_DIR / "index.html").read_text()


@app.get("/api/health")
def api_health():
    """Readiness only: config is loaded by import, and our own dirs must be writable."""
    problems = []
    for label, path in (("jobs", CONFIG.jobs_dir), ("home", CONFIG.home_dir),
                        ("datadir", CONFIG.orca_datadir), ("sliced", SLICED)):
        if not path.is_dir():
            try:
                path.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                problems.append(f"{label} {path} is not creatable: {exc}")
                continue
        if not os.access(path, os.W_OK):
            problems.append(f"{label} {path} is not writable")
    body = {"status": "ok", "app": "print-portal", "version": config.VERSION}
    if problems:
        raise HTTPException(503, "; ".join(problems))
    if active_target() is None:
        raise HTTPException(503, NO_PRINTER)
    return body


@app.get("/api/ui")
def api_ui():
    """Embedded printer UI of the active printer, for the framed **Printer** tab.

    Deliberately its own always-200 route: the printer state call answers 503/500 when no
    printer is configured or the printer is offline, which is exactly when the Printer tab
    would otherwise claim there is no embedded UI while there is one. The address is the
    active printer's, with ``PRINTER_UI_URL`` only as the fallback.
    """
    return {"printer_ui_url": active_ui_url()}


@app.get("/api/printer")
def api_printer():
    target = current_target()
    info = current_client().printer_state()
    info["host"] = target.url
    info["printer"] = {"id": target.id, "name": target.name, "source": target.source}
    # the browser frames this URL; empty means "no embedded printer UI" for this printer
    info["ui_url"] = target.ui_url or CONFIG.printer_ui_url
    return info


# ---------------------------------------------------------------- printers API
def _with_profile_lock(fn):
    @functools.wraps(fn)
    def locked(*args, **kwargs):
        with DERIVED_LOCK:
            return fn(*args, **kwargs)
    return locked


@app.get("/api/printers")
def api_printers():
    """Masked printer views plus the selection; ``warning`` reports a corrupt file."""
    views = STORE.views(SEED)          # reloads the file, so STORE.corrupt is current too
    return {"printers": views, "selected_id": STORE.selected_id(),
            "env_seed": SEED is not None, "warning": STORE.corrupt}


@app.post("/api/printers", status_code=201)
@_with_profile_lock
def api_add_printer(body: dict):
    profiles = pairing_from_body(body.get("profiles")) if "profiles" in body else None
    resolve_pairing(profiles)  # before the row exists: a refused pair must add no printer
    printer = printer_call(STORE.add, body.get("name"), body.get("url"), body.get("api_key"),
                           profiles=profiles, ui_url=body.get("ui_url", ""))
    # ``add`` makes the first printer of an empty store the selection, so this row may have
    # just become the active one; its pairing then has to reach profile.json the way an
    # edit of the active printer's pairing does. ``apply_pairing_to_active`` is the one
    # resolution rule and leaves any other printer's global selection untouched.
    apply_pairing_to_active(printer.id)
    return {"printer": printer_view(printer.id), "printers": STORE.views(SEED),
            "selected_id": STORE.selected_id()}


def patch_env_printer(body: dict) -> dict:
    """Pair the env seed — the one part of that row the operator owns.

    Its name, URL, API key and embedded-UI address stay deployment-owned (``PRINTER_URL``,
    ``MOONRAKER_API_KEY``, ``PRINTER_UI_URL``), so a body carrying any of them is the
    same read-only refusal that deleting the row gets: one condition, one status code
    (``printer_call`` maps ``PrinterReadOnly`` onto 409).
    """
    require_env_printer(printers.ENV_PRINTER_ID)
    if any(field in body for field in ("name", "url", "api_key", "ui_url")):
        raise printers.PrinterReadOnly(printers.READ_ONLY_ERROR)
    if "profiles" not in body:
        raise printers.PrinterError("nothing to update")
    pairing = pairing_from_body(body["profiles"])
    resolve_pairing(pairing)  # refused before the env pairing is stored
    STORE.set_env_pairing(pairing)
    apply_pairing_to_active(printers.ENV_PRINTER_ID)
    return {"printer": printer_view(printers.ENV_PRINTER_ID),
            "printers": STORE.views(SEED), "selected_id": STORE.selected_id()}


@app.patch("/api/printers/{pid}")
@_with_profile_lock
def api_update_printer(pid: str, body: dict):
    if pid == printers.ENV_PRINTER_ID:
        return printer_call(patch_env_printer, body)
    fields = {"name": body.get("name"), "url": body.get("url"),
              "api_key": body.get("api_key")}
    if "ui_url" in body:
        # an omitted `ui_url` keeps the stored address; "" clears the embedded UI
        fields["ui_url"] = body["ui_url"]
    if "profiles" in body:
        # an omitted `profiles` keeps the stored pairing; a supplied one replaces it
        fields["profiles"] = pairing_from_body(body["profiles"])
        resolve_pairing(fields["profiles"])  # merged onto profile.json + the body's slots, refused before the row
    printer = printer_call(STORE.update, pid, **fields)
    if "profiles" in body:
        apply_pairing_to_active(printer.id)
    return {"printer": printer_view(printer.id), "printers": STORE.views(SEED),
            "selected_id": STORE.selected_id()}


@app.delete("/api/printers/{pid}")
def api_delete_printer(pid: str):
    selected = printer_call(STORE.delete, pid)
    return {"deleted": pid, "printers": STORE.views(SEED), "selected_id": selected}


@app.post("/api/printers/{pid}/select")
@_with_profile_lock
def api_select_printer(pid: str):
    view = printer_view(pid)
    resolve_pairing(view.get("profiles"))  # refused before the selection moves
    printer_call(select_printer, pid)
    apply_pairing(view)
    return {"selected_id": STORE.selected_id(), "printers": STORE.views(SEED)}


@app.post("/api/printers/{pid}/test")
def api_test_printer(pid: str):
    """Probe one printer without touching the selection; an offline printer is a 200."""
    target = printer_target(pid)
    started = time.monotonic()
    client = moonraker.MoonrakerClient(target.url, target.api_key, CONFIG.moonraker_root)
    info = client.printer_state()
    elapsed_ms = int((time.monotonic() - started) * 1000)
    snapshot = None
    if info.get("ok"):
        try:
            snap = client.klipper_snapshot()
            snapshot = STORE.set_klipper_snapshot(pid, snap)
        except (moonraker.MoonrakerError, printers.PrinterStoreError):
            snapshot = STORE.get_klipper_snapshot(pid)
    else:
        snapshot = STORE.get_klipper_snapshot(pid)
    return {"ok": bool(info.get("ok")), "state": info.get("state") or "unknown",
            "webhooks": info.get("webhooks"), "error": info.get("error"),
            "url": target.url, "ms": elapsed_ms, "klipper_snapshot": snapshot}


@app.post("/api/printers/{pid}/refresh-klipper")
def api_refresh_klipper(pid: str):
    """Fetch and persist the printer's Klipper machine snapshot."""
    target = printer_target(pid)
    client = moonraker.MoonrakerClient(target.url, target.api_key, CONFIG.moonraker_root)
    try:
        snap = client.klipper_snapshot()
    except moonraker.MoonrakerError as exc:
        raise HTTPException(exc.http_status, str(exc)) from exc
    stored = printer_call(STORE.set_klipper_snapshot, pid, snap)
    return {"id": pid, "klipper_snapshot": stored}


# ---------------------------------------------------------------- upload
def normalise_output_name(raw: object, fallback_stem: str) -> str:
    """A plain gcode stem: no separators, no reserved device names, at most 60 characters.

    An empty ``raw`` falls back to the uploaded file's stem, which is cleaned the same way;
    a stem that cannot be saved falls back to ``model``.
    """
    name = str(raw or "").strip()
    if name:
        return _validated_output_name(name)
    try:
        return _validated_output_name(str(fallback_stem or "").strip())
    except HTTPException:
        return "model"


def _validated_output_name(name: str) -> str:
    """Raise HTTP 400 for anything that is not a plain, portable file stem."""
    if (not name or name in (".", "..") or name.startswith(".")
            or "/" in name or "\\" in name
            or any(char < " " or char == "\x7f" for char in name)):
        raise HTTPException(400, OUTPUT_NAME_SEPARATORS)
    if name.split(".", 1)[0].strip().upper() in WINDOWS_RESERVED:
        raise HTTPException(400, OUTPUT_NAME_SEPARATORS)
    if name.lower().endswith(".gcode"):
        name = name[:-len(".gcode")]
    name = name.rstrip(" .")
    if not name:
        raise HTTPException(400, OUTPUT_NAME_SEPARATORS)
    offending = sorted(set(re.sub(OUTPUT_NAME_ALLOWED_RE, "", name)))
    if offending:
        raise HTTPException(
            400, "output_name may only contain letters, digits, spaces, dots, dashes and "
                 f"underscores: remove {', '.join(repr(char) for char in offending)}")
    if len(name) > OUTPUT_NAME_MAX:
        raise HTTPException(400, f"output_name must be at most {OUTPUT_NAME_MAX} characters")
    return name


def prepare_3mf(model_path: Path) -> tuple[dict, str | None]:
    # This operation may update profile.json; serialize its read/modify/write with
    # imports, options and profile selection.
    with DERIVED_LOCK:
        return _prepare_3mf_locked(model_path)


def _prepare_3mf_locked(model_path: Path) -> tuple[dict, str | None]:
    """Switch this portal to the printer/process a 3MF names; re-identify the file.

    Returns ``(record, slicer_input)``: ``record`` is stored as ``job["threemf"]``, and
    ``slicer_input`` is the job-local ``slice-<stem>.3mf`` to slice instead of the upload
    (None when the original bytes are what gets sliced).

    When the active slicer backend is ``just-slicer``, the active printer (and its Klipper
    snapshot) is kept unchanged and only safe print settings are imported from the 3MF.

    Everything here is best effort: a printer or process this datadir does not know keeps
    the current selection and lands in ``notes``, because the operator would rather get a
    slice attempt they can explain than a failed upload.
    """
    if active_slicer_backend() == "just-slicer":
        settings = threemf.read_print_settings(model_path)
        notes = ["kept active printer (just-slicer uses Klipper snapshot)"]
        if settings:
            notes.append(f"imported 3MF print settings: {', '.join(sorted(settings))}")
        return {"printer": STORE.selected_id(), "process": None, "rewrite": "none",
                "notes": notes, "print_settings": settings}, None
    datadir = CONFIG.orca_datadir
    presets = prof.list_presets(datadir)
    info = threemf.read_info(model_path)
    machine = threemf.match_machine(presets["machine"], info)
    process = threemf.match_process(presets["process"], info, machine)
    chosen_id, notes = threemf.choose_printer(STORE.views(SEED), info, machine,
                                             STORE.selected_id())
    if info.process and process is None:
        notes.append(f"process '{info.process}' from the 3MF is not configured here")
    named_machine = info.printer or info.printer_model
    if machine is None and named_machine:
        notes.append(f"machine '{named_machine}' from the 3MF is not configured here")

    if chosen_id is not None:
        printer_call(select_printer, chosen_id)

    # profile.json must never hold a pairing the slicer refuses: a process whose
    # `compatible_printers` names another machine breaks this upload and every later STL
    # upload until an operator notices. So the process is applied only when the machine the
    # file actually selects permits it, and a machine this datadir does not know leaves the
    # stored selection untouched (README: "left alone") with the reason in `notes`.
    current = {k: relative_to_datadir(v) for k, v in active_paths().items()}
    paired = _paired_process(machine, process, current["process"])
    if machine is None:
        if process is not None:
            notes.append(f"process '{process.get('name')}' from the 3MF is not applied: "
                         f"its machine is not configured here")
    elif paired is None:
        notes.append(f"machine '{machine.get('name')}' from the 3MF has no process preset "
                     f"here that it permits; kept the stored pairing")
    else:
        if process is not None and paired is not process:
            notes.append(f"process '{process.get('name')}' from the 3MF is not compatible "
                         f"with machine '{machine.get('name')}'; kept '{paired['name']}'")
        merged = dict(current)
        merged.update(profile_labels())
        merged["machine"] = machine["rel"]
        merged["machine_label"] = machine.get("name")
        merged["process"] = paired["rel"]
        write_profile_file(merged)

    try:
        blob = model_path.read_bytes()
    except OSError:
        blob = b""
    persisted = machine is not None and paired is not None
    # Both the record and the rewritten copy describe the pairing the slicer will actually
    # load — the one profile.json now holds — and never the 3MF's own names: stamping an
    # incompatible process into the job-local copy would make the slicer refuse the very
    # file this rewrite exists to make acceptable. When nothing was persisted both halves
    # are left alone and the upload is sliced exactly as it arrived.
    rewritten, outcome = threemf.rewrite_identity(blob, machine if persisted else None,
                                                  paired if persisted else None)
    slicer_input: str | None = None
    if outcome != "none":
        slicer_input = f"slice-{model_path.stem}.3mf"
        (model_path.parent / slicer_input).write_bytes(rewritten)
    # `paired` is what profile.json now holds when it was switched; otherwise the record
    # keeps reporting the process the file named, with the reason in `notes`
    record = {"printer": chosen_id, "process": (paired or process or {}).get("rel"),
              "rewrite": outcome, "notes": notes}
    return record, slicer_input


def _pin_model_locked(model_path: Path, job_directory: Path):
    """Pin the active presets into ``job_directory``. Caller holds ``DERIVED_LOCK``.

    Calls :func:`prepare_3mf` (rather than the locked helper) so a 3MF still switches the
    global selection and tests that patch ``prepare_3mf`` still see the call. Does not take
    ``STAGE_LOCK``.
    """
    prepared = prepare_3mf(model_path) if model_path.suffix.lower() == ".3mf" else (None, None)
    snapshot = profile_snapshot()
    options = prof.read_options(snapshot)
    paths = {kind: _preset_path(snapshot.get(kind)) for kind in ("machine", "process", "filament")}
    if any(path is None for path in paths.values()):
        raise prof.ProfileError("selected presets are unavailable; select profiles and retry")
    machine = prof.effective_preset(paths["machine"], "machine", CONFIG.orca_datadir)
    prof.clamp_machine(machine, CONFIG.bed_size)
    values = {"machine": machine,
              "process": prof.derived_process_data(paths["process"], CONFIG.orca_datadir, options),
              "filament": prof.effective_preset(paths["filament"], "filament", CONFIG.orca_datadir)}
    pinned = job_directory / "pinned"
    pinned.mkdir()
    hashes = {}
    for kind, value in values.items():
        raw = json.dumps(value, indent=2).encode()
        (pinned / f"{kind}.json").write_bytes(raw)
        hashes[kind] = hashlib.sha256(raw).hexdigest()
    pin_options = {k: options[k] for k in ("supports", "brim", "auto_orient", "shrink_to_fit") if k in options}
    return prepared, snapshot, {"version": 1, "sha256": hashes, "options": pin_options}


def _prepare_models(pairs: list[tuple[Path, Path]]):
    """Prepare every model under one ``DERIVED_LOCK`` hold, in list order. No ``STAGE_LOCK``."""
    with DERIVED_LOCK:
        return [_pin_model_locked(model, directory) for model, directory in pairs]


async def _await_prepare(fn, *args):
    """Run ``fn`` off the event loop and do not return until that thread has finished.

    Cancelling the request must not leave the worker writing into a directory the caller
    is about to delete.
    """
    box: dict = {}

    def target() -> None:
        try:
            box["result"] = fn(*args)
        except BaseException as exc:
            box["error"] = exc

    thread = threading.Thread(target=target, name="upload-prepare")
    thread.start()
    try:
        await asyncio.to_thread(thread.join)
    except BaseException:
        thread.join()
        raise
    if "error" in box:
        raise box["error"]
    return box["result"]


def _commit_published_job(directory: Path, meta: dict) -> None:
    """Write job.json into an already-published job directory. Holds no lock of its own."""
    prof.write_json_atomic(directory / "job.json", meta)


def _publish_upload_batch(entries: list[tuple[str, Path, dict]]) -> None:
    """Rename staged dirs into ``JOBS`` and write their metadata, or roll the batch back.

    Holds ``STAGE_LOCK`` for the whole publish so a reader never sees a partial batch and a
    failure cannot leave a renamed directory behind. Does not await, and must not be called
    while ``DERIVED_LOCK`` is held.
    """
    published: list[Path] = []
    with STAGE_LOCK:
        try:
            for jid, staging, meta in entries:
                target = JOBS / jid
                if target.exists() or target.is_symlink():
                    raise OSError(f"job id collision: {jid}")
                os.rename(staging, target)
                published.append(target)
                _commit_published_job(target, meta)
        except BaseException:
            for path in reversed(published):
                shutil.rmtree(path, ignore_errors=True)
            raise


def _batch_output_name(raw: object, member_stem: str, index: int) -> str:
    """``base-NN`` within the 60-character stem limit. ``index`` is 1-based."""
    base = normalise_output_name(raw, member_stem)
    suffix = f"-{index:02d}"
    room = OUTPUT_NAME_MAX - len(suffix)
    trimmed = base[:room].rstrip(" .")
    if not trimmed:
        trimmed = "model"[:room]
    return _validated_output_name(trimmed + suffix)


def _allocate_job_id(reserved: set[str]) -> str:
    while True:
        jid = uuid.uuid4().hex[:12]
        if jid not in reserved and not (JOBS / jid).exists():
            reserved.add(jid)
            return jid


async def _read_upload(file: UploadFile, dest: Path) -> int:
    size = 0
    limit = CONFIG.max_upload_bytes
    with dest.open("wb") as fh:
        while chunk := await file.read(1 << 20):
            size += len(chunk)
            if size > limit:
                raise HTTPException(413, f"file larger than {limit // (1024 * 1024)} MB")
            fh.write(chunk)
    return size


def _upload_body(jid: str, archive: dict | None, record: dict | None,
                 plate: dict | None = None, group: dict | None = None) -> dict:
    body = {"id": jid, "status": "awaiting_confirm"}
    if archive is not None:
        body["archive"] = archive
    if record is not None:
        body["threemf"] = record
    if plate is not None:
        body["plate"] = plate
    if group is not None:
        body["jobGroup"] = group
    return body


async def _upload_model(file: UploadFile, upload_name: str, output_name: str | None,
                        slicer_backend: str | None = None) -> dict:
    name = normalise_output_name(output_name, Path(upload_name).stem)
    jid = uuid.uuid4().hex[:12]
    directory = JOBS / jid
    (directory / "upload").mkdir(parents=True)
    dest = directory / "upload" / upload_name
    record = None
    try:
        size = await _read_upload(file, dest)
        prepared = await _await_prepare(_prepare_models, [(dest, directory)])
        (record, slicer_input), snapshot, pins = prepared[0]
        fields = {"status": "awaiting_confirm", "filename": dest.name, "output_name": name,
                  "upload_bytes": size, "model_bytes": dest.stat().st_size,
                  "profile_snapshot": snapshot, "pinned_presets": pins,
                  "created": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        if slicer_backend is not None:
            fields["slicer_backend"] = slicer_backend
        if record is not None:
            fields["threemf"] = record
        if slicer_input is not None:
            fields["slicer_input"] = slicer_input
        write_job(jid, **fields)
    except prof.ProfileError as exc:
        shutil.rmtree(directory, ignore_errors=True)
        raise HTTPException(409, f"profile: {exc}") from exc
    except BaseException:
        # The job dir exists from here on but the job was never queued: a failed upload must
        # not leave an orphan behind (MemoryError included, and `BaseException` so an
        # interrupted request is cleaned up too). The rejection still reaches the client.
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return _upload_body(jid, None, record)


async def _upload_zip(file: UploadFile, upload_name: str, output_name: str | None,
                      slicer_backend: str | None = None) -> dict:
    """Expand an archive or native 3MF completely, then prepare and publish atomically."""
    scratch = Path(tempfile.mkdtemp(prefix=".upload-", dir=JOBS))
    try:
        incoming = scratch / "incoming"
        incoming.mkdir()
        archive_path = incoming / upload_name
        size = await _read_upload(file, archive_path)
        extract_root = scratch / "extract"
        extract_root.mkdir()
        expanded: list[tuple[Path, dict | None, dict | None]] = []
        container = True
        try:
            if archive_path.suffix.lower() == ".3mf":
                layout = threemf.inspect_layout(archive_path, max_uncompressed=CONFIG.max_upload_bytes)
                if layout.kind == "project":
                    container = False
                    sources = [(archive_path, None, layout)]
                else:
                    sources = []
            else:
                sources = []
            if container:
                selections = archives.extract_models(
                    archive_path, extract_root, allowed=ALLOWED,
                    max_uncompressed=CONFIG.max_upload_bytes)
                for selection in selections:
                    provenance = {"name": upload_name, "member": selection.member,
                                  "candidates": list(selection.candidates),
                                  "skipped": list(selection.skipped), "members": selection.members}
                    layout = None
                    if selection.written.suffix.lower() == ".3mf":
                        layout = threemf.inspect_layout(selection.written, max_uncompressed=CONFIG.max_upload_bytes)
                        if layout.kind != "project":
                            raise archives.ArchiveError(400, "nested loose-model 3MF packaging is unsupported")
                    sources.append((selection.written, provenance, layout))
            for model, provenance, layout in sources:
                if layout is None:
                    expanded.append((model, provenance, None))
                else:
                    count = len(layout.plates)
                    for plate in layout.plates:
                        descriptor = ({"index": plate.index, "name": plate.name, "count": count}
                                      if plate.index else None)
                        expanded.append((model, provenance, descriptor))
                if len(expanded) > archives.ZIP_MAX_MEMBERS:
                    raise archives.ArchiveError(413, f"upload expands to more than {archives.ZIP_MAX_MEMBERS} jobs")
        except archives.ArchiveError as exc:
            raise HTTPException(exc.status, str(exc)) from exc

        reserved: set[str] = set()
        staged: list[dict] = []
        for index, (source, provenance, plate) in enumerate(expanded):
            jid = _allocate_job_id(reserved)
            stage = scratch / "stage" / jid
            upload_dir = stage / "upload"
            upload_dir.mkdir(parents=True)
            model_path = upload_dir / source.name
            shutil.copyfile(source, model_path)
            os.chmod(model_path, 0o644)
            name = (normalise_output_name(output_name, model_path.stem) if len(expanded) == 1
                    else _batch_output_name(output_name, model_path.stem, index + 1))
            staged.append({"jid": jid, "stage": stage, "model_path": model_path,
                           "name": name, "archive": provenance, "plate": plate})

        group = ({"id": uuid.uuid4().hex[:12], "name": upload_name,
                  "job_ids": [item["jid"] for item in staged]} if len(staged) > 1 else None)
        prepared = await _await_prepare(
            _prepare_models, [(item["model_path"], item["stage"]) for item in staged])
        # Keep the outer container only with the first job, without overwriting either the
        # canonical model or its identity-rewritten input (names can coincide in 3MF wrappers).
        if container:
            upload_dir = staged[0]["model_path"].parent
            archive_copy = upload_dir / upload_name
            if archive_copy.exists():
                archive_dir = staged[0]["stage"] / "archive"
                archive_dir.mkdir()
                archive_copy = archive_dir / upload_name
            shutil.copyfile(archive_path, archive_copy)
            os.chmod(archive_copy, 0o644)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        entries: list[tuple[str, Path, dict]] = []
        bodies: list[dict] = []
        for item, prepared_one in zip(staged, prepared):
            (record, slicer_input), snapshot, pins = prepared_one
            model_path = item["model_path"]
            meta = {"id": item["jid"], "status": "awaiting_confirm",
                    "filename": model_path.name, "output_name": item["name"],
                    "upload_bytes": size, "model_bytes": model_path.stat().st_size,
                    "profile_snapshot": snapshot, "pinned_presets": pins,
                    "created": now, "updated": now}
            if item["archive"] is not None:
                meta["archive"] = item["archive"]
            if item["plate"] is not None:
                meta["plate"] = item["plate"]
            if group is not None:
                meta["jobGroup"] = group
            if record is not None:
                meta["threemf"] = record
            if slicer_input is not None:
                meta["slicer_input"] = slicer_input
            if slicer_backend is not None:
                meta["slicer_backend"] = slicer_backend
            entries.append((item["jid"], item["stage"], meta))
            bodies.append(_upload_body(item["jid"], item["archive"], record, item["plate"], group))
        _publish_upload_batch(entries)
    except prof.ProfileError as exc:
        raise HTTPException(409, f"profile: {exc}") from exc
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if len(bodies) == 1:
        return bodies[0]
    return {**bodies[0], "jobs": bodies}


@app.post("/api/upload")
async def api_upload(request: Request, file: UploadFile = File(...),
                     output_name: str | None = Form(None),
                     support_fins: bool = Form(False),
                     slicer_backend: str | None = Form(None)):
    reject_oversize(request, CONFIG.max_upload_bytes,
                    f"file larger than {CONFIG.max_upload_bytes // (1024*1024)} MB")
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in ALLOWED:
        raise HTTPException(400, f"unsupported file type '{suffix}' (allowed: {', '.join(sorted(ALLOWED))})")
    override_backend = _normalise_slicer_backend(slicer_backend, allow_none=True)
    require_selection()        # before any directory exists, so a 409 leaves nothing behind
    upload_name = Path(file.filename or f"model{suffix}").name
    if (output_name or "").strip():
        normalise_output_name(output_name, Path(upload_name).stem)
    # support_fins is accepted and ignored: fins run at confirmation, not at upload
    if suffix in {".zip", ".3mf"}:
        return await _upload_zip(file, upload_name, output_name, override_backend)
    return await _upload_model(file, upload_name, output_name, override_backend)


def _canonical_model(jid: str, job: dict) -> Path:
    """Resolve a retained model without following job-owned symlinks."""
    name = job.get("filename")
    if (not isinstance(name, str) or not name or name in (".", "..")
            or Path(name).name != name or "\\" in name
            or Path(name).suffix.lower() not in {".stl", ".obj", ".3mf"}):
        raise HTTPException(409, "retained geometry unavailable")
    directory = job_dir(jid)
    upload = directory / "upload"
    model = upload / name
    if directory.is_symlink() or upload.is_symlink() or model.is_symlink():
        raise HTTPException(409, "retained geometry unavailable")
    try:
        if not model.is_file() or not model.resolve().is_relative_to(directory.resolve()):
            raise HTTPException(409, "retained geometry unavailable")
    except OSError:
        raise HTTPException(409, "retained geometry unavailable") from None
    return model


MULTIPLATE_GEOMETRY_REASON = (
    "geometry editing and preview are unavailable for multi-plate projects; "
    "export this plate separately to resize or add support fins"
)


def _multi_plate(job: dict) -> bool:
    plate = job.get("plate")
    return isinstance(plate, dict) and type(plate.get("count")) is int and plate["count"] > 1


def _guard_plate_geometry(job: dict) -> None:
    if _multi_plate(job):
        raise HTTPException(409, MULTIPLATE_GEOMETRY_REASON)


def _job_capabilities(job: dict) -> dict:
    result = dict(job)
    eligible = job.get("status") in ("sliced", "failed")
    reason = None if eligible else "job is not completed or failed"
    if eligible:
        try:
            _canonical_model(job.get("id", ""), job)
        except HTTPException:
            eligible, reason = False, "retained geometry unavailable"
    result["reslice"] = {"eligible": eligible, "reason": reason}
    if job.get("kind") == "reslice":
        editable = job.get("status") == "awaiting_confirm"
        geometry = {"preview_available": False, "resize_available": False,
                    "reason": "geometry unavailable"}
        if _multi_plate(job):
            geometry = {"preview_available": False, "resize_available": False,
                        "reason": MULTIPLATE_GEOMETRY_REASON}
        elif editable:
            try:
                geometry = preview.geometry_capability(_canonical_model(job["id"], job))
            except (HTTPException, OSError):
                pass
        result["staging"] = {"settings_editable": editable, **geometry}
    return result


@app.post("/api/jobs/{jid}/reslice")
def api_reslice(jid: str, body: dict):
    if set(body) != {"request_id"} or not isinstance(body.get("request_id"), str):
        raise HTTPException(422, "request_id must be a UUID")
    token = body["request_id"]
    try:
        if len(token) != 36 or str(uuid.UUID(token)) != token.lower():
            raise ValueError
        token = str(uuid.UUID(token))
    except ValueError:
        raise HTTPException(422, "request_id must be a UUID") from None
    with STAGE_LOCK:
        for directory in JOBS.iterdir():
            if not JOB_ID_RE.fullmatch(directory.name) or directory.is_symlink():
                continue
            try:
                existing = read_job(directory.name)
            except HTTPException:
                continue
            if (existing.get("kind") == "reslice" and existing.get("source_job_id") == jid
                    and existing.get("reslice_request_id") == token):
                return JSONResponse(_job_capabilities(existing), status_code=200)
        source = read_job(jid)
        if source.get("status") not in ("sliced", "failed"):
            raise HTTPException(409, "source job is not completed or failed")
        model = _canonical_model(jid, source)
        child_id = uuid.uuid4().hex[:12]
        while (JOBS / child_id).exists():
            child_id = uuid.uuid4().hex[:12]
        staging = Path(tempfile.mkdtemp(prefix=".reslice-", dir=JOBS))
        try:
            (staging / "upload").mkdir()
            shutil.copyfile(model, staging / "upload" / model.name)
            shutil.copyfile(model, staging / "baseline")
            snapshot = source.get("profile_snapshot")
            snapshot = snapshot if isinstance(snapshot, dict) else {}
            options = snapshot.get("options")
            options = options if isinstance(options, dict) else {}
            local_snapshot = {key: snapshot.get(key) for key in ("machine", "process", "filament")}
            local_snapshot["options"] = {key: options[key] for key in
                                         ("supports", "brim", "auto_orient", "shrink_to_fit")
                                         if type(options.get(key)) is bool}
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            child = {"id": child_id, "kind": "reslice", "source_job_id": jid,
                     "reslice_request_id": token, "created": now, "updated": now,
                     "status": "awaiting_confirm", "revision": 0, "filename": model.name,
                     "output_name": normalise_output_name(source.get("output_name"), model.stem),
                     "model_bytes": model.stat().st_size, "profile_snapshot": local_snapshot,
                     "manual_scale": 1.0,
                     "profile_warning": "Preset references use current contents, not historical preset bytes."}
            for key in ("support_fins", "fins", "plate"):
                if key in source:
                    child[key] = source[key]
            (staging / "job.json").write_text(json.dumps(child, indent=2))
            os.rename(staging, JOBS / child_id)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        return JSONResponse(_job_capabilities(child), status_code=201)


@app.patch("/api/jobs/{jid}/settings")
def api_reslice_settings(jid: str, body: dict):
    if set(body) - {"revision", "profile", "options", "pending_support_fins", "slicer_backend"} or type(body.get("revision")) is not int:
        raise HTTPException(422, "expected revision and optional profile, options, slicer_backend")
    if "pending_support_fins" in body and type(body["pending_support_fins"]) is not bool:
        raise HTTPException(422, "pending_support_fins must be a boolean")
    override_backend = (
        _normalise_slicer_backend(body.get("slicer_backend"), allow_none=True)
        if "slicer_backend" in body else None
    )
    profile = body.get("profile", {})
    options = body.get("options", {})
    if not isinstance(profile, dict) or set(profile) - {"machine", "process", "filament"}:
        raise HTTPException(422, "invalid profile fields")
    if not isinstance(options, dict) or set(options) - {"supports", "brim", "auto_orient", "shrink_to_fit"}:
        raise HTTPException(422, "invalid options fields")
    if options:
        try:
            prof.validate_options(options)
        except prof.ProfileError as exc:
            raise HTTPException(422, str(exc)) from exc
    with STAGE_LOCK:
        job = read_job(jid)
        if job.get("kind") != "reslice" or job.get("status") != "awaiting_confirm":
            raise HTTPException(409, "job is not a staged reslice")
        if body["revision"] != job.get("revision"):
            raise HTTPException(409, "stale revision")
        if body.get("pending_support_fins"):
            _guard_plate_geometry(job)
        snapshot = dict(job.get("profile_snapshot") or {})
        merged = {key: snapshot.get(key) for key in ("machine", "process", "filament")}
        for key, value in profile.items():
            if not isinstance(value, str) or not value or Path(value).is_absolute():
                raise HTTPException(400, f"{key}: expected a relative preset path")
            _profile_rel(key, value)
            merged[key] = value
        # Existing unresolved slots may be repaired one at a time; validate every nonempty
        # effective reference rather than silently falling back to global selections.
        for key, value in merged.items():
            if value is not None:
                if not isinstance(value, str) or not value or Path(value).is_absolute():
                    raise HTTPException(400, f"{key}: invalid preset reference")
                _profile_rel(key, value)
        if merged["machine"] and merged["process"]:
            _reject_unpermitted_pair({"machine": merged["machine"]}, merged)
        snapshot.update(merged)
        snapshot["options"] = {**snapshot.get("options", {}), **options}
        write_kwargs = {"profile_snapshot": snapshot, "revision": job["revision"] + 1}
        if "slicer_backend" in body:
            write_kwargs["slicer_backend"] = override_backend
        if "pending_support_fins" in body:
            write_kwargs["pending_support_fins"] = body["pending_support_fins"]
        updated = write_job(jid, **write_kwargs)
        return _job_capabilities(updated)


def uniform_max_factor(size: list[float], maxima: dict[str, float]) -> float:
    """size is bbox size [x, y, z]. maxima keys subset of max_width, max_length, max_height.
    Returns min(maximum / current) over the provided axes.
    Raises HTTPException 400/422 on an empty maxima, a non-finite or out-of-range value,
    a zero-extent axis, or a factor <= 0 or > 100.
    """
    if not isinstance(maxima, dict) or not maxima:
        raise HTTPException(422, "maxima must be a non-empty object")
    allowed_keys = {"max_width", "max_length", "max_height"}
    if set(maxima) - allowed_keys:
        raise HTTPException(422, f"invalid maxima keys: {', '.join(sorted(set(maxima) - allowed_keys))}")
    axis_map = {"max_width": 0, "max_length": 1, "max_height": 2}
    ratios: list[float] = []
    for key, val in maxima.items():
        if type(val) not in (int, float):
            raise HTTPException(422, f"{key} must be a number")
        try:
            val_f = float(val)
        except (TypeError, ValueError, OverflowError):
            raise HTTPException(422, f"{key} must be a finite number")
        if not math.isfinite(val_f) or not (0 < val_f <= 10000):
            raise HTTPException(422, f"{key} must be finite, positive and at most 10000 mm")
        idx = axis_map[key]
        try:
            current = float(size[idx])
        except (IndexError, TypeError, ValueError):
            raise HTTPException(400, "invalid geometry size")
        if not math.isfinite(current) or current <= 0:
            raise HTTPException(400, "cannot scale a zero-size model")
        ratio = val_f / current
        ratios.append(ratio)
    factor = min(ratios)
    if not math.isfinite(factor) or not (0 < factor <= 100):
        raise HTTPException(400, "resulting scale is out of range")
    return factor


def _apply_support_fins(jid: str, job: dict) -> dict:
    _guard_plate_geometry(job)
    model_path = _canonical_model(jid, job)
    finned = model_path.parent / f"fins-{model_path.stem}.3mf"
    try:
        fins = supportfins.fin_model(model_path, finned, timeout=CONFIG.support_fins_timeout)
    except supportfins.SupportFinsError as exc:
        finned.unlink(missing_ok=True)
        raise HTTPException(400, f"support fins failed: {exc}") from exc
    original = job.get("original") or model_path.name
    old_slicer_input = job.get("slicer_input")
    if old_slicer_input:
        (model_path.parent / old_slicer_input).unlink(missing_ok=True)
    updates = {
        "filename": finned.name,
        "original": original,
        "fins": fins,
        "support_fins": True,
        "model_bytes": finned.stat().st_size,
        "slicer_input": None,
    }
    record = job.get("threemf")
    if record is not None:
        new_record = dict(record)
        new_record["rewrite"] = "discarded"
        new_record.setdefault("notes", []).append(
            "support fins rebuilt the 3MF; the rewritten identity copy was discarded"
        )
        updates["threemf"] = new_record
    return write_job(jid, **updates)


@app.post("/api/jobs/{jid}/slice")
def api_confirm_slice(jid: str, body: dict | None = None):
    with STAGE_LOCK:
        job = read_job(jid)
        is_reslice = job.get("kind") == "reslice"
        if is_reslice:
            if not isinstance(body, dict) or set(body) != {"revision"} or type(body.get("revision")) is not int:
                raise HTTPException(422, "expected revision")
            _reslice_revision(job, body)

    if not is_reslice:
        with STAGE_LOCK:
            job = read_job(jid)
            if job.get("kind") == "reslice" or job.get("status") != "awaiting_confirm":
                raise HTTPException(409, f"job is '{job.get('status')}', not awaiting confirmation")
            if not body:
                try:
                    slice_profile(job)
                except prof.ProfileError as exc:
                    raise HTTPException(409, str(exc)) from exc
                write_job(jid, status="queued")
                job_queue.put(jid)
                return {"id": jid, "status": "queued", "queue_position": job_queue.qsize()}

        # Staged slice with body
        if not isinstance(body, dict):
            raise HTTPException(422, "body must be an object")
        allowed_keys = {"options", "support_fins", "resize"}
        if set(body) - allowed_keys:
            raise HTTPException(422, f"body keys must be a subset of {', '.join(sorted(allowed_keys))}")

        if "options" in body:
            if not isinstance(body["options"], dict):
                raise HTTPException(422, "options must be an object")
            allowed_options = {"supports", "brim", "auto_orient", "shrink_to_fit"}
            if set(body["options"]) - allowed_options:
                raise HTTPException(422, "invalid options keys")
            if body["options"]:
                try:
                    prof.validate_options(body["options"])
                except prof.ProfileError as exc:
                    raise HTTPException(422, str(exc)) from exc

        if "support_fins" in body and type(body["support_fins"]) is not bool:
            raise HTTPException(422, "support_fins must be a boolean")

        if "resize" in body:
            if not isinstance(body["resize"], dict) or not body["resize"]:
                raise HTTPException(422, "resize requires at least one maximum")
            allowed_resize = {"max_height", "max_width", "max_length"}
            if set(body["resize"]) - allowed_resize:
                raise HTTPException(422, f"resize keys must be a subset of {', '.join(sorted(allowed_resize))}")
            for rk, rv in body["resize"].items():
                if type(rv) not in (int, float):
                    raise HTTPException(422, f"{rk} must be a number")
                try:
                    rv_f = float(rv)
                except (TypeError, ValueError, OverflowError):
                    raise HTTPException(422, f"{rk} must be a finite number")
                if not math.isfinite(rv_f) or not (0 < rv_f <= 10000):
                    raise HTTPException(422, f"{rk} must be a finite number > 0 and <= 10000")

        with STAGE_LOCK:
            job = read_job(jid)
            if job.get("status") != "awaiting_confirm":
                raise HTTPException(409, f"job is '{job.get('status')}', not awaiting confirmation")
            if body.get("support_fins") or "resize" in body:
                _guard_plate_geometry(job)

        # 1. Re-pin options
        pinned_presets = dict(job.get("pinned_presets") or {})
        current_options = dict(pinned_presets.get("options") or {})
        options_update = body.get("options", {})
        merged_options = {**current_options, **options_update}
        merged_options = prof.read_options({"options": merged_options})
        if (merged_options.get("supports") != current_options.get("supports") or
                merged_options.get("brim") != current_options.get("brim")):
            snapshot = dict(job.get("profile_snapshot") or {})
            process_rel = snapshot.get("process")
            if not process_rel or not isinstance(process_rel, str):
                raise HTTPException(409, "process preset reference unavailable")
            process_path = _preset_path(process_rel)
            if process_path is None or not process_path.is_file():
                raise HTTPException(409, "selected process preset unavailable")
            with DERIVED_LOCK:
                derived = prof.derived_process_data(process_path, CONFIG.orca_datadir, merged_options)
                raw = json.dumps(derived, indent=2).encode()
                pinned_dir = job_dir(jid) / "pinned"
                (pinned_dir / "process.json").write_bytes(raw)
                pinned_presets.setdefault("sha256", {})["process"] = hashlib.sha256(raw).hexdigest()
        pinned_presets["options"] = {k: merged_options[k] for k in ("supports", "brim", "auto_orient", "shrink_to_fit")}
        job = write_job(jid, pinned_presets=pinned_presets)

        # 2. Resize, if requested
        if "resize" in body:
            canonical_path = _canonical_model(jid, job)
            try:
                dims = preview.measure_size(canonical_path)
            except (preview.PreviewError, OSError) as exc:
                raise HTTPException(400, f"resize unavailable: {exc}") from exc
            factor = uniform_max_factor(dims, body["resize"])
            stat_before = canonical_path.stat()
            snapshot_size = stat_before.st_size
            snapshot_mtime = stat_before.st_mtime_ns
            snapshot_ino = stat_before.st_ino
            unique_token = uuid.uuid4().hex
            out_tmp = canonical_path.with_name(
                f"{canonical_path.stem}.{jid}.{unique_token}.scaled_tmp{canonical_path.suffix}"
            )
            try:
                preview.scale_file(canonical_path, factor, out_tmp)
                with STAGE_LOCK:
                    job = read_job(jid)
                    if job.get("status") != "awaiting_confirm":
                        raise HTTPException(409, f"job is '{job.get('status')}', not awaiting confirmation")
                    try:
                        curr_stat = canonical_path.stat()
                        if (curr_stat.st_size != snapshot_size
                                or curr_stat.st_mtime_ns != snapshot_mtime
                                or curr_stat.st_ino != snapshot_ino):
                            raise HTTPException(409, "model geometry changed during resize")
                    except OSError:
                        raise HTTPException(409, "retained geometry unavailable")
                    os.replace(out_tmp, canonical_path)
                    job = write_job(jid, model_bytes=canonical_path.stat().st_size)
            except preview.PreviewError as exc:
                raise HTTPException(400, f"resize failed: {exc}") from exc
            finally:
                out_tmp.unlink(missing_ok=True)

        # 3. Support fins
        run_fins = bool(body.get("support_fins")) and not bool(job.get("fins"))
        if run_fins:
            job = _apply_support_fins(jid, job)

        # 4. Guard checks
        effective_options = prof.read_options({"options": job.get("pinned_presets", {}).get("options")})
        fins_will_be_used = bool(job.get("fins") or job.get("support_fins") or body.get("support_fins"))
        if fins_will_be_used and effective_options.get("shrink_to_fit"):
            raise HTTPException(409, "support fins cannot be combined with shrink to fit")
        if fins_will_be_used:
            if effective_options.get("auto_orient") is not False:
                pinned = dict(job.get("pinned_presets") or {})
                pinned.setdefault("options", {})["auto_orient"] = False
                job = write_job(jid, pinned_presets=pinned)
                effective_options["auto_orient"] = False
        canonical_path = _canonical_model(jid, job)
        if effective_options.get("shrink_to_fit") and canonical_path.suffix.lower() == ".3mf":
            raise HTTPException(409, "shrink to fit is unavailable for 3MF or support fins")

        # 5. Queue once under STAGE_LOCK
        with STAGE_LOCK:
            job = read_job(jid)
            if job.get("status") != "awaiting_confirm":
                raise HTTPException(409, f"job is '{job.get('status')}', not awaiting confirmation")
            try:
                slice_profile(job)
            except prof.ProfileError as exc:
                raise HTTPException(409, str(exc)) from exc
            write_job(jid, status="queued")
            job_queue.put(jid)
        return {"id": jid, "status": "queued", "queue_position": job_queue.qsize()}

    # Copy bounded geometry while protected; capture presets without lifecycle lock and
    # recheck revision before publishing. Concurrent edits discard this preparation.
    with tempfile.TemporaryDirectory(prefix="reslice-confirm-", dir=TMP_DIR) as temporary:
        temp = Path(temporary)
        with STAGE_LOCK:
            job = read_job(jid)
            _reslice_revision(job, body)
            if job.get("pending_support_fins") and not job.get("fins"):
                job = _apply_support_fins(jid, job)
            model = _canonical_model(jid, job)
            model_copy = temp / ("model" + model.suffix.lower())
            if model_copy.suffix == ".3mf" and model.stat().st_size > threemf.IDENTITY_SOURCE_MAX_BYTES:
                raise HTTPException(400, "reslice preflight: 3MF exceeds the compressed size limit")
            shutil.copyfile(model, model_copy)
            snapshot = dict(job.get("profile_snapshot") or {})
        with DERIVED_LOCK:
            paths = {}
            for kind in ("machine", "process", "filament"):
                rel = snapshot.get(kind)
                if not isinstance(rel, str) or not rel or Path(rel).is_absolute():
                    raise HTTPException(400, f"{kind}: select a local preset")
                _profile_rel(kind, rel)
                paths[kind] = _preset_path(rel)
            _reject_unpermitted_pair({"machine": snapshot["machine"]}, snapshot)
            try:
                raw_options = snapshot.get("options", {})
                if not isinstance(raw_options, dict):
                    raise prof.ProfileError("invalid options")
                if raw_options:
                    prof.validate_options(raw_options)
                options = prof.read_options(snapshot)
                if job.get("support_fins"):
                    options["auto_orient"] = False
                if options["shrink_to_fit"] and (model_copy.suffix == ".3mf" or job.get("support_fins")):
                    raise prof.ProfileError("shrink to fit is unavailable for 3MF or support fins")
                machine = prof.effective_preset(paths["machine"], "machine", CONFIG.orca_datadir)
                prof.clamp_machine(machine, CONFIG.bed_size)
                filament = prof.effective_preset(paths["filament"], "filament", CONFIG.orca_datadir)
                machine_bytes = json.dumps(machine, indent=2).encode()
                filament_bytes = json.dumps(filament, indent=2).encode()
                process = prof.derived_process_data(paths["process"], CONFIG.orca_datadir, options)
                process_bytes = json.dumps(process, indent=2).encode()
                if model_copy.suffix == ".3mf":
                    rewritten, outcome = threemf.rewrite_identity_strict(model_copy.read_bytes(), machine, process)
                    model_copy.write_bytes(rewritten)
                else:
                    outcome = None
            except (OSError, ValueError, prof.ProfileError) as exc:
                raise HTTPException(400, f"reslice preflight: {exc}") from exc
        pinned = temp / "pinned"
        pinned.mkdir()
        hashes = {}
        for kind, data in (("machine", machine_bytes), ("process", process_bytes), ("filament", filament_bytes)):
            (pinned / f"{kind}.json").write_bytes(data)
            hashes[kind] = hashlib.sha256(data).hexdigest()
        with STAGE_LOCK:
            job = read_job(jid)
            _reslice_revision(job, body)
            d = job_dir(jid)
            prepared_name = f"reslice-prepared-{uuid.uuid4().hex}.3mf" if model_copy.suffix == ".3mf" else None
            target = d / "pinned"
            staging = d / f".pinned-new-{uuid.uuid4().hex}"
            backup = d / f".pinned-old-{uuid.uuid4().hex}"
            prepared_path = d / "upload" / prepared_name if prepared_name else None
            replaced = False
            installed = False
            try:
                # The new directory is complete before the previous one moves.
                # A same-directory rename cannot land on a non-empty directory, so
                # move the old pins aside and restore them if the commit fails.
                shutil.copytree(pinned, staging)
                if target.exists() or target.is_symlink():
                    os.replace(target, backup)
                    replaced = True
                os.replace(staging, target)
                installed = True
                if prepared_path is not None:
                    os.replace(model_copy, prepared_path)
                pin_options = {k: options[k] for k in ("supports", "brim", "auto_orient", "shrink_to_fit") if k in options}
                write_job(jid, status="queued", revision=job["revision"] + 1,
                          slicer_input=prepared_name, identity_rewrite=outcome,
                          pinned_presets={"version": 1, "sha256": hashes, "options": pin_options})
            except Exception:
                if replaced and (backup.exists() or backup.is_symlink()):
                    if target.exists() or target.is_symlink():
                        failed = d / f".pinned-failed-{uuid.uuid4().hex}"
                        os.replace(target, failed)
                        shutil.rmtree(failed, ignore_errors=True)
                    os.replace(backup, target)
                elif installed:
                    shutil.rmtree(target, ignore_errors=True)
                shutil.rmtree(staging, ignore_errors=True)
                if prepared_path is not None:
                    prepared_path.unlink(missing_ok=True)
                raise
            else:
                shutil.rmtree(backup, ignore_errors=True)
            job_queue.put(jid)
    return {"id": jid, "status": "queued", "queue_position": job_queue.qsize()}


CORNER_VIEWS = ["front_left", "front_right", "rear_left", "rear_right"]
SHOT_VIEWS = {
    "front_left", "front_right", "rear_left", "rear_right",
    "back_left", "back_right", "front", "side",
}


@app.get("/api/jobs/{jid}/preview")
def api_preview(jid: str, mode: str | None = None):
    """Reslice draft scene geometry, or 409 if disabled or unavailable."""
    with STAGE_LOCK:
        job = read_job(jid)
        if job.get("kind") == "reslice":
            if job.get("status") != "awaiting_confirm":
                raise HTTPException(409, "job is not awaiting confirmation")
            _guard_plate_geometry(job)
            path = _canonical_model(jid, job)
            try:
                scene = preview.read_scene(path)
                geometry = preview.geometry_capability(path)
            except (preview.PreviewError, OSError) as exc:
                raise HTTPException(409, f"preview unavailable: {exc}") from exc
            return {"job": jid, "mode": "scene", **scene, "fins": job.get("fins"),
                    "original": job.get("original"), "revision": job["revision"],
                    "manual_scale": job.get("manual_scale", 1.0), **geometry}
    raise HTTPException(409, "preview unavailable: support fins preview is disabled")


@app.get("/api/jobs/{jid}/preview-shot")
def api_preview_shot(jid: str, view: str = "front_left"):
    """Support fins preview is disabled."""
    read_job(jid)
    raise HTTPException(409, "preview unavailable: support fins preview is disabled")


@app.post("/api/jobs/{jid}/scale")
def api_scale(jid: str, payload: dict):
    with STAGE_LOCK:
        job = read_job(jid)
        _guard_plate_geometry(job)
        if job.get("kind") == "reslice":
            return _scale_reslice(jid, job, payload)
        return _scale_fins(jid, job, payload)


def _scale_fins(jid: str, job: dict, payload: dict):
    if not job.get("support_fins"):
        raise HTTPException(409, "scaling only applies to support-fins jobs")
    if job.get("status") != "awaiting_confirm":
        raise HTTPException(409, "job is not awaiting confirmation")
    axis = str(payload.get("axis", "")).lower()
    if axis not in ("height", "width", "length", "x", "y", "z"):
        raise HTTPException(400, "axis must be height, width or length")
    try:
        value = float(payload.get("value"))
    except (TypeError, ValueError):
        raise HTTPException(400, "value must be a number")
    if not (value > 0):
        raise HTTPException(400, "size must be positive")
    if value > 10000:
        raise HTTPException(400, "size is implausibly large")
    name = Path(job.get("filename") or "").name
    path = job_dir(jid) / "upload" / name
    try:
        size = preview.measure_size(path)
    except (preview.PreviewError, OSError) as exc:
        raise HTTPException(409, f"resize unavailable: {exc}") from exc
    # Axis map: width=bbox[0], length=bbox[1], height=bbox[2].
    idx = {"width": 0, "length": 1, "height": 2, "x": 0, "y": 1, "z": 2}[axis]
    current = float(size[idx])
    if current <= 0:
        raise HTTPException(400, "cannot scale a zero-size model")
    factor = value / current
    if factor <= 0 or factor > 100:
        raise HTTPException(400, "resulting scale is out of range")
    out = path.with_name(path.stem + ".scaled_tmp" + path.suffix)
    try:
        preview.scale_file(path, factor, out)
        os.replace(out, path)
        write_job(jid, scale_axis=axis, scale_value=value,
                  scale_factor=factor)
        new_size = preview.measure_size(path)
        return {"job": jid, "filename": name, "factor": factor,
                "size": new_size}
    except preview.PreviewError as exc:
        raise HTTPException(400, f"scale failed: {exc}") from exc
    finally:
        out.unlink(missing_ok=True)


def _reslice_revision(job: dict, payload: dict) -> None:
    if job.get("kind") != "reslice" or job.get("status") != "awaiting_confirm":
        raise HTTPException(409, "job is not a staged reslice")
    if type(payload.get("revision")) is not int:
        raise HTTPException(422, "revision must be an integer")
    if payload["revision"] != job.get("revision"):
        raise HTTPException(409, "stale revision")


def _commit_reslice_geometry(jid: str, job: dict, path: Path, candidate: Path,
                             manual_scale: float) -> dict:
    # Keep a sibling backup until metadata is committed; both replacements are on the
    # same filesystem. The lifecycle lock prevents readers seeing the interim state.
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=path.suffix, delete=False) as f:
        backup = Path(f.name)
    try:
        shutil.copyfile(path, backup)
        os.replace(candidate, path)
        try:
            updated = write_job(jid, revision=job["revision"] + 1,
                                manual_scale=manual_scale, slicer_input=None)
        except Exception:
            os.replace(backup, path)
            raise
    finally:
        backup.unlink(missing_ok=True)
        candidate.unlink(missing_ok=True)
    old_input = job.get("slicer_input")
    if isinstance(old_input, str) and Path(old_input).name == old_input and old_input != path.name:
        try:
            (path.parent / old_input).unlink(missing_ok=True)
        except OSError:
            pass  # Metadata no longer references this disposable cache.
    shutil.rmtree(job_dir(jid) / "shots", ignore_errors=True)
    return updated


def _scale_reslice(jid: str, job: dict, payload: dict) -> dict:
    _reslice_revision(job, payload)
    axes = {"width": 0, "depth": 1, "height": 2}
    has_maxima = "maxima" in payload
    has_axis = bool(set(payload) & set(axes))
    if has_maxima and has_axis:
        raise HTTPException(422, "cannot provide both axis and maxima")
    if not has_maxima and not has_axis:
        raise HTTPException(422, "provide exactly one of width, depth or height, or maxima")

    if has_maxima:
        if set(payload) != {"revision", "maxima"}:
            raise HTTPException(422, "unexpected fields in payload")
        if not isinstance(payload.get("maxima"), dict) or not payload["maxima"]:
            raise HTTPException(422, "maxima must be a non-empty object")
        path = _canonical_model(jid, job)
        candidate = None
        try:
            size = preview.measure_size(path)
            factor = uniform_max_factor(size, payload["maxima"])
            cumulative = job.get("manual_scale", 1.0) * factor
            if not math.isfinite(cumulative) or cumulative <= 0:
                raise HTTPException(400, "resulting scale is out of range")
            with tempfile.NamedTemporaryFile(dir=path.parent, suffix=path.suffix, delete=False) as f:
                candidate = Path(f.name)
            preview.scale_file(path, factor, candidate)
            size = preview.measure_size(candidate)
            updated = _commit_reslice_geometry(jid, job, path, candidate, cumulative)
            return {"job": jid, "filename": path.name, "factor": factor, "size": size,
                    "revision": updated["revision"], "manual_scale": cumulative, "unit": "millimeter"}
        except (preview.PreviewError, OSError) as exc:
            raise HTTPException(409, f"resize unavailable: {exc}") from exc
        finally:
            if candidate is not None:
                candidate.unlink(missing_ok=True)

    selected = set(payload) - {"revision"}
    if len(selected) != 1 or not selected <= axes.keys():
        raise HTTPException(422, "provide exactly one of width, depth or height")
    axis = next(iter(selected))
    value = payload[axis]
    if type(value) not in (int, float):
        raise HTTPException(422, "size must be a finite positive number")
    try:
        value = float(value)
    except OverflowError:
        raise HTTPException(422, "size must be a finite positive number") from None
    if not math.isfinite(value) or not 0 < value <= 10000:
        raise HTTPException(422, "size must be finite, positive and at most 10000 mm")
    path = _canonical_model(jid, job)
    candidate = None
    try:
        size = preview.measure_size(path)
        current = size[axes[axis]]
        if not math.isfinite(current) or current <= 0:
            raise HTTPException(400, "cannot scale a zero-size model")
        factor = value / current
        cumulative = job.get("manual_scale", 1.0) * factor
        if not math.isfinite(factor) or not 0 < factor <= 100 or not math.isfinite(cumulative) or cumulative <= 0:
            raise HTTPException(400, "resulting scale is out of range")
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=path.suffix, delete=False) as f:
            candidate = Path(f.name)
        preview.scale_file(path, factor, candidate)
        size = preview.measure_size(candidate)
        updated = _commit_reslice_geometry(jid, job, path, candidate, cumulative)
        return {"job": jid, "filename": path.name, "factor": factor, "size": size,
                "revision": updated["revision"], "manual_scale": cumulative, "unit": "millimeter"}
    except (preview.PreviewError, OSError) as exc:
        raise HTTPException(409, f"resize unavailable: {exc}") from exc
    finally:
        if candidate is not None:
            candidate.unlink(missing_ok=True)


@app.post("/api/jobs/{jid}/scale/reset")
def api_scale_reset(jid: str, payload: dict):
    with STAGE_LOCK:
        job = read_job(jid)
        _reslice_revision(job, payload)
        if set(payload) != {"revision"}:
            raise HTTPException(422, "expected revision only")
        path = _canonical_model(jid, job)
        baseline = job_dir(jid) / "baseline"
        if baseline.is_symlink() or not baseline.is_file():
            raise HTTPException(409, "baseline geometry unavailable")
        candidate = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, suffix=path.suffix, delete=False) as f:
                candidate = Path(f.name)
            shutil.copyfile(baseline, candidate)
            # Reset restores the untouched baseline; never inspect the whole multi-plate scene.
            if _multi_plate(job):
                geometry = {"size": None, "preview_available": False, "resize_available": False,
                            "reason": MULTIPLATE_GEOMETRY_REASON}
            else:
                geometry = preview.geometry_capability(candidate)
            updated = _commit_reslice_geometry(jid, job, path, candidate, 1.0)
            result = {"job": jid, "revision": updated["revision"], "manual_scale": 1.0,
                      "size": geometry["size"], "unit": "millimeter"}
            if _multi_plate(job):
                result.update({k: geometry[k] for k in ("preview_available", "resize_available", "reason")})
            return result
        except OSError as exc:
            raise HTTPException(409, f"reset unavailable: {exc}") from exc
        finally:
            if candidate is not None:
                candidate.unlink(missing_ok=True)


@app.get("/api/support-fins")
def api_support_fins():
    """Whether the fins checkbox can be offered — always 200, the page asks."""
    return {"available": supportfins.available(),
            "reason": supportfins.unavailable_reason(),
            "timeout": CONFIG.support_fins_timeout,
            "max_triangles": preview.MAX_TRIANGLES}


@app.get("/api/jobs")
def api_jobs():
    with STAGE_LOCK:
        out = []
        for d in sorted(JOBS.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            meta = d / "job.json"
            if meta.exists():
                try:
                    out.append(_job_capabilities(json.loads(meta.read_text())))
                except json.JSONDecodeError:
                    continue
        return out


@app.get("/api/jobs/{jid}")
def api_job(jid: str):
    with STAGE_LOCK:
        return _job_capabilities(read_job(jid))


@app.get("/api/jobs/{jid}/layers")
def api_job_layers(jid: str):
    job = read_job(jid)
    gcode = gcode_path(jid, job)
    if gcode is None:
        raise HTTPException(409, "not sliced yet")
    layers = inspect_gcode_layers(gcode)
    printer_layer: int | None = None
    printer_file: str | None = None
    try:
        saved = current_client().saved_layer_info()
        printer_layer = saved.get("current_layer")
        printer_file = saved.get("filename")
    except (HTTPException, moonraker.MoonrakerError):
        pass
    return {
        "total_layers": len(layers),
        "layers": [
            {"layer": entry["layer"], "z": entry["z"], "height": entry["height"]}
            for entry in layers
        ],
        "printer_current_layer": printer_layer,
        "printer_file": printer_file,
    }


def _rebased_gcode(
    jid: str,
    job: dict,
    gcode: Path,
    *,
    start_layer: int | None = None,
    start_z: float | None = None,
) -> tuple[Path, dict]:
    stem = job_output_name(job)
    dst_dir = SLICED / jid
    dst_dir.mkdir(parents=True, exist_ok=True)
    tmp = dst_dir / f"{stem}_rebased_tmp.gcode"
    try:
        meta = rebase_gcode_to_bed(gcode, tmp, start_layer=start_layer, start_z=start_z)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    final = dst_dir / f"{stem}_from_layer{meta['start_layer']}_on_bed.gcode"
    tmp.replace(final)
    return final, meta


@app.get("/api/jobs/{jid}/gcode")
def api_gcode(jid: str, from_layer: int | None = None, from_z: float | None = None):
    job = read_job(jid)
    gcode = gcode_path(jid, job)
    if gcode is None:
        raise HTTPException(409, "not sliced yet")
    if from_layer is not None or from_z is not None:
        rebased, meta = _rebased_gcode(
            jid, job, gcode, start_layer=from_layer, start_z=from_z
        )
        return FileResponse(
            rebased,
            media_type="text/plain",
            filename=f"{job_output_name(job)}_from_layer{meta['start_layer']}_on_bed.gcode",
        )
    return FileResponse(
        gcode,
        media_type="text/plain",
        filename=job_output_name(job) + ".gcode",
    )


@app.get("/api/jobs/{jid}/stl")
def api_job_stl(jid: str):
    """The job's STL bytes for the pre-slice viewer. Never the sliced gcode."""
    job = read_job(jid)
    path = job_stl_path(jid, job)
    return FileResponse(path, media_type="model/stl", filename=path.name)


@app.get("/api/jobs/{jid}/3mf")
def api_job_3mf(jid: str):
    """The job's own 3MF archive for the local viewer. Never the sliced gcode."""
    with STAGE_LOCK:
        job = read_job(jid)
        path = job_3mf_path(jid, job)
        try:
            data = preview.snapshot_3mf(path)
        except (preview.PreviewError, OSError) as exc:
            raise HTTPException(409, "this job has no 3MF model") from exc
    return Response(data, media_type="model/3mf",
                    headers={"Content-Disposition": inline_disposition(path.name),
                             "Cache-Control": "no-store"})


@app.post("/api/jobs/{jid}/print")
def api_print(jid: str):
    with STAGE_LOCK:
        job = read_job(jid)
        if job.get("status") != "sliced":
            raise HTTPException(409, f"job is '{job.get('status')}', not sliced")
        gcode = gcode_path(jid, job)
        if gcode is None:
            raise HTTPException(409, "not sliced yet")

        _PRINT_PINS[jid] = _PRINT_PINS.get(jid, 0) + 1
    try:
        client = current_client()
        try:
            info = client.printer_status()
        except moonraker.MoonrakerError as exc:
            raise HTTPException(exc.http_status, str(exc)) from exc
        if info["webhooks"] != "ready":
            raise HTTPException(409, f"klipper not ready: {info['webhooks']}")
        if info["state"] not in ("standby", "complete"):
            raise HTTPException(409, f"printer busy: state={info['state']}")

        remote_name = f"portal_{jid}_{job_output_name(job)}.gcode"[:90]
        try:
            client.upload(gcode, remote_name)
            client.start_print(remote_name)
        except moonraker.MoonrakerError as exc:
            write_job(jid, print_started=False, print_error=str(exc)[-300:])
            raise HTTPException(exc.http_status, str(exc)) from exc

        write_job(jid, printed=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  remote_file=remote_name, print_started=True, print_error=None)
        return {"started": True, "remote_file": remote_name}
    finally:
        with STAGE_LOCK:
            _PRINT_PINS[jid] -= 1
            if not _PRINT_PINS[jid]:
                del _PRINT_PINS[jid]


@app.post("/api/jobs/{jid}/print-from-layer")
def api_print_from_layer(jid: str, body: dict | None = None):
    payload = body if isinstance(body, dict) else {}
    raw_layer = payload.get("layer")
    raw_z = payload.get("z")
    start_layer: int | None = None
    start_z: float | None = None
    if raw_layer is not None:
        if isinstance(raw_layer, bool) or not isinstance(raw_layer, (int, float, str)):
            raise HTTPException(422, "layer must be an integer")
        try:
            start_layer = int(raw_layer)
        except ValueError as exc:
            raise HTTPException(422, "layer must be an integer") from exc
    elif raw_z is not None:
        if isinstance(raw_z, bool) or not isinstance(raw_z, (int, float, str)):
            raise HTTPException(422, "z must be a number")
        try:
            start_z = float(raw_z)
        except ValueError as exc:
            raise HTTPException(422, "z must be a number") from exc

    with STAGE_LOCK:
        job = read_job(jid)
        if job.get("status") != "sliced":
            raise HTTPException(409, f"job is '{job.get('status')}', not sliced")
        gcode = gcode_path(jid, job)
        if gcode is None:
            raise HTTPException(409, "not sliced yet")
        _PRINT_PINS[jid] = _PRINT_PINS.get(jid, 0) + 1
    try:
        client = current_client()
        try:
            info = client.printer_status()
        except moonraker.MoonrakerError as exc:
            raise HTTPException(exc.http_status, str(exc)) from exc
        if info["webhooks"] != "ready":
            raise HTTPException(409, f"klipper not ready: {info['webhooks']}")
        if info["state"] not in ("standby", "complete"):
            raise HTTPException(409, f"printer busy: state={info['state']}")

        if start_layer is None and start_z is None:
            try:
                saved = client.saved_layer_info()
            except moonraker.MoonrakerError as exc:
                raise HTTPException(exc.http_status, str(exc)) from exc
            start_layer = saved.get("current_layer")
            if start_layer is None:
                raise HTTPException(
                    422, "printer has no saved current_layer; specify layer or z"
                )

        rebased, meta = _rebased_gcode(
            jid, job, gcode, start_layer=start_layer, start_z=start_z
        )
        suffix = f"_from_layer{meta['start_layer']}_on_bed.gcode"
        prefix = f"portal_{jid}_{job_output_name(job)}"[: 90 - len(suffix)]
        remote_name = f"{prefix}{suffix}"
        try:
            client.upload(rebased, remote_name)
            client.start_print(remote_name)
        except moonraker.MoonrakerError as exc:
            write_job(jid, print_started=False, print_error=str(exc)[-300:])
            raise HTTPException(exc.http_status, str(exc)) from exc

        write_job(
            jid,
            printed=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            remote_file=remote_name,
            print_started=True,
            print_error=None,
        )
        return {"started": True, "remote_file": remote_name, **meta}
    finally:
        with STAGE_LOCK:
            _PRINT_PINS[jid] -= 1
            if not _PRINT_PINS[jid]:
                del _PRINT_PINS[jid]


@app.delete("/api/jobs")
def api_delete_all_jobs():
    """Bulk cleanup of finished jobs. Every path comes from JOBS itself, never the request."""
    with STAGE_LOCK:
        deleted: list[str] = []
        skipped: list[str] = []
        for d in sorted(JOBS.iterdir()):
            if not d.is_dir() or not JOB_ID_RE.fullmatch(d.name):
                continue
            try:
                status = json.loads((d / "job.json").read_text()).get("status")
            except (OSError, ValueError, AttributeError):
                status = None
            if status in ACTIVE_STATUSES or _PRINT_PINS.get(d.name):
                skipped.append(d.name)
                continue
            shutil.rmtree(d, ignore_errors=True)
            shutil.rmtree(SLICED / d.name, ignore_errors=True)
            deleted.append(d.name)
        return {"deleted": len(deleted), "skipped": len(skipped),
                "deleted_ids": deleted, "skipped_ids": skipped}


@app.delete("/api/jobs/{jid}")
def api_delete(jid: str):
    with STAGE_LOCK:
        job = read_job(jid)
        if job.get("status") in ACTIVE_STATUSES or _PRINT_PINS.get(jid):
            raise HTTPException(409, "job is active or being printed")
        shutil.rmtree(job_dir(jid), ignore_errors=True)
        shutil.rmtree(SLICED / jid, ignore_errors=True)
        return {"deleted": jid}


# ---------------------------------------------------------------- profiles
@app.get("/api/profile")
def api_profile():
    """The imported profile, or however much of it exists — always 200.

    A Printer-only import leaves `process`/`filament` unselected, and a fresh install leaves
    all three so; `imported` is the machine-readable half the UI branches on, and every
    unselected kind reads as null rather than as a preset that does not exist.
    """
    datadir = CONFIG.orca_datadir
    paths = partial_selection()                    # never raises; any kind may be absent
    options = profile_options()
    imported = "machine" in paths
    process = paths.get("process")
    return {
        "imported": imported,
        "source": ("uploaded" if CONFIG.profile_file.exists() else "bundled default")
                  if imported else "none",
        "machine_label": profile_labels().get("machine_label") if imported else None,
        "paths": {k: relative_to_datadir(paths[k]) if k in paths else None
                  for k in PRESET_KINDS},
        "presets": {k: prof.summarise(paths[k], k, datadir) if k in paths else None
                    for k in PRESET_KINDS},
        "options": options,
        # additive: what the slicer will actually use, and whether the generated process
        # preset still matches the options (stale/error instead of a silent wrong slice).
        # Without a process preset there is nothing to derive from, so both read as null.
        "effective": prof.effective_process(process, datadir, options)
                     if process is not None else None,
        "derived": prof.derived_state(process, datadir, options)
                   if process is not None else None,
    }


def selection_from_import(result: dict) -> dict[str, str]:
    """The profile document to persist after an import: what that import just wrote.

    A fresh install has nothing selected, and `machine_slot` would otherwise pick the first
    machine alphabetically once a second bundle is imported, so the import names its own
    machine — plus its first process and filament, which is what the deleted "slot defaults"
    block used to do. `machine_label` is what the profile card shows, and it is not a preset
    slot, so `profile_labels()` keeps it out of the selection.
    """
    rows = [row for row in (result.get("imported") or [])
            if isinstance(row, dict) and not row.get("error")]
    first = {kind: next((row for row in rows if row.get("type") == kind), None)
             for kind in ("machine", "process", "filament")}
    selection = {kind: row["path"] for kind, row in first.items()
                 if row is not None and row.get("path")}
    machine = first["machine"]
    if machine is not None and machine.get("label"):
        selection["machine_label"] = machine["label"]
    return selection


@app.get("/api/profiles")
def api_profiles(machine: str | None = None):
    """Selectable presets per type, with the process list narrowed to one machine.

    ``?machine=<rel>`` is advisory: an unknown value is ignored rather than answered with
    a 400, because the UI asks for the filter while the operator is still typing and a
    hard error there would leave it stuck with no list to render.
    """
    datadir = CONFIG.orca_datadir
    presets = prof.list_presets(datadir)
    target = _preset_path(machine) if machine else None
    # a path that is not a machine preset (a process, a filament, profile.json) would be
    # summarised into a nameless pseudo-machine and hide every non-universal process, so a
    # wrong-typed target counts as "no filter", exactly like an unknown one
    if target is not None and _preset_type(target) != "machine":
        target = None
    if target is not None:
        active_rows: list[dict] = []
        # a partial selection is normal here: with no active process there is simply nothing
        # extra to keep visible, so the picker still renders every preset that exists
        active = partial_selection().get("process")
        if active is not None:
            active_rel = relative_to_datadir(active)
            active_rows = [row for row in presets["process"]
                           if row.get("rel") == active_rel]
        chosen = prof.summarise(target, "machine", datadir)
        presets["process"] = prof.filter_process_by_machine(presets["process"], chosen)
        # the active process stays visible even when the filter would hide it: the picker
        # has to show what the slicer will load, otherwise a switch to a machine with an
        # incompatible preset leaves the operator with no visible selection to fix
        presets["process"] += [row for row in active_rows
                               if row not in presets["process"]]
    return presets


@app.post("/api/profile/upload")
async def api_profile_upload(request: Request, file: UploadFile = File(...)):
    reject_oversize(request, PROFILE_BUNDLE_MAX,
                    f"profile bundle larger than {PROFILE_BUNDLE_MAX // (1024*1024)} MB")
    blob = await file.read()
    if len(blob) > PROFILE_BUNDLE_MAX:
        raise HTTPException(413, "profile bundle larger than 20 MB")
    name = file.filename or "bundle.orca_printer"
    if not name.lower().endswith(PROFILE_BUNDLE_SUFFIXES):
        raise HTTPException(400, "expected an .orca_printer bundle or a preset .json")
    def import_and_select():
        with DERIVED_LOCK:
            # Capture the old selection before import changes the fallback machine slot.
            previous_paths = partial_selection()
            previous = {k: relative_to_datadir(v) for k, v in previous_paths.items()}
            result = prof.import_into(CONFIG.orca_datadir, blob, name, CONFIG.bed_size,
                                      protected=previous_paths)
            result["ok"] = bool(result["imported"])
            if result["imported"]:
                document = read_profile_document()
                chosen = selection_from_import(result)
                if any(row.get("error") for row in result["imported"]):
                    chosen = {}
                    result["notes"].append("Import incomplete; previous selection was not changed. Resolve parents before selecting presets.")
                merged = {**previous, **document, **chosen}
                if chosen and merged.get("machine") and merged.get("process"):
                    try:
                        _reject_unpermitted_pair(chosen, merged)
                    except HTTPException:
                        chosen = {}
                        result["notes"].append("Imported presets were not selected: the resulting machine/process pair is incompatible or incomplete.")
                if not chosen:
                    # Preserve effective fallback slots too, including an absent machine;
                    # otherwise the newly imported machine can become the fallback.
                    for kind in PRESET_KINDS:
                        document.setdefault(kind, previous.get(kind))
                document.update(chosen)
                write_profile_file(document)
            return result
    try:
        return await asyncio.to_thread(import_and_select)
    except prof.ProfileError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/profile/select")
def api_profile_select(body: dict):
    """Switch the global selection, then refresh the derived options preset.

    The old preset's values are the derived file's source, so switching a process without
    regenerating leaves `derived` holding a copy of the process that is no longer selected
    while `derived.stale` still reads false (that flag only compares option fields).
    """
    with DERIVED_LOCK:
        chosen: dict[str, str] = {}
        for kind in ("machine", "process", "filament"):
            rel = _profile_rel(kind, body.get(kind))
            if rel is not None:
                chosen[kind] = rel
        if not chosen:
            raise HTTPException(400, "nothing to select")
        current = partial_selection()
        if "machine" not in current and "machine" not in chosen:
            raise no_printer_profile(["machine"])
        merged = {k: relative_to_datadir(v) for k, v in current.items()}
        merged.update(profile_labels())
        merged.update(chosen)
        # An initial machine can be selected before any process exists.
        if merged.get("machine") and merged.get("process"):
            _reject_unpermitted_pair(chosen, merged)
        write_profile_file(merged)
        write_pairing_back(chosen)
        regenerate_derived(merged)
    return {"ok": True, "active": merged}


@app.post("/api/profile/options")
def api_profile_options(body: dict):
    """Merge a partial set of basic options into profile.json.

    ``options`` is a top-level key outside DEFAULT_PROFILE, so profile_labels() carries it
    through every write of the profile document (select, upload) untouched.
    """
    try:
        update = prof.validate_options(body)
    except prof.ProfileError as exc:
        raise HTTPException(400, str(exc)) from exc
    with DERIVED_LOCK:
        document = read_profile_document()
        merged = {**prof.read_options(document), **update}
        document["options"] = merged
        write_profile_file(document)
        regenerate_derived(document)
    return {"ok": True, "options": merged}


@app.get("/api/settings/slicer")
def api_get_slicer_setting():
    """Return the active default slicer backend and the environment fallback."""
    return {
        "slicer_backend": default_slicer_backend(),
        "env_default": CONFIG.slicer_backend,
        "available": list(SLICER_BACKENDS),
    }


@app.patch("/api/settings/slicer")
def api_set_slicer_setting(body: dict):
    """Persist the default slicer backend ('orca' or 'just-slicer') in profile.json."""
    if not isinstance(body, dict) or "slicer_backend" not in body:
        raise HTTPException(422, "expected slicer_backend")
    backend = _normalise_slicer_backend(body.get("slicer_backend"), allow_none=False)
    with DERIVED_LOCK:
        document = read_profile_document()
        document["slicer_backend"] = backend
        write_profile_file(document)
    return {
        "ok": True,
        "slicer_backend": backend,
        "env_default": CONFIG.slicer_backend,
        "available": list(SLICER_BACKENDS),
    }


@app.get("/api/profile/parent-candidates")
def api_parent_candidates(child: str):
    """List same-name parents. The response never selects or recommends one."""
    with DERIVED_LOCK:
        try:
            ptype = next((part for part in ("machine", "process", "filament") if part in Path(child).parts), None)
            if ptype is None or _preset_path(child) is None:
                raise prof.ProfileError("invalid child preset")
            return prof.list_parent_candidates(CONFIG.orca_datadir / child, ptype, CONFIG.orca_datadir)
        except prof.ProfileError as exc:
            raise HTTPException(400, str(exc)) from exc


@app.put("/api/profile/parent-mappings")
def api_bind_parent(body: dict):
    """Bind one explicit parent edge without changing the active selection."""
    if not isinstance(body, dict) or set(body) != {"child", "candidate", "inherits", "sha256"}:
        raise HTTPException(422, "expected child, candidate, inherits and sha256")
    with DERIVED_LOCK:
        try:
            return prof.bind_parent(CONFIG.orca_datadir, None, body["child"], body["candidate"],
                                    body["inherits"], body["sha256"])
        except prof.ProfileError as exc:
            raise HTTPException(400, str(exc)) from exc


@app.get("/api/presets")
def api_presets(kind: str, machine: str | None = None):
    if kind not in ("machine", "process", "filament"):
        raise HTTPException(400, f"unknown kind '{kind}'")
    datadir = CONFIG.orca_datadir
    presets = prof.list_presets(datadir)
    if kind not in presets:
        raise HTTPException(400, f"unknown kind '{kind}'")
    rows = presets[kind]
    if kind == "process" and machine:
        target = _preset_path(machine)
        if target is not None and _preset_type(target) == "machine":
            chosen = prof.summarise(target, "machine", datadir)
            rows = prof.filter_process_by_machine(rows, chosen)
            active = partial_selection().get("process")
            if active is not None:
                active_rel = relative_to_datadir(active)
                active_rows = [r for r in presets["process"]
                               if r.get("rel") == active_rel]
                rows = rows + [r for r in active_rows if r not in rows]
    out = []
    for row in rows:
        path = _preset_path(row.get("rel"))
        editable = False
        reason = None
        deletable = False
        if path is not None:
            reason = prof.preset_read_only_reason(datadir, path)
            editable = reason is None
            deletable = (kind in ("machine", "process") and editable
                         and path.relative_to(datadir).as_posix()
                         != prof.PORTAL_PROCESS_REL)
        out.append({**row, "editable": editable,
                    "read_only_reason": reason, "deletable": deletable})
    return {"kind": kind, "presets": out}


@app.get("/api/presets/{kind}/{rel:path}")
def api_preset_get(kind: str, rel: str):
    if kind not in ("machine", "process", "filament"):
        raise HTTPException(400, f"unknown kind '{kind}'")
    path = _preset_path(rel)
    if path is None or _preset_type(path) != kind:
        raise HTTPException(404, f"{kind}: '{rel}' is not a preset inside the datadir")
    try:
        return prof.preset_view(CONFIG.orca_datadir, kind, path)
    except (OSError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


def _preset_mutation_locked(func):
    @functools.wraps(func)
    def wrapped(*args, **kwargs):
        with DERIVED_LOCK:
            return func(*args, **kwargs)
    return wrapped


@app.patch("/api/presets/{kind}/{rel:path}")
@_preset_mutation_locked
def api_preset_patch(kind: str, rel: str, body: dict):
    if kind not in ("machine", "process", "filament"):
        raise HTTPException(400, f"unknown kind '{kind}'")
    path = _preset_path(rel)
    if path is None or _preset_type(path) != kind:
        raise HTTPException(404, f"{kind}: '{rel}' is not a preset inside the datadir")
    fields = body.get("fields") if isinstance(body, dict) else None
    if not isinstance(fields, dict):
        raise HTTPException(400, "fields must be an object")
    try:
        return prof.apply_preset_patch(CONFIG.orca_datadir, kind, path, fields)
    except prof.ProfileError as exc:
        raise HTTPException(exc.status, exc.detail) from exc


@app.delete("/api/presets/{kind}/{rel:path}")
@_preset_mutation_locked
def api_preset_delete(kind: str, rel: str):
    if kind not in ("machine", "process"):
        raise HTTPException(405, f"presets of kind '{kind}' cannot be deleted")
    path = _preset_path(rel)
    if path is None or _preset_type(path) != kind:
        raise HTTPException(404, f"{kind}: '{rel}' is not a preset inside the datadir")
    try:
        deleted, cleared = prof.delete_preset(CONFIG.orca_datadir, kind, path)
    except prof.ProfileError as exc:
        raise HTTPException(exc.status, exc.detail) from exc
    # best-effort repair of printers.json pairing slots
    try:
        printers.repair_deleted_presets(
            {d["rel"] for d in deleted}, CONFIG.printers_file, CONFIG.secret_key_file)
    except Exception:
        pass
    return {"deleted": deleted, "cleared": cleared}


# ---------------------------------------------------------------- just-slicer profiles
@app.get("/api/just-slicer/profiles")
def api_just_slicer_profiles():
    """List built-in and user just-slicer profiles, active selection, and field schema."""
    rows = js_prof.list_profiles(CONFIG.data_dir)
    active = active_just_slicer_profile_id()
    items = [
        {
            "id": row["id"],
            "name": row["name"],
            "builtin": row["builtin"],
            "editable": row["editable"],
            "deletable": row["deletable"],
            "read_only_reason": row["read_only_reason"],
            "summary": row["summary"],
        }
        for row in rows
    ]
    return {
        "profiles": items,
        "active": active,
        "schema": js_prof.schema_payload(),
    }


@app.post("/api/just-slicer/profiles", status_code=201)
@_preset_mutation_locked
def api_just_slicer_profile_create(body: dict):
    """Create a new user just-slicer profile (optionally cloned from ``source_id``)."""
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be an object")
    try:
        created = js_prof.create_profile(
            CONFIG.data_dir,
            body.get("name"),
            source_id=body.get("source_id") or None,
            values=body.get("values"),
        )
    except js_prof.JustSlicerProfileError as exc:
        raise HTTPException(exc.status, exc.detail) from exc
    if body.get("select"):
        document = read_profile_document()
        document["just_slicer_profile"] = created["id"]
        write_profile_file(document)
    return {**created, "schema": js_prof.schema_payload()}


@app.post("/api/just-slicer/profiles/select")
@_preset_mutation_locked
def api_just_slicer_profile_select(body: dict):
    """Select the active just-slicer profile (or null/empty to fall back to Orca process preset)."""
    if not isinstance(body, dict) or "id" not in body:
        raise HTTPException(422, "expected id")
    raw_id = body.get("id")
    if raw_id is None or (isinstance(raw_id, str) and not raw_id.strip()):
        selected = None
    elif isinstance(raw_id, str):
        selected = raw_id.strip()
        try:
            js_prof.get_profile(CONFIG.data_dir, selected)
        except js_prof.JustSlicerProfileError as exc:
            raise HTTPException(exc.status, exc.detail) from exc
    else:
        raise HTTPException(400, "id must be a string or null")
    document = read_profile_document()
    if selected is None:
        document.pop("just_slicer_profile", None)
    else:
        document["just_slicer_profile"] = selected
    write_profile_file(document)
    return {"ok": True, "active": selected}


@app.post("/api/just-slicer/profiles/{profile_id}/duplicate", status_code=201)
@_preset_mutation_locked
def api_just_slicer_profile_duplicate(profile_id: str, body: dict | None = None):
    """Duplicate a built-in or user just-slicer profile into a new editable user profile."""
    name = body.get("name") if isinstance(body, dict) else None
    try:
        created = js_prof.duplicate_profile(CONFIG.data_dir, profile_id, name=name)
    except js_prof.JustSlicerProfileError as exc:
        raise HTTPException(exc.status, exc.detail) from exc
    if isinstance(body, dict) and body.get("select"):
        document = read_profile_document()
        document["just_slicer_profile"] = created["id"]
        write_profile_file(document)
    return {**created, "schema": js_prof.schema_payload()}


@app.get("/api/just-slicer/profiles/{profile_id}")
def api_just_slicer_profile_get(profile_id: str):
    """View a single just-slicer profile with all fields and schema."""
    try:
        item = js_prof.get_profile(CONFIG.data_dir, profile_id)
    except js_prof.JustSlicerProfileError as exc:
        raise HTTPException(exc.status, exc.detail) from exc
    return {**item, "schema": js_prof.schema_payload()}


@app.patch("/api/just-slicer/profiles/{profile_id}")
@_preset_mutation_locked
def api_just_slicer_profile_patch(profile_id: str, body: dict):
    """Update a user just-slicer profile's name and/or values."""
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be an object")
    try:
        updated = js_prof.update_profile(
            CONFIG.data_dir,
            profile_id,
            name=body.get("name") if "name" in body else None,
            values=body.get("values") if "values" in body else None,
        )
    except js_prof.JustSlicerProfileError as exc:
        raise HTTPException(exc.status, exc.detail) from exc
    return {**updated, "schema": js_prof.schema_payload()}


@app.delete("/api/just-slicer/profiles/{profile_id}")
@_preset_mutation_locked
def api_just_slicer_profile_delete(profile_id: str):
    """Delete a user just-slicer profile and clear active selection if it was selected."""
    try:
        deleted = js_prof.delete_profile(CONFIG.data_dir, profile_id)
    except js_prof.JustSlicerProfileError as exc:
        raise HTTPException(exc.status, exc.detail) from exc
    cleared = False
    document = read_profile_document()
    if document.get("just_slicer_profile") == profile_id:
        document.pop("just_slicer_profile", None)
        write_profile_file(document)
        cleared = True
    return {"deleted": deleted, "cleared": cleared}
