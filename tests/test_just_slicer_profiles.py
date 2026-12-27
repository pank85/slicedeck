"""Tests for just-slicer profile storage, API routes, slicing integration, and UI."""
from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path

import pytest

import just_slicer_profiles as js_prof
import main
import printers


@pytest.fixture
def isolated_js(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    jobs_dir = data_dir / "jobs"
    sliced_dir = data_dir / "sliced"
    jobs_dir.mkdir(exist_ok=True)
    sliced_dir.mkdir(exist_ok=True)
    cfg = dataclasses.replace(
        main.CONFIG,
        data_dir=data_dir,
        profile_file=data_dir / "profile.json",
        jobs_dir=jobs_dir,
        sliced_dir=sliced_dir,
    )
    monkeypatch.setattr(main, "CONFIG", cfg)
    monkeypatch.setattr(main, "JOBS", jobs_dir)
    monkeypatch.setattr(main, "SLICED", sliced_dir)
    return data_dir


# ---------------------------------------------------------------- schema & storage
def test_schema_matches_rust_profile_struct():
    profile_rs = Path(__file__).resolve().parent.parent / "slicer/crates/just-slicer-core/src/profile.rs"
    text = profile_rs.read_text(encoding="utf-8")
    struct_body = text.split("pub struct Profile {")[1].split("}")[0]
    rust_fields = set(re.findall(r"pub (\w+):", struct_body))
    py_fields = set(js_prof.SPEC_BY_KEY.keys())
    assert rust_fields == py_fields


def test_validation_ranges_and_percent_mapping():
    vals = js_prof.validate_values({
        "infill_density": "35%",
        "infill_pattern": "triangles",
        "wall_loops": 4,
        "layer_height": 0.16,
        "speed_outer_wall": 120.0,
        "accel_default": 2500.0,
    })
    assert vals["infill_density"] == pytest.approx(0.35)
    assert vals["infill_pattern"] == "triangles"
    assert vals["wall_loops"] == 4
    assert vals["layer_height"] == pytest.approx(0.16)
    assert vals["speed_outer_wall"] == 120.0
    assert vals["accel_default"] == 2500.0

    # 0..1 fraction also accepted
    vals2 = js_prof.validate_values({"infill_density": 0.25})
    assert vals2["infill_density"] == pytest.approx(0.25)

    # All 5 infill patterns accepted
    for pat in ("gyroid", "lines", "grid", "triangles", "concentric"):
        assert js_prof.validate_values({"infill_pattern": pat})["infill_pattern"] == pat

    # Invalid values rejected with 400
    for bad in (
        {"infill_density": 1.5},
        {"infill_density": -0.1},
        {"infill_density": "120%"},
        {"infill_pattern": "honeycomb"},
        {"wall_loops": 0},
        {"wall_loops": 2.5},
        {"layer_height": 0.6, "nozzle_diameter": 0.4},
        {"accel_default": -100},
        {"unknown_key": 1},
    ):
        with pytest.raises(js_prof.JustSlicerProfileError) as exc:
            js_prof.validate_values(bad)
        assert exc.value.status == 400


# ---------------------------------------------------------------- API CRUD & selection
def test_api_just_slicer_profiles_crud_and_selection(client, isolated_js):
    # Initial list has built-in default, active is None
    r = client.get("/api/just-slicer/profiles")
    assert r.status_code == 200
    body = r.json()
    assert body["active"] is None
    assert len(body["profiles"]) == 1
    assert body["profiles"][0]["id"] == "builtin:default"
    assert body["profiles"][0]["builtin"] is True
    assert body["profiles"][0]["editable"] is False
    assert body["profiles"][0]["deletable"] is False
    assert any(f["key"] == "infill_density" and f["type"] == "percent" for f in body["schema"]["fields"])

    # Built-in default is read-only (409 on PATCH and DELETE)
    assert client.patch("/api/just-slicer/profiles/builtin:default", json={"values": {"wall_loops": 5}}).status_code == 409
    assert client.delete("/api/just-slicer/profiles/builtin:default").status_code == 409

    # Create user profile
    r = client.post("/api/just-slicer/profiles", json={
        "name": "Fast PLA 0.20",
        "values": {
            "infill_density": 0.22,
            "infill_pattern": "grid",
            "wall_loops": 4,
            "layer_height": 0.2,
            "speed_outer_wall": 120.0,
            "speed_infill": 200.0,
            "accel_default": 3000.0,
        },
        "select": True,
    })
    assert r.status_code == 201, r.text
    created = r.json()
    pid = created["id"]
    assert created["name"] == "Fast PLA 0.20"
    assert created["editable"] is True
    assert created["deletable"] is True
    assert created["values"]["infill_density"] == pytest.approx(0.22)
    assert created["values"]["infill_pattern"] == "grid"
    assert created["values"]["wall_loops"] == 4

    # Active selection was persisted
    listed = client.get("/api/just-slicer/profiles").json()
    assert listed["active"] == pid
    assert [p["id"] for p in listed["profiles"]] == ["builtin:default", pid]

    # View profile
    got = client.get(f"/api/just-slicer/profiles/{pid}")
    assert got.status_code == 200
    assert got.json()["values"]["speed_infill"] == 200.0

    # Edit user profile
    upd = client.patch(f"/api/just-slicer/profiles/{pid}", json={
        "name": "Fast PLA 0.16",
        "values": {"layer_height": 0.16, "infill_density": "30%", "infill_pattern": "concentric"},
    })
    assert upd.status_code == 200, upd.text
    assert upd.json()["name"] == "Fast PLA 0.16"
    assert upd.json()["values"]["layer_height"] == pytest.approx(0.16)
    assert upd.json()["values"]["infill_density"] == pytest.approx(0.30)
    assert upd.json()["values"]["infill_pattern"] == "concentric"

    # Invalid edit rejected
    bad = client.patch(f"/api/just-slicer/profiles/{pid}", json={"values": {"infill_density": 2.0}})
    assert bad.status_code == 400

    # Duplicate built-in default (copy-on-edit path)
    dup = client.post("/api/just-slicer/profiles/builtin:default/duplicate", json={"name": "Custom Default"})
    assert dup.status_code == 201
    dup_id = dup.json()["id"]
    assert dup.json()["editable"] is True
    assert dup.json()["name"] == "Custom Default"

    # Select duplicate, then clear back to fallback, then select original
    sel = client.post("/api/just-slicer/profiles/select", json={"id": dup_id})
    assert sel.status_code == 200 and sel.json()["active"] == dup_id
    sel_none = client.post("/api/just-slicer/profiles/select", json={"id": None})
    assert sel_none.status_code == 200 and sel_none.json()["active"] is None
    assert client.post("/api/just-slicer/profiles/select", json={"id": "nonexistent"}).status_code == 404

    # Deleting the active profile clears active selection
    client.post("/api/just-slicer/profiles/select", json={"id": pid})
    deleted = client.delete(f"/api/just-slicer/profiles/{pid}")
    assert deleted.status_code == 200
    assert deleted.json()["cleared"] is True
    assert client.get("/api/just-slicer/profiles").json()["active"] is None
    assert client.get(f"/api/just-slicer/profiles/{pid}").status_code == 404


def test_api_just_slicer_profiles_rejects_traversal(client, isolated_js):
    assert client.get("/api/just-slicer/profiles/..%2Fsecret").status_code == 404


# ---------------------------------------------------------------- slicing integration
def test_build_just_slicer_profile_uses_selected_profile_over_orca_and_caps_by_snapshot():
    orca_proc = {
        "layer_height": 0.28,
        "wall_loops": 2,
        "infill_density": 0.10,
        "infill_pattern": "lines",
        "speed_outer_wall": 50.0,
        "speed_infill": 90.0,
    }
    orca_fil = {"nozzle_temp": 195.0, "bed_temp": 55.0}
    selected_js = {
        **js_prof.default_values(),
        "layer_height": 0.16,
        "wall_loops": 5,
        "infill_density": 0.35,
        "infill_pattern": "triangles",
        "nozzle_temp": 225.0,
        "bed_temp": 70.0,
        "speed_outer_wall": 140.0,
        "speed_infill": 300.0,
        "speed_travel": 400.0,
        "accel_default": 4500.0,
        "accel_outer_wall": 1500.0,
    }
    snap = {
        "bed_x": 238.0,
        "bed_y": 239.0,
        "max_height": 250.0,
        "nozzle_diameter": 0.4,
        "pressure_advance": 0.045,
        "max_velocity": 250.0,
        "max_accel": 2000.0,
        "start_macro": "PRINT_START",
    }
    eff = main.build_just_slicer_profile(
        snap,
        {"supports": False, "brim": False},
        (220.0, 220.0),
        {},
        orca_fil,
        orca_proc,
        just_slicer_profile=selected_js,
    )
    # Selected just-slicer profile wins over Orca process & filament presets
    assert eff["layer_height"] == pytest.approx(0.16)
    assert eff["wall_loops"] == 5
    assert eff["infill_density"] == pytest.approx(0.35)
    assert eff["infill_pattern"] == "triangles"
    assert eff["nozzle_temp"] == 225.0
    assert eff["bed_temp"] == 70.0
    # Moonraker snapshot still overrides machine geometry/facts and caps speeds/accels
    assert eff["bed_x"] == 238.0
    assert eff["bed_y"] == 239.0
    assert eff["pressure_advance"] == 0.045
    assert eff["speed_outer_wall"] == 140.0  # below max_velocity
    assert eff["speed_infill"] == 250.0      # capped from 300 by max_velocity=250
    assert eff["speed_travel"] == 250.0      # capped from 400 by max_velocity=250
    assert eff["accel_default"] == 2000.0    # capped from 4500 by max_accel=2000
    assert eff["accel_outer_wall"] == 1500.0 # below max_accel, preserved
    assert eff["start_gcode"].startswith("PRINT_START ")


def test_run_slice_just_slicer_saves_effective_profile_json(isolated_js, monkeypatch):
    # Create and select a custom just-slicer profile
    created = js_prof.create_profile(
        isolated_js,
        "Strong PETG",
        values={
            "layer_height": 0.2,
            "wall_loops": 4,
            "infill_density": 0.40,
            "infill_pattern": "gyroid",
            "speed_infill": 320.0,
            "accel_default": 5000.0,
        },
    )
    main.write_profile_file({"just_slicer_profile": created["id"]})

    # Setup fake active printer with Klipper snapshot
    store = printers.load_printers(isolated_js / "printers.json")
    p = store.add("TestPrinter", "http://127.0.0.1:17125", "key")
    store.set_klipper_snapshot(p.id, {
        "bed_x": 235.0,
        "bed_y": 235.0,
        "max_velocity": 200.0,
        "max_accel": 1800.0,
    })
    monkeypatch.setattr(main, "STORE", store)
    monkeypatch.setattr(main, "SEED", None)
    monkeypatch.setattr(main, "refresh_klipper_snapshot", lambda pid: store.get_klipper_snapshot(pid))

    # Create a fake job dir with a pinned Orca process preset that has DIFFERENT values
    jid = "abcdef012345"
    jdir = isolated_js / "jobs" / jid
    jdir.mkdir(parents=True)
    src = jdir / "cube.stl"
    src.write_bytes(b"solid cube\nendsolid cube\n")
    orca_proc_file = jdir / "process.json"
    orca_proc_file.write_text(json.dumps({
        "layer_height": "0.28",
        "wall_loops": "2",
        "sparse_infill_density": "10%",
        "sparse_infill_pattern": "lines",
    }))
    (jdir / "job.json").write_text(json.dumps({"id": jid, "filename": "cube.stl", "status": "slicing"}))

    # Fake just-slicer subprocess that writes a tiny valid gcode file
    class FakeCompleted:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        out_idx = cmd.index("--output") + 1
        Path(cmd[out_idx]).write_text("; generated by just-slicer\nG28\nG1 X10 Y10 Z0.2 E1\n")
        return FakeCompleted()

    monkeypatch.setattr(main.subprocess, "run", fake_run)

    job = main.read_job(jid)
    main._run_slice_just_slicer(
        jid,
        job,
        jdir,
        src,
        jdir / "out",
        {"process": orca_proc_file},
        {"supports": False, "brim": False},
    )

    saved_profile = json.loads((jdir / "just_slicer_profile.json").read_text(encoding="utf-8"))
    assert saved_profile["infill_density"] == pytest.approx(0.40)
    assert saved_profile["infill_pattern"] == "gyroid"
    assert saved_profile["wall_loops"] == 4
    assert saved_profile["layer_height"] == pytest.approx(0.2)
    assert saved_profile["bed_x"] == 235.0
    assert saved_profile["speed_infill"] == 200.0   # capped by max_velocity
    assert saved_profile["accel_default"] == 1800.0 # capped by max_accel

    updated_job = main.read_job(jid)
    assert updated_job["status"] == "sliced"
    assert updated_job["just_slicer_profile"] == created["id"]

    # Now clear just_slicer_profile -> falls back to Orca process preset
    main.write_profile_file({})
    jid2 = "abcdef012346"
    jdir2 = isolated_js / "jobs" / jid2
    jdir2.mkdir(parents=True)
    src2 = jdir2 / "cube.stl"
    src2.write_bytes(b"solid cube\nendsolid cube\n")
    (jdir2 / "job.json").write_text(json.dumps({"id": jid2, "filename": "cube.stl", "status": "slicing"}))
    main._run_slice_just_slicer(
        jid2,
        main.read_job(jid2),
        jdir2,
        src2,
        jdir2 / "out",
        {"process": orca_proc_file},
        {"supports": False, "brim": False},
    )
    fallback_profile = json.loads((jdir2 / "just_slicer_profile.json").read_text(encoding="utf-8"))
    assert fallback_profile["infill_density"] == pytest.approx(0.10)
    assert fallback_profile["infill_pattern"] == "lines"
    assert fallback_profile["wall_loops"] == 2
    assert fallback_profile["layer_height"] == pytest.approx(0.28)
    assert main.read_job(jid2)["just_slicer_profile"] is None


# ---------------------------------------------------------------- UI DOM & wiring
def test_profiles_ui_has_filter_and_just_slicer_editor(client):
    r = client.get("/")
    assert r.status_code == 200
    page = r.text

    # Filter dropdown with All / Orca / Just-Slicer
    assert 'id="profileSlicerFilter"' in page
    assert '<option value="all">All</option>' in page
    assert '<option value="orca">Orca</option>' in page
    assert '<option value="just-slicer">Just-Slicer</option>' in page

    # Separated Orca and Just-Slicer sections
    assert 'id="orcaProfilesSection"' in page
    assert 'id="justSlicerProfilesSection"' in page
    assert 'id="justSlicerProfilesTitle"' in page

    # Editor controls: active selector, picker, new/duplicate/delete/save/save-as-copy
    for elem_id in (
        "jsActiveProfileSelect",
        "jsActivePill",
        "jsProfileSelect",
        "jsNewBtn",
        "jsDuplicateBtn",
        "jsDeleteBtn",
        "jsReadOnlyNote",
        "jsProfileName",
        "jsProfileForm",
        "jsProfileError",
        "jsSaveBtn",
        "jsSaveCopyBtn",
        "jsResetBtn",
    ):
        assert page.count(f'id="{elem_id}"') == 1, elem_id

    # API routes and percentage mapping wired in JS
    assert '"/api/just-slicer/profiles"' in page
    assert '"/api/just-slicer/profiles/select"' in page
    assert 'spec.type === "percent"' in page
    assert "pct / 100" in page


def test_collect_js_profile_values_omits_empty_number_inputs():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node is unavailable")

    html = (Path(__file__).resolve().parent.parent / "app" / "index.html").read_text(encoding="utf-8")
    m = re.search(r"function collectJsProfileValues\(\)\s*\{.*?\n\}", html, re.S)
    assert m, "collectJsProfileValues() not found in app/index.html"
    fn_src = m.group(0)

    js = f"""
    let jsFieldEls = {{
      infill_density: {{ input: {{ value: "" }}, spec: {{ key: "infill_density", label: "Infill", type: "percent", min: 0, max: 100 }} }},
      top_layers: {{ input: {{ value: "   " }}, spec: {{ key: "top_layers", label: "Top layers", type: "int", min: 0, max: 50 }} }},
      z_hop_height: {{ input: {{ value: "" }}, spec: {{ key: "z_hop_height", label: "Z-hop", type: "float", min: 0, max: 10 }} }},
      brim_width: {{ input: {{ value: "0" }}, spec: {{ key: "brim_width", label: "Brim", type: "float", min: 0, max: 50 }} }},
      wall_loops: {{ input: {{ value: "3" }}, spec: {{ key: "wall_loops", label: "Walls", type: "int", min: 1, max: 20 }} }},
      z_hop: {{ input: {{ value: "true" }}, spec: {{ key: "z_hop", label: "Smart Z-hop", type: "bool" }} }},
      start_gcode: {{ input: {{ value: "" }}, spec: {{ key: "start_gcode", label: "Start", type: "textarea" }} }},
    }};
    {fn_src}
    const out = collectJsProfileValues();
    if ("infill_density" in out) throw new Error("empty percent should be omitted");
    if ("top_layers" in out) throw new Error("blank int should be omitted");
    if ("z_hop_height" in out) throw new Error("empty float should be omitted");
    if (out.brim_width !== 0) throw new Error("explicit 0 should be preserved, got " + out.brim_width);
    if (out.wall_loops !== 3) throw new Error("wall_loops expected 3");
    if (out.z_hop !== true) throw new Error("z_hop expected true");
    if (out.start_gcode !== "") throw new Error("empty textarea should be kept as empty string");
    """
    res = subprocess.run([node, "-e", js], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr

