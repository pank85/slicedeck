"""Just-slicer profile storage, schema, validation, and CRUD operations.

Built-in default profiles are read-only and derived directly from
``slicer/crates/just-slicer-core/src/profile.rs`` (layered with
``slicer/profiles/default.json`` when present). User profiles are stored as flat
JSON files under ``<data_dir>/just-slicer-profiles/<id>.json``.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

import profiles as prof

BUILTIN_DEFAULT_ID = "builtin:default"
BUILTIN_DEFAULT_NAME = "Default (Built-in)"
USER_PROFILES_DIRNAME = "just-slicer-profiles"
MAX_NAME_LEN = 80
MAX_ID_LEN = 64
_USER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

INFILL_PATTERNS = ("gyroid", "lines", "grid", "triangles", "concentric")
FLAVORS = ("klipper", "marlin")
SEAM_POSITIONS = ("aligned", "back", "random", "nearest")
SUPPORT_STYLES = ("grid", "fins")


class JustSlicerProfileError(Exception):
    """Domain error with an HTTP status code."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


# Complete field specification matching slicer/crates/just-slicer-core/src/profile.rs.
# `type`: "float" | "int" | "percent" (stored 0..1, edited 0..100%) | "bool" | "enum" | "textarea"
FIELD_GROUPS: tuple[dict, ...] = (
    {"id": "layers", "label": "Layers & Walls", "open": True},
    {"id": "infill", "label": "Infill", "open": True},
    {"id": "speeds", "label": "Speeds", "open": True},
    {"id": "accels", "label": "Accelerations", "open": False},
    {"id": "filament", "label": "Filament & Cooling", "open": False},
    {"id": "supports", "label": "Supports", "open": False},
    {"id": "adhesion", "label": "Adhesion & Seam", "open": False},
    {"id": "retraction", "label": "Retraction & Z-hop", "open": False},
    {"id": "advanced", "label": "Bridging, Ironing & Misc", "open": False},
    {
        "id": "machine",
        "label": "Machine & G-code",
        "open": False,
        "hint": "Bed size, nozzle, filament diameter, pressure advance, retraction, "
                "max speed/accel, and lifecycle macros are overridden/capped by the "
                "active printer's Moonraker Klipper snapshot at slice time.",
    },
)

FIELD_SPECS: tuple[dict, ...] = (
    # --- Layers & Walls ---
    {"key": "layer_height", "label": "Layer height", "group": "layers", "type": "float",
     "default": 0.2, "min": 0.02, "max": 2.0, "step": 0.02, "unit": "mm"},
    {"key": "first_layer_height", "label": "First layer height", "group": "layers", "type": "float",
     "default": 0.28, "min": 0.02, "max": 2.0, "step": 0.02, "unit": "mm"},
    {"key": "wall_loops", "label": "Wall loops", "group": "layers", "type": "int",
     "default": 3, "min": 1, "max": 50, "step": 1},
    {"key": "line_width", "label": "Line width", "group": "layers", "type": "float",
     "default": 0.45, "min": 0.05, "max": 5.0, "step": 0.01, "unit": "mm"},
    {"key": "outer_wall_line_width", "label": "Outer wall line width", "group": "layers", "type": "float",
     "default": 0.42, "min": 0.05, "max": 5.0, "step": 0.01, "unit": "mm"},
    {"key": "top_shell_layers", "label": "Top shell layers", "group": "layers", "type": "int",
     "default": 4, "min": 0, "max": 100, "step": 1},
    {"key": "bottom_shell_layers", "label": "Bottom shell layers", "group": "layers", "type": "int",
     "default": 3, "min": 0, "max": 100, "step": 1},
    {"key": "top_shell_thickness", "label": "Top shell thickness", "group": "layers", "type": "float",
     "default": 0.8, "min": 0.0, "max": 50.0, "step": 0.1, "unit": "mm"},
    {"key": "bottom_shell_thickness", "label": "Bottom shell thickness", "group": "layers", "type": "float",
     "default": 0.6, "min": 0.0, "max": 50.0, "step": 0.1, "unit": "mm"},

    # --- Infill ---
    {"key": "infill_density", "label": "Infill density", "group": "infill", "type": "percent",
     "default": 0.15, "min": 0.0, "max": 1.0, "step": 1, "unit": "%",
     "hint": "Displayed as 0–100% and stored as 0–1 fraction."},
    {"key": "infill_pattern", "label": "Infill pattern", "group": "infill", "type": "enum",
     "default": "gyroid", "choices": list(INFILL_PATTERNS)},
    {"key": "infill_angle", "label": "Infill angle", "group": "infill", "type": "float",
     "default": 45.0, "min": 0.0, "max": 360.0, "step": 1.0, "unit": "°"},
    {"key": "infill_wall_overlap", "label": "Infill/wall overlap", "group": "infill", "type": "float",
     "default": 0.15, "min": 0.0, "max": 2.0, "step": 0.01, "unit": "mm"},

    # --- Speeds ---
    {"key": "speed_outer_wall", "label": "Outer wall speed", "group": "speeds", "type": "float",
     "default": 40.0, "min": 1.0, "max": 1000.0, "step": 1.0, "unit": "mm/s"},
    {"key": "speed_inner_wall", "label": "Inner wall speed", "group": "speeds", "type": "float",
     "default": 60.0, "min": 1.0, "max": 1000.0, "step": 1.0, "unit": "mm/s"},
    {"key": "speed_infill", "label": "Infill speed", "group": "speeds", "type": "float",
     "default": 80.0, "min": 1.0, "max": 1000.0, "step": 1.0, "unit": "mm/s"},
    {"key": "speed_top", "label": "Top surface speed", "group": "speeds", "type": "float",
     "default": 30.0, "min": 1.0, "max": 1000.0, "step": 1.0, "unit": "mm/s"},
    {"key": "speed_travel", "label": "Travel speed", "group": "speeds", "type": "float",
     "default": 150.0, "min": 1.0, "max": 2000.0, "step": 5.0, "unit": "mm/s"},
    {"key": "speed_first_layer", "label": "First layer speed", "group": "speeds", "type": "float",
     "default": 20.0, "min": 1.0, "max": 500.0, "step": 1.0, "unit": "mm/s"},
    {"key": "speed_bridge", "label": "Bridge speed", "group": "speeds", "type": "float",
     "default": 25.0, "min": 1.0, "max": 500.0, "step": 1.0, "unit": "mm/s"},
    {"key": "speed_support", "label": "Support speed", "group": "speeds", "type": "float",
     "default": 60.0, "min": 1.0, "max": 1000.0, "step": 1.0, "unit": "mm/s"},
    {"key": "speed_ironing", "label": "Ironing speed", "group": "speeds", "type": "float",
     "default": 15.0, "min": 1.0, "max": 500.0, "step": 1.0, "unit": "mm/s"},

    # --- Accelerations (0 = unset / leave firmware default) ---
    {"key": "accel_default", "label": "Default acceleration", "group": "accels", "type": "float",
     "default": 0.0, "min": 0.0, "max": 100000.0, "step": 100.0, "unit": "mm/s²",
     "hint": "0 leaves firmware / Moonraker default."},
    {"key": "accel_outer_wall", "label": "Outer wall acceleration", "group": "accels", "type": "float",
     "default": 0.0, "min": 0.0, "max": 100000.0, "step": 100.0, "unit": "mm/s²"},
    {"key": "accel_inner_wall", "label": "Inner wall acceleration", "group": "accels", "type": "float",
     "default": 0.0, "min": 0.0, "max": 100000.0, "step": 100.0, "unit": "mm/s²"},
    {"key": "accel_infill", "label": "Infill acceleration", "group": "accels", "type": "float",
     "default": 0.0, "min": 0.0, "max": 100000.0, "step": 100.0, "unit": "mm/s²"},
    {"key": "accel_top", "label": "Top surface acceleration", "group": "accels", "type": "float",
     "default": 0.0, "min": 0.0, "max": 100000.0, "step": 100.0, "unit": "mm/s²"},
    {"key": "accel_travel", "label": "Travel acceleration", "group": "accels", "type": "float",
     "default": 0.0, "min": 0.0, "max": 100000.0, "step": 100.0, "unit": "mm/s²"},
    {"key": "accel_first_layer", "label": "First layer acceleration", "group": "accels", "type": "float",
     "default": 0.0, "min": 0.0, "max": 100000.0, "step": 100.0, "unit": "mm/s²"},

    # --- Filament & Cooling ---
    {"key": "nozzle_temp", "label": "Nozzle temperature", "group": "filament", "type": "float",
     "default": 210.0, "min": 0.0, "max": 500.0, "step": 1.0, "unit": "°C"},
    {"key": "nozzle_temp_first_layer", "label": "First layer nozzle temp", "group": "filament", "type": "float",
     "default": 215.0, "min": 0.0, "max": 500.0, "step": 1.0, "unit": "°C"},
    {"key": "bed_temp", "label": "Bed temperature", "group": "filament", "type": "float",
     "default": 60.0, "min": 0.0, "max": 200.0, "step": 1.0, "unit": "°C"},
    {"key": "bed_temp_first_layer", "label": "First layer bed temp", "group": "filament", "type": "float",
     "default": 65.0, "min": 0.0, "max": 200.0, "step": 1.0, "unit": "°C"},
    {"key": "flow_ratio", "label": "Flow ratio", "group": "filament", "type": "float",
     "default": 1.0, "min": 0.1, "max": 3.0, "step": 0.01},
    {"key": "filament_diameter", "label": "Filament diameter", "group": "filament", "type": "float",
     "default": 1.75, "min": 0.5, "max": 5.0, "step": 0.05, "unit": "mm"},
    {"key": "filament_density", "label": "Filament density", "group": "filament", "type": "float",
     "default": 1.24, "min": 0.1, "max": 10.0, "step": 0.01, "unit": "g/cm³"},
    {"key": "fan_min", "label": "Min fan speed", "group": "filament", "type": "float",
     "default": 40.0, "min": 0.0, "max": 100.0, "step": 1.0, "unit": "%"},
    {"key": "fan_max", "label": "Max fan speed", "group": "filament", "type": "float",
     "default": 100.0, "min": 0.0, "max": 100.0, "step": 1.0, "unit": "%"},
    {"key": "fan_disable_first_layers", "label": "Disable fan first layers", "group": "filament", "type": "int",
     "default": 1, "min": 0, "max": 50, "step": 1},
    {"key": "pressure_advance", "label": "Pressure advance", "group": "filament", "type": "float",
     "default": 0.0, "min": 0.0, "max": 2.0, "step": 0.005, "unit": "s"},
    {"key": "min_layer_time", "label": "Min layer time", "group": "filament", "type": "float",
     "default": 8.0, "min": 0.0, "max": 300.0, "step": 0.5, "unit": "s"},
    {"key": "min_print_speed", "label": "Min print speed", "group": "filament", "type": "float",
     "default": 10.0, "min": 1.0, "max": 500.0, "step": 1.0, "unit": "mm/s"},

    # --- Supports ---
    {"key": "enable_support", "label": "Enable supports", "group": "supports", "type": "bool",
     "default": False},
    {"key": "support_style", "label": "Support style", "group": "supports", "type": "enum",
     "default": "grid", "choices": list(SUPPORT_STYLES)},
    {"key": "support_threshold_angle", "label": "Overhang threshold angle", "group": "supports", "type": "float",
     "default": 45.0, "min": 1.0, "max": 89.0, "step": 1.0, "unit": "°"},
    {"key": "support_density", "label": "Support density", "group": "supports", "type": "percent",
     "default": 0.15, "min": 0.0, "max": 1.0, "step": 1, "unit": "%"},
    {"key": "support_line_width", "label": "Support line width", "group": "supports", "type": "float",
     "default": 0.42, "min": 0.05, "max": 5.0, "step": 0.01, "unit": "mm"},
    {"key": "support_top_z_distance", "label": "Top Z distance", "group": "supports", "type": "float",
     "default": 0.2, "min": 0.0, "max": 5.0, "step": 0.02, "unit": "mm"},
    {"key": "support_bottom_z_distance", "label": "Bottom Z distance", "group": "supports", "type": "float",
     "default": 0.2, "min": 0.0, "max": 5.0, "step": 0.02, "unit": "mm"},
    {"key": "support_interface_layers", "label": "Interface layers", "group": "supports", "type": "int",
     "default": 2, "min": 0, "max": 20, "step": 1},
    {"key": "support_interface_density", "label": "Interface density", "group": "supports", "type": "percent",
     "default": 0.6, "min": 0.0, "max": 1.0, "step": 1, "unit": "%"},
    {"key": "support_xy_distance", "label": "XY distance", "group": "supports", "type": "float",
     "default": 0.35, "min": 0.0, "max": 10.0, "step": 0.05, "unit": "mm"},
    {"key": "fin_spacing", "label": "Fin spacing", "group": "supports", "type": "float",
     "default": 3.0, "min": 0.8, "max": 50.0, "step": 0.1, "unit": "mm"},

    # --- Adhesion & Seam ---
    {"key": "brim_width", "label": "Brim width", "group": "adhesion", "type": "float",
     "default": 0.0, "min": 0.0, "max": 50.0, "step": 0.5, "unit": "mm"},
    {"key": "brim_loops", "label": "Brim loops", "group": "adhesion", "type": "int",
     "default": 0, "min": 0, "max": 100, "step": 1},
    {"key": "skirt_loops", "label": "Skirt loops", "group": "adhesion", "type": "int",
     "default": 1, "min": 0, "max": 50, "step": 1},
    {"key": "skirt_distance", "label": "Skirt distance", "group": "adhesion", "type": "float",
     "default": 4.0, "min": 0.0, "max": 100.0, "step": 0.5, "unit": "mm"},
    {"key": "skirt_height_layers", "label": "Skirt height layers", "group": "adhesion", "type": "int",
     "default": 1, "min": 0, "max": 50, "step": 1},
    {"key": "elephant_foot_compensation", "label": "Elephant foot compensation", "group": "adhesion", "type": "float",
     "default": 0.0, "min": 0.0, "max": 2.0, "step": 0.05, "unit": "mm"},
    {"key": "seam_position", "label": "Seam position", "group": "adhesion", "type": "enum",
     "default": "back", "choices": list(SEAM_POSITIONS)},
    {"key": "seam_gap", "label": "Seam gap", "group": "adhesion", "type": "float",
     "default": 0.1, "min": 0.0, "max": 5.0, "step": 0.05, "unit": "mm"},

    # --- Retraction & Z-hop ---
    {"key": "retraction_length", "label": "Retraction length", "group": "retraction", "type": "float",
     "default": 0.8, "min": 0.0, "max": 20.0, "step": 0.1, "unit": "mm"},
    {"key": "retraction_speed", "label": "Retraction speed", "group": "retraction", "type": "float",
     "default": 40.0, "min": 1.0, "max": 300.0, "step": 1.0, "unit": "mm/s"},
    {"key": "deretraction_speed", "label": "Deretraction speed", "group": "retraction", "type": "float",
     "default": 30.0, "min": 1.0, "max": 300.0, "step": 1.0, "unit": "mm/s"},
    {"key": "z_hop", "label": "Smart Z-hop", "group": "retraction", "type": "bool",
     "default": True},
    {"key": "z_hop_height", "label": "Z-hop height", "group": "retraction", "type": "float",
     "default": 0.0, "min": 0.0, "max": 10.0, "step": 0.05, "unit": "mm",
     "hint": "0 = auto clever Z-hop scaled from layer height & nozzle."},
    {"key": "retract_on_layer_change", "label": "Retract on layer change", "group": "retraction", "type": "bool",
     "default": False},

    # --- Bridging, Ironing & Misc ---
    {"key": "bridge_flow", "label": "Bridge flow", "group": "advanced", "type": "float",
     "default": 1.0, "min": 0.1, "max": 3.0, "step": 0.05},
    {"key": "bridge_fan", "label": "Bridge fan speed", "group": "advanced", "type": "float",
     "default": 100.0, "min": 0.0, "max": 100.0, "step": 1.0, "unit": "%"},
    {"key": "overhang_speed_factor", "label": "Overhang speed factor", "group": "advanced", "type": "float",
     "default": 0.6, "min": 0.05, "max": 1.0, "step": 0.05},
    {"key": "ironing", "label": "Ironing", "group": "advanced", "type": "bool",
     "default": False},
    {"key": "ironing_flow", "label": "Ironing flow", "group": "advanced", "type": "float",
     "default": 0.1, "min": 0.0, "max": 1.0, "step": 0.01},
    {"key": "ironing_spacing", "label": "Ironing spacing", "group": "advanced", "type": "float",
     "default": 0.15, "min": 0.01, "max": 2.0, "step": 0.01, "unit": "mm"},
    {"key": "arc_fitting", "label": "Arc fitting (G2/G3)", "group": "advanced", "type": "bool",
     "default": False},
    {"key": "spiral_vase", "label": "Spiral vase mode", "group": "advanced", "type": "bool",
     "default": False},

    # --- Machine & G-code ---
    {"key": "flavor", "label": "G-code flavor", "group": "machine", "type": "enum",
     "default": "klipper", "choices": list(FLAVORS)},
    {"key": "bed_x", "label": "Bed width (X)", "group": "machine", "type": "float",
     "default": 220.0, "min": 10.0, "max": 2000.0, "step": 1.0, "unit": "mm"},
    {"key": "bed_y", "label": "Bed depth (Y)", "group": "machine", "type": "float",
     "default": 220.0, "min": 10.0, "max": 2000.0, "step": 1.0, "unit": "mm"},
    {"key": "max_height", "label": "Max height (Z)", "group": "machine", "type": "float",
     "default": 250.0, "min": 10.0, "max": 2000.0, "step": 1.0, "unit": "mm"},
    {"key": "nozzle_diameter", "label": "Nozzle diameter", "group": "machine", "type": "float",
     "default": 0.4, "min": 0.1, "max": 5.0, "step": 0.05, "unit": "mm"},
    {"key": "start_gcode", "label": "Start G-code", "group": "machine", "type": "textarea",
     "default": "G28\nG1 Z5 F3000"},
    {"key": "end_gcode", "label": "End G-code", "group": "machine", "type": "textarea",
     "default": "M400\nG1 E-4 F2700\nG91\nG1 Z10\nG90\nM104 S0\nM140 S0\nM107\nM84"},
    {"key": "before_layer_change_gcode", "label": "Before layer change G-code", "group": "machine",
     "type": "textarea", "default": ""},
    {"key": "after_layer_change_gcode", "label": "After layer change G-code", "group": "machine",
     "type": "textarea", "default": ""},
)

SPEC_BY_KEY: dict[str, dict] = {spec["key"]: spec for spec in FIELD_SPECS}
PROFILE_KEYS: tuple[str, ...] = tuple(spec["key"] for spec in FIELD_SPECS)


def default_values() -> dict:
    """Return a fresh dict of all Profile defaults from ``just-slicer-core``."""
    return {spec["key"]: spec["default"] for spec in FIELD_SPECS}


def schema_payload() -> dict:
    """Return UI-consumable field groups and field specs."""
    return {
        "groups": [dict(g) for g in FIELD_GROUPS],
        "fields": [dict(s) for s in FIELD_SPECS],
    }


def profiles_dir(data_dir: Path) -> Path:
    return Path(data_dir) / USER_PROFILES_DIRNAME


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    slug = slug[:MAX_ID_LEN].strip("-")
    return slug or "profile"


def _unique_user_id(data_dir: Path, name: str) -> str:
    base = _slugify(name)
    root = profiles_dir(data_dir)
    if not (root / f"{base}.json").exists():
        return base
    for idx in range(2, 1000):
        suffix = f"-{idx}"
        cand = base[: MAX_ID_LEN - len(suffix)].rstrip("-") + suffix
        if not (root / f"{cand}.json").exists():
            return cand
    raise JustSlicerProfileError(409, "could not allocate a unique profile id")


def _validate_name(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise JustSlicerProfileError(400, "profile name is required")
    name = " ".join(raw.strip().split())
    if len(name) > MAX_NAME_LEN:
        raise JustSlicerProfileError(400, f"profile name must be at most {MAX_NAME_LEN} characters")
    return name


def _parse_bool(key: str, value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off"):
            return False
    raise JustSlicerProfileError(400, f"{key}: must be a boolean")


def _parse_float(spec: dict, value: object, *, clamp: bool = False) -> float:
    key = spec["key"]
    if isinstance(value, bool) or value is None:
        raise JustSlicerProfileError(400, f"{key}: must be a number")
    try:
        num = float(str(value).strip() if isinstance(value, str) else value)
    except (TypeError, ValueError):
        raise JustSlicerProfileError(400, f"{key}: must be a number") from None
    if not math.isfinite(num):
        raise JustSlicerProfileError(400, f"{key}: must be a finite number")
    lo, hi = spec.get("min"), spec.get("max")
    if clamp:
        if lo is not None:
            num = max(float(lo), num)
        if hi is not None:
            num = min(float(hi), num)
    else:
        if lo is not None and num < lo:
            raise JustSlicerProfileError(400, f"{key}: must be >= {lo}")
        if hi is not None and num > hi:
            raise JustSlicerProfileError(400, f"{key}: must be <= {hi}")
    return round(num, 6)


def _parse_percent(spec: dict, value: object, *, clamp: bool = False) -> float:
    """Accept either 0..1 fraction or '15%' string (or 0..100 when '%' present)."""
    key = spec["key"]
    if isinstance(value, bool) or value is None:
        raise JustSlicerProfileError(400, f"{key}: must be a fraction (0..1) or percentage")
    is_pct = False
    raw = value
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("%"):
            is_pct = True
            raw = text[:-1].strip()
        else:
            raw = text
    try:
        num = float(raw)
    except (TypeError, ValueError):
        raise JustSlicerProfileError(400, f"{key}: must be a number") from None
    if not math.isfinite(num):
        raise JustSlicerProfileError(400, f"{key}: must be a finite number")
    if is_pct:
        if clamp:
            num = max(0.0, min(100.0, num))
        elif num < 0.0 or num > 100.0:
            raise JustSlicerProfileError(400, f"{key}: percentage must be between 0 and 100")
        frac = num / 100.0
    else:
        if clamp:
            frac = max(0.0, min(1.0, num))
        else:
            if num < 0.0 or num > 1.0:
                raise JustSlicerProfileError(400, f"{key}: must be between 0 and 1")
            frac = num
    return round(frac, 6)


def _parse_int(spec: dict, value: object, *, clamp: bool = False) -> int:
    key = spec["key"]
    if isinstance(value, bool) or value is None:
        raise JustSlicerProfileError(400, f"{key}: must be an integer")
    try:
        if isinstance(value, str):
            text = value.strip()
            num_f = float(text)
        elif isinstance(value, (int, float)):
            num_f = float(value)
        else:
            raise ValueError
    except ValueError:
        raise JustSlicerProfileError(400, f"{key}: must be an integer") from None
    if not math.isfinite(num_f) or num_f != int(num_f):
        raise JustSlicerProfileError(400, f"{key}: must be an integer")
    num = int(num_f)
    lo, hi = spec.get("min"), spec.get("max")
    if clamp:
        if lo is not None:
            num = max(int(lo), num)
        if hi is not None:
            num = min(int(hi), num)
    else:
        if lo is not None and num < lo:
            raise JustSlicerProfileError(400, f"{key}: must be >= {lo}")
        if hi is not None and num > hi:
            raise JustSlicerProfileError(400, f"{key}: must be <= {hi}")
    return num


def _parse_enum(spec: dict, value: object) -> str:
    key = spec["key"]
    if not isinstance(value, str):
        raise JustSlicerProfileError(400, f"{key}: must be a string")
    val = value.strip().lower()
    choices = spec["choices"]
    if val not in choices:
        raise JustSlicerProfileError(400, f"{key}: must be one of {', '.join(choices)}")
    return val


def _parse_textarea(spec: dict, value: object) -> str:
    key = spec["key"]
    if not isinstance(value, str):
        raise JustSlicerProfileError(400, f"{key}: must be a string")
    if len(value) > 16384:
        raise JustSlicerProfileError(400, f"{key}: exceeds maximum length")
    return value


def validate_values(
    updates: object,
    *,
    base: dict | None = None,
    clamp: bool = False,
) -> dict:
    """Validate a partial or full dict of just-slicer profile values and merge over ``base``."""
    if not isinstance(updates, dict):
        raise JustSlicerProfileError(400, "values must be an object")
    unknown = [k for k in updates if k not in SPEC_BY_KEY]
    if unknown:
        raise JustSlicerProfileError(400, f"unknown field(s): {', '.join(sorted(unknown))}")

    merged = dict(base) if base is not None else default_values()
    for key, raw in updates.items():
        spec = SPEC_BY_KEY[key]
        ftype = spec["type"]
        if ftype == "float":
            merged[key] = _parse_float(spec, raw, clamp=clamp)
        elif ftype == "percent":
            merged[key] = _parse_percent(spec, raw, clamp=clamp)
        elif ftype == "int":
            merged[key] = _parse_int(spec, raw, clamp=clamp)
        elif ftype == "bool":
            merged[key] = _parse_bool(key, raw)
        elif ftype == "enum":
            merged[key] = _parse_enum(spec, raw)
        elif ftype == "textarea":
            merged[key] = _parse_textarea(spec, raw)

    # Cross-field check matching Profile::validate() in profile.rs
    if merged["layer_height"] > merged["nozzle_diameter"]:
        if clamp:
            merged["layer_height"] = merged["nozzle_diameter"]
        else:
            raise JustSlicerProfileError(
                400,
                f"layer_height ({merged['layer_height']}) cannot exceed "
                f"nozzle_diameter ({merged['nozzle_diameter']})",
            )
    return merged


def _summary(values: dict) -> dict:
    return {
        "layer_height": values["layer_height"],
        "wall_loops": values["wall_loops"],
        "infill_density": values["infill_density"],
        "infill_pattern": values["infill_pattern"],
        "speed_outer_wall": values["speed_outer_wall"],
        "speed_infill": values["speed_infill"],
    }


def _user_file(data_dir: Path, profile_id: str) -> Path:
    if not isinstance(profile_id, str) or not _USER_ID_RE.fullmatch(profile_id):
        raise JustSlicerProfileError(404, f"just-slicer profile '{profile_id}' not found")
    root = profiles_dir(data_dir).resolve()
    candidate = (root / f"{profile_id}.json").resolve()
    if not candidate.is_relative_to(root):
        raise JustSlicerProfileError(404, f"just-slicer profile '{profile_id}' not found")
    return candidate


def _builtin_profile() -> dict:
    vals = default_values()
    return {
        "id": BUILTIN_DEFAULT_ID,
        "name": BUILTIN_DEFAULT_NAME,
        "builtin": True,
        "editable": False,
        "deletable": False,
        "read_only_reason": "Built-in default profile is read-only. Duplicate or save as copy to edit.",
        "values": vals,
        "summary": _summary(vals),
    }


def _read_user_profile(path: Path) -> dict | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    pid = path.stem
    if not _USER_ID_RE.fullmatch(pid):
        return None
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        name = pid
    known_raw = {k: v for k, v in raw.items() if k in SPEC_BY_KEY}
    try:
        vals = validate_values(known_raw, base=default_values(), clamp=True)
    except JustSlicerProfileError:
        vals = default_values()
    return {
        "id": pid,
        "name": name.strip(),
        "builtin": False,
        "editable": True,
        "deletable": True,
        "read_only_reason": None,
        "values": vals,
        "summary": _summary(vals),
    }


def list_profiles(data_dir: Path) -> list[dict]:
    """Return built-in default followed by user profiles sorted by name."""
    rows: list[dict] = [_builtin_profile()]
    root = profiles_dir(data_dir)
    if root.is_dir():
        user_rows: list[dict] = []
        for path in sorted(root.glob("*.json")):
            if path.is_symlink() or not path.is_file():
                continue
            item = _read_user_profile(path)
            if item is not None:
                user_rows.append(item)
        user_rows.sort(key=lambda r: (r["name"].lower(), r["id"]))
        rows.extend(user_rows)
    return rows


def get_profile(data_dir: Path, profile_id: str) -> dict:
    """Return full profile dict (including values) or raise 404."""
    if profile_id == BUILTIN_DEFAULT_ID:
        return _builtin_profile()
    path = _user_file(data_dir, profile_id)
    if not path.is_file():
        raise JustSlicerProfileError(404, f"just-slicer profile '{profile_id}' not found")
    item = _read_user_profile(path)
    if item is None:
        raise JustSlicerProfileError(404, f"just-slicer profile '{profile_id}' is unreadable")
    return item


def get_profile_values(data_dir: Path, profile_id: str | None) -> dict | None:
    """Return just the Profile values dict for slicing, or None if unset/missing."""
    if not profile_id:
        return None
    try:
        return dict(get_profile(data_dir, profile_id)["values"])
    except JustSlicerProfileError:
        return None


def _write_user_profile(data_dir: Path, profile_id: str, name: str, values: dict) -> dict:
    root = profiles_dir(data_dir)
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{profile_id}.json"
    doc = {"name": name, **values}
    prof.write_json_atomic(path, doc)
    return get_profile(data_dir, profile_id)


def create_profile(
    data_dir: Path,
    name: object,
    *,
    source_id: str | None = None,
    values: object = None,
) -> dict:
    """Create a new user profile, optionally cloned from ``source_id`` with overrides."""
    clean_name = _validate_name(name)
    if source_id:
        base = dict(get_profile(data_dir, source_id)["values"])
    else:
        base = default_values()
    if values is not None:
        merged = validate_values(values, base=base)
    else:
        merged = base
    pid = _unique_user_id(data_dir, clean_name)
    return _write_user_profile(data_dir, pid, clean_name, merged)


def duplicate_profile(data_dir: Path, source_id: str, name: object = None) -> dict:
    """Duplicate an existing built-in or user profile into a new editable user profile."""
    src = get_profile(data_dir, source_id)
    new_name = _validate_name(name) if name is not None and str(name).strip() else f"{src['name']} (copy)"
    if len(new_name) > MAX_NAME_LEN:
        new_name = new_name[:MAX_NAME_LEN].rstrip()
    pid = _unique_user_id(data_dir, new_name)
    return _write_user_profile(data_dir, pid, new_name, dict(src["values"]))


def update_profile(
    data_dir: Path,
    profile_id: str,
    *,
    name: object = None,
    values: object = None,
) -> dict:
    """Update an editable user profile's name and/or values."""
    if profile_id == BUILTIN_DEFAULT_ID:
        raise JustSlicerProfileError(
            409, "Built-in default profile is read-only. Duplicate or save as copy to edit."
        )
    existing = get_profile(data_dir, profile_id)
    if name is None and values is None:
        raise JustSlicerProfileError(400, "nothing to update")
    new_name = _validate_name(name) if name is not None else existing["name"]
    new_values = (
        validate_values(values, base=existing["values"])
        if values is not None
        else dict(existing["values"])
    )
    return _write_user_profile(data_dir, profile_id, new_name, new_values)


def delete_profile(data_dir: Path, profile_id: str) -> dict:
    """Delete a user profile. Built-in profiles cannot be deleted."""
    if profile_id == BUILTIN_DEFAULT_ID:
        raise JustSlicerProfileError(409, "Built-in default profile cannot be deleted")
    existing = get_profile(data_dir, profile_id)
    path = _user_file(data_dir, profile_id)
    path.unlink(missing_ok=True)
    return {"id": existing["id"], "name": existing["name"]}
