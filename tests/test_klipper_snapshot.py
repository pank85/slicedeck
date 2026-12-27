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
        "max_accel": 1500.0,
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
    # Without a process preset, speeds are derived from printer max_velocity and capped by it
    assert profile["speed_travel"] == 70.0
    assert profile["speed_infill"] == pytest.approx(56.0)
    assert profile["speed_outer_wall"] == pytest.approx(35.0)
    assert profile["accel_default"] == 1500.0
    assert profile["layer_height"] == 0.24
    assert profile["infill_density"] == pytest.approx(0.2)
    assert profile["enable_support"] is True
    assert profile["wall_loops"] == 3


def test_extract_just_slicer_process_maps_pinned_preset():
    preset = {
        "layer_height": "0.2",
        "initial_layer_print_height": "0.2",
        "wall_loops": "2",
        "line_width": "0.46",
        "outer_wall_line_width": "0.42",
        "top_shell_layers": "4",
        "bottom_shell_layers": "4",
        "top_shell_thickness": "0.8",
        "bottom_shell_thickness": "0",
        "sparse_infill_density": "10%",
        "sparse_infill_pattern": "crosshatch",
        "infill_direction": "45",
        "infill_wall_overlap": "15%",
        "outer_wall_speed": "180",
        "inner_wall_speed": "180",
        "sparse_infill_speed": "250",
        "top_surface_speed": "50",
        "travel_speed": "150",
        "initial_layer_speed": "30",
        "bridge_speed": "100",
        "support_speed": "50",
        "ironing_speed": "20",
        "default_acceleration": "2500",
        "outer_wall_acceleration": "1000",
        "inner_wall_acceleration": "2000",
        "top_surface_acceleration": "2500",
        "travel_acceleration": "2500",
        "initial_layer_acceleration": "500",
        "seam_position": "aligned",
        "skirt_loops": "0",
        "brim_width": "0",
        "enable_support": "0",
    }
    got = main.extract_just_slicer_process(preset)
    assert got["layer_height"] == 0.2
    assert got["first_layer_height"] == 0.2
    assert got["wall_loops"] == 2
    assert got["infill_density"] == pytest.approx(0.10)
    assert got["infill_pattern"] == "lines"
    assert got["infill_wall_overlap"] == pytest.approx(0.46 * 0.15, abs=1e-4)
    assert got["speed_outer_wall"] == 180.0
    assert got["speed_inner_wall"] == 180.0
    assert got["speed_infill"] == 250.0
    assert got["speed_top"] == 50.0
    assert got["speed_travel"] == 150.0
    assert got["speed_first_layer"] == 30.0
    assert got["accel_default"] == 2500.0
    assert got["accel_outer_wall"] == 1000.0
    assert got["accel_inner_wall"] == 2000.0
    assert got["accel_first_layer"] == 500.0
    assert got["seam_position"] == "aligned"
    assert got["skirt_loops"] == 0
    assert got["enable_support"] is False


def test_build_just_slicer_profile_caps_process_speeds_and_accel_and_fallback():
    proc = main.extract_just_slicer_process({
        "layer_height": "0.2",
        "wall_loops": "2",
        "sparse_infill_density": "10%",
        "sparse_infill_pattern": "crosshatch",
        "outer_wall_speed": "180",
        "inner_wall_speed": "180",
        "sparse_infill_speed": "250",
        "top_surface_speed": "50",
        "travel_speed": "300",
        "initial_layer_speed": "30",
        "default_acceleration": "2500",
        "outer_wall_acceleration": "1000",
        "inner_wall_acceleration": "2000",
        "initial_layer_acceleration": "500",
    })
    snap = {"bed_x": 238.0, "bed_y": 239.0, "max_velocity": 250.0, "max_accel": 1000.0}
    prof = main.build_just_slicer_profile(snap, {}, (220.0, 220.0), {}, {}, proc)
    # Preset values preserved and capped by printer limits (NOT hardcoded 40/60/80)
    assert prof["infill_density"] == pytest.approx(0.10)
    assert prof["infill_pattern"] == "lines"
    assert prof["wall_loops"] == 2
    assert prof["speed_outer_wall"] == 180.0
    assert prof["speed_inner_wall"] == 180.0
    assert prof["speed_infill"] == 250.0
    assert prof["speed_travel"] == 250.0  # capped from 300 by max_velocity=250
    assert prof["speed_top"] == 50.0
    assert prof["speed_first_layer"] == 30.0
    assert prof["accel_default"] == 1000.0  # capped from 2500
    assert prof["accel_outer_wall"] == 1000.0
    assert prof["accel_inner_wall"] == 1000.0  # capped from 2000
    assert prof["accel_first_layer"] == 500.0  # below cap, preserved

    # Last-resort fallback speeds ONLY when neither preset nor printer limits exist
    fallback = main.build_just_slicer_profile(None, {}, (220.0, 220.0), {}, {}, {})
    for key, val in main._JUST_SLICER_FALLBACK_SPEEDS.items():
        assert fallback[key] == val
    assert "accel_default" not in fallback


def test_refresh_klipper_snapshot_caches_and_falls_back_when_offline(tmp_path, monkeypatch):
    store = printers.load_printers(tmp_path / "printers.json")
    p = store.add("eder", "http://172.16.0.61:7125", "secret")
    monkeypatch.setattr(main, "STORE", store)

    live_snap = {
        "fetched_at": "2026-12-27T15:00:00+00:00",
        "bed_x": 238.0,
        "bed_y": 239.0,
        "max_velocity": 250.0,
        "max_accel": 1000.0,
    }

    class FakeClientOnline:
        def __init__(self, *args, **kwargs):
            pass

        def klipper_snapshot(self):
            return dict(live_snap)

    class FakeClientOffline:
        def __init__(self, *args, **kwargs):
            pass

        def klipper_snapshot(self):
            raise moonraker.MoonrakerUnreachable("offline")

    monkeypatch.setattr(moonraker, "MoonrakerClient", FakeClientOnline)
    got = main.refresh_klipper_snapshot(p.id)
    assert got == live_snap
    assert store.get_klipper_snapshot(p.id) == live_snap

    # Printer goes offline -> falls back to persisted snapshot in printers.json
    monkeypatch.setattr(moonraker, "MoonrakerClient", FakeClientOffline)
    cached = main.refresh_klipper_snapshot(p.id)
    assert cached == live_snap


def test_config_slicer_backend_validation():
    base = {"MOONRAKER_API_KEY": "abc"}
    assert config.load_config(base).slicer_backend == "orca"
    cfg = config.load_config({**base, "SLICER_BACKEND": "just-slicer", "JUST_SLICER_BIN": "/bin/js"})
    assert cfg.slicer_backend == "just-slicer"
    assert str(cfg.just_slicer_bin) == "/bin/js"
    with pytest.raises(config.ConfigError, match="SLICER_BACKEND"):
        config.load_config({**base, "SLICER_BACKEND": "cura"})


def test_read_print_settings_extracts_safe_keys_only():
    import io
    import json
    import zipfile
    import threemf

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "Metadata/project_settings.config",
            json.dumps({
                "layer_height": "0.16",
                "initial_layer_print_height": "0.24",
                "wall_loops": "4",
                "top_shell_layers": 5,
                "bottom_shell_layers": 4,
                "sparse_infill_density": "25%",
                "sparse_infill_pattern": "gyroid",
                "enable_support": "1",
                "support_threshold_angle": "35",
                "brim_width": "5",
                "skirt_loops": "2",
                # Machine-specific keys must NOT leak through
                "printer_settings_id": "Bambu X1C",
                "nozzle_diameter": ["0.8"],
                "printable_area": ["0x0", "256x0", "256x256", "0x256"],
                "machine_start_gcode": "M104 S999",
            }),
        )
    got = threemf.read_print_settings(buf.getvalue())
    assert got == {
        "layer_height": 0.16,
        "first_layer_height": 0.24,
        "wall_loops": 4,
        "top_shell_layers": 5,
        "bottom_shell_layers": 4,
        "infill_density": pytest.approx(0.25),
        "infill_pattern": "gyroid",
        "enable_support": True,
        "support_threshold_angle": 35.0,
        "brim_width": 5.0,
        "skirt_loops": 2,
    }


def test_build_just_slicer_profile_merges_threemf_with_klipper_precedence():
    snap = {"bed_x": 220.0, "bed_y": 220.0, "nozzle_diameter": 0.4, "max_velocity": 100.0}
    tmf = {"layer_height": 0.16, "infill_density": 0.25, "wall_loops": 4, "enable_support": True}
    opts = {"layer_height": 0.2, "supports": False}
    prof = main.build_just_slicer_profile(snap, opts, (200.0, 200.0), tmf)
    assert prof["bed_x"] == 220.0
    assert prof["nozzle_diameter"] == 0.4
    assert prof["infill_density"] == pytest.approx(0.25)
    assert prof["wall_loops"] == 4
    # Explicit job options override 3MF settings
    assert prof["layer_height"] == 0.2
    assert prof["enable_support"] is False
    # Klipper max_velocity still caps speeds
    assert prof["speed_travel"] == 100.0


def test_slicer_backend_settings_and_precedence(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    profile_file = tmp_path / "profile.json"
    monkeypatch.setattr(main, "CONFIG", config.Config(
        **{**main.CONFIG.__dict__, "profile_file": profile_file, "slicer_backend": "orca"}
    ) if hasattr(main.CONFIG, "__dict__") else main.CONFIG)
    from dataclasses import replace
    monkeypatch.setattr(main, "CONFIG", replace(main.CONFIG, profile_file=profile_file, slicer_backend="orca"))

    client = TestClient(main.app)
    r = client.get("/api/settings/slicer")
    assert r.status_code == 200
    assert r.json()["slicer_backend"] == "orca"

    r = client.patch("/api/settings/slicer", json={"slicer_backend": "just-slicer"})
    assert r.status_code == 200
    assert r.json()["slicer_backend"] == "just-slicer"
    assert main.active_slicer_backend() == "just-slicer"
    assert main.active_slicer_backend({"slicer_backend": "orca"}) == "orca"
    assert main.active_slicer_backend({"slicer_backend": None}) == "just-slicer"

    bad = client.patch("/api/settings/slicer", json={"slicer_backend": "cura"})
    assert bad.status_code == 400


def test_extract_filament_and_merge_with_klipper_precedence():
    preset = {
        "nozzle_temperature": ["245"],
        "nozzle_temperature_initial_layer": ["250"],
        "hot_plate_temp": ["80"],
        "hot_plate_temp_initial_layer": ["85"],
        "filament_density": ["1.27"],
        "filament_flow_ratio": ["0.96"],
        "filament_diameter": ["1.75"],
        "fan_min_speed": ["20"],
        "fan_max_speed": ["50"],
        "close_fan_the_first_x_layers": ["3"],
        "pressure_advance": ["0.08"],
    }
    fil = main.extract_just_slicer_filament(preset)
    assert fil == {
        "nozzle_temp": 245.0,
        "nozzle_temp_first_layer": 250.0,
        "bed_temp": 80.0,
        "bed_temp_first_layer": 85.0,
        "filament_density": 1.27,
        "flow_ratio": 0.96,
        "filament_diameter": 1.75,
        "fan_min": 20.0,
        "fan_max": 50.0,
        "fan_disable_first_layers": 3,
        "pressure_advance": 0.08,
    }
    # Klipper snapshot wins on pressure_advance (calibrated fact)
    prof = main.build_just_slicer_profile({"pressure_advance": 0.04}, {}, (220.0, 220.0), {}, fil)
    assert prof["nozzle_temp"] == 245.0
    assert prof["bed_temp"] == 80.0
    assert prof["flow_ratio"] == 0.96
    assert prof["fan_disable_first_layers"] == 3
    assert prof["pressure_advance"] == 0.04


def test_klipper_macro_detection_and_autowire():
    status = {
        "configfile": {
            "settings": {
                "printer": {"max_velocity": 200.0},
                "gcode_macro PRINT_START": {},
                "gcode_macro PRINT_END": {},
                "gcode_macro BEFORE_LAYER_CHANGE": {},
                "gcode_macro AFTER_LAYER_CHANGE": {},
            }
        }
    }
    snap = moonraker.parse_klipper_snapshot(status, fetched_at="2026-12-26T00:00:00+00:00")
    assert snap["start_macro"] == "PRINT_START"
    assert snap["end_macro"] == "PRINT_END"
    assert snap["before_layer_macro"] == "BEFORE_LAYER_CHANGE"
    assert snap["after_layer_macro"] == "AFTER_LAYER_CHANGE"
    assert snap["has_start_print_macro"] is True
    assert snap["has_end_print_macro"] is True

    prof = main.build_just_slicer_profile(snap, {}, (220.0, 220.0))
    assert prof["start_gcode"] == "PRINT_START BED={bed_temp_first_layer} EXTRUDER={nozzle_temp_first_layer}"
    assert prof["end_gcode"] == "PRINT_END"
    assert prof["before_layer_change_gcode"] == "BEFORE_LAYER_CHANGE LAYER={layer_num} HEIGHT={layer_z}"
    assert prof["after_layer_change_gcode"] == "AFTER_LAYER_CHANGE LAYER={layer_num} HEIGHT={layer_z}"


def test_build_just_slicer_profile_explicit_brim_overrides_zero_process_brim():
    proc_zero = main.extract_just_slicer_process({"brim_width": "0"})
    assert proc_zero["brim_width"] == 0.0

    # Explicit brim=True must set default 5.0mm even when process preset sets brim_width=0.0
    prof_on = main.build_just_slicer_profile({}, {"brim": True}, (220.0, 220.0), {}, {}, proc_zero)
    assert prof_on["brim_width"] == 5.0

    # Explicit brim=True must preserve a positive brim_width from process preset
    proc_pos = main.extract_just_slicer_process({"brim_width": "8"})
    prof_keep = main.build_just_slicer_profile({}, {"brim": True}, (220.0, 220.0), {}, {}, proc_pos)
    assert prof_keep["brim_width"] == 8.0

    # Explicit brim=False still forces brim_width=0.0
    prof_off = main.build_just_slicer_profile({}, {"brim": False}, (220.0, 220.0), {}, {}, proc_pos)
    assert prof_off["brim_width"] == 0.0


