"""Tests for Klipper snapshot extraction, persistence, and just-slicer profile building."""
from __future__ import annotations

import pytest

import config
import main
import moonraker
import printers


def test_parse_klipper_snapshot_full_payload():
    status = {
        "toolhead": {
            "axis_minimum": [-2.0, -5.0, 0.0, 0.0],
            "axis_maximum": [218.0, 215.0, 250.0, 0.0],
            "max_velocity": 300.0,
            "max_accel": 4000.0,
        },
        "extruder": {"pressure_advance": 0.045},
        "configfile": {
            "settings": {
                "printer": {"kinematics": "cartesian", "max_velocity": 250.0},
                "extruder": {
                    "nozzle_diameter": 0.4,
                    "filament_diameter": 1.75,
                    "pressure_advance": 0.02,
                },
                "firmware_retraction": {
                    "retract_length": 0.8,
                    "retract_speed": 40.0,
                    "unretract_speed": 30.0,
                },
                "gcode_macro START_PRINT": {},
            }
        },
    }
    snap = moonraker.parse_klipper_snapshot(status, fetched_at="2026-12-26T00:00:00+00:00")
    assert snap["fetched_at"] == "2026-12-26T00:00:00+00:00"
    assert snap["bed_x"] == 220.0
    assert snap["bed_y"] == 220.0
    assert snap["max_height"] == 250.0
    assert snap["nozzle_diameter"] == 0.4
    assert snap["filament_diameter"] == 1.75
    assert snap["max_velocity"] == 300.0
    assert snap["max_accel"] == 4000.0
    assert snap["pressure_advance"] == 0.045
    assert snap["retraction_length"] == 0.8
    assert snap["retraction_speed"] == 40.0
    assert snap["deretraction_speed"] == 30.0
    assert snap["kinematics"] == "cartesian"
    assert snap["has_start_print_macro"] is True
    assert snap["has_end_print_macro"] is False


def test_parse_klipper_snapshot_stepper_fallback_and_missing_fields():
    status = {
        "configfile": {
            "settings": {
                "stepper_x": {"position_min": 0, "position_max": 235},
                "stepper_y": {"position_min": -10, "position_max": 225},
                "stepper_z": {"position_min": -2, "position_max": 240},
                "printer": {"max_velocity": 180},
            }
        }
    }
    snap = moonraker.parse_klipper_snapshot(status, fetched_at="2026-12-26T00:00:00+00:00")
    assert snap["bed_x"] == 235.0
    assert snap["bed_y"] == 235.0
    assert snap["max_height"] == 240.0
    assert snap["max_velocity"] == 180.0
    assert "nozzle_diameter" not in snap
    assert snap["has_start_print_macro"] is False


def test_printer_store_persists_klipper_snapshot(tmp_path):
    store_path = tmp_path / "printers.json"
    store = printers.load_printers(store_path)
    p = store.add("Ender", "http://printer.local:7125", "secret-key")
    snap = {"fetched_at": "2026-12-26T00:00:00+00:00", "bed_x": 220.0, "max_velocity": 250.0}
    env_snap = {"fetched_at": "2026-12-26T00:01:00+00:00", "bed_x": 300.0}

    assert store.set_klipper_snapshot(p.id, snap) == snap
    assert store.set_klipper_snapshot(printers.ENV_PRINTER_ID, env_snap) == env_snap

    reloaded = printers.load_printers(store_path)
    assert reloaded.get_klipper_snapshot(p.id) == snap
    assert reloaded.get_klipper_snapshot(printers.ENV_PRINTER_ID) == env_snap

    views = reloaded.views(
        printers.SeededPrinter("env", "Env", "http://env:7125", "env-key")
    )
    by_id = {v["id"]: v for v in views}
    assert by_id[p.id]["klipper_snapshot"] == snap
    assert by_id["env"]["klipper_snapshot"] == env_snap

    # Updating name preserves the stored snapshot
    reloaded.update(p.id, name="Ender Renamed")
    assert reloaded.get_klipper_snapshot(p.id) == snap


def test_build_just_slicer_profile_maps_snapshot_and_caps_speeds():
    snap = {
        "bed_x": 235.0,
        "bed_y": 235.0,
        "max_height": 250.0,
        "nozzle_diameter": 0.6,
        "filament_diameter": 1.75,
        "max_velocity": 70.0,
        "pressure_advance": 0.03,
        "retraction_length": 0.6,
    }
    opts = {"layer_height": 0.24, "infill_density": 20, "enable_support": True, "wall_loops": 3}
    profile = main.build_just_slicer_profile(snap, opts, (220.0, 220.0))
    assert profile["flavor"] == "klipper"
    assert profile["bed_x"] == 235.0
    assert profile["nozzle_diameter"] == 0.6
    assert profile["pressure_advance"] == 0.03
    assert profile["retraction_length"] == 0.6
    assert profile["speed_travel"] == 70.0
    assert profile["speed_infill"] == 70.0
    assert profile["speed_outer_wall"] == 40.0
    assert profile["layer_height"] == 0.24
    assert profile["infill_density"] == pytest.approx(0.2)
    assert profile["enable_support"] is True
    assert profile["wall_loops"] == 3


def test_config_slicer_backend_validation():
    base = {"MOONRAKER_API_KEY": "abc"}
    assert config.load_config(base).slicer_backend == "orca"
    cfg = config.load_config({**base, "SLICER_BACKEND": "just-slicer", "JUST_SLICER_BIN": "/bin/js"})
    assert cfg.slicer_backend == "just-slicer"
    assert str(cfg.just_slicer_bin) == "/bin/js"
    with pytest.raises(config.ConfigError, match="SLICER_BACKEND"):
        config.load_config({**base, "SLICER_BACKEND": "cura"})
