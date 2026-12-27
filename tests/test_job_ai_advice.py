"""Read-only job advice endpoint and its boundary with the AI runner."""
import json
import sys
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main


class AdviceError(Exception):
    pass


class AdviceUnavailable(AdviceError):
    pass


@pytest.fixture
def setup_advice(tmp_path, monkeypatch):
    jobs = tmp_path / "jobs"
    job = jobs / "0123456789ab"
    (job / "upload").mkdir(parents=True)
    (job / "upload" / "model.stl").write_text("model")
    (job / "job.json").write_text(json.dumps({
        "id": job.name, "filename": "model.stl", "secret": "do not send",
        "threemf": {"process": "fine", "rewrite": "none", "notes": ["private"]},
    }))
    monkeypatch.setattr(main, "JOBS", jobs)
    monkeypatch.setattr(main.preview, "geometry_capability", lambda path: {"size": [1, 2, 3]})
    monkeypatch.setattr(main.mesh, "analyze_mesh", lambda path: {"triangle_count": 12, "bbox_mm": [1, 2, 3]})
    monkeypatch.setattr(main, "partial_selection", lambda: {"machine": tmp_path / "machine.json"})
    monkeypatch.setattr(main.prof, "summarise", lambda *args: {"name": "machine"})
    monkeypatch.setattr(main.prof, "list_presets", lambda *args: {"process": [{"name": "fine"}]})
    monkeypatch.setattr(main.prof, "filter_process_by_machine", lambda rows, machine: rows)
    monkeypatch.setattr(main.STORE, "selected_id", lambda: "printer")
    monkeypatch.setattr(main.STORE, "get_klipper_snapshot", lambda pid: {"nozzle": 0.4})
    monkeypatch.setattr(main, "current_client", lambda: pytest.fail("printer contacted"))
    calls = []
    def get_advice(context, timeout):
        calls.append((context, timeout))
        return {"advice": "test"}
    runner = SimpleNamespace(get_advice=get_advice, AdviceError=AdviceError,
                             AdviceUnavailable=AdviceUnavailable)
    monkeypatch.setitem(sys.modules, "ai_advice", runner)
    return TestClient(main.app), job, runner, calls


def test_job_ai_advice_context_and_read_only(setup_advice):
    client, job, _, calls = setup_advice
    before = {p.relative_to(job): p.read_bytes() for p in job.rglob("*") if p.is_file()}
    response = client.post(f"/api/jobs/{job.name}/ai-advice", headers={"origin": "http://testserver"})
    assert response.status_code == 200
    assert response.json() == {"advice": "test"}
    context, timeout = calls[0]
    assert context == {"job": {"geometry_mm": [1, 2, 3], "mesh": {"triangle_count": 12, "bbox_mm": [1, 2, 3]}, "threemf": {"process": "fine", "rewrite": "none"}, "options": {}, "support_fins": False, "pending_support_fins": False},
                       "profiles": {"machine": {"name": "machine"}},
                       "compatible_processes": ["fine"], "klipper_snapshot": {"nozzle": 0.4}}
    assert timeout == main.CONFIG.ai_advice_timeout
    assert before == {p.relative_to(job): p.read_bytes() for p in job.rglob("*") if p.is_file()}


def test_job_ai_advice_rejects_origin_and_unknown_job(setup_advice):
    client, job, _, calls = setup_advice
    assert client.post(f"/api/jobs/{job.name}/ai-advice", headers={"origin": "https://evil.test"}).status_code == 403
    assert client.post("/api/jobs/ffffffffffff/ai-advice").status_code == 404
    assert not calls


@pytest.mark.parametrize("error,status,detail", [
    (AdviceUnavailable("private"), 503, "Configure a model in AI Terminal via /login"),
    (AdviceError("private"), 502, "AI advice unavailable"),
])
def test_job_ai_advice_errors(setup_advice, error, status, detail):
    client, job, runner, _ = setup_advice
    def fail(*args, **kwargs):
        raise error
    runner.get_advice = fail
    response = client.post(f"/api/jobs/{job.name}/ai-advice")
    assert response.status_code == status
    assert response.json() == {"detail": detail}


def test_job_ai_advice_real_runner_integration(setup_advice, monkeypatch):
    import importlib.util
    client, job, _, _ = setup_advice
    spec = importlib.util.spec_from_file_location("advice_integration", main.APP_DIR / "ai_advice.py")
    advice = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(advice)
    monkeypatch.setitem(sys.modules, "ai_advice", advice)
    result = {"summary": "ok", "options": {key: False for key in (
        "supports", "brim", "auto_orient", "shrink_to_fit", "support_fins")},
        "suggested_process": None, "preset_notes": [], "warnings": []}
    seen = []
    def run(command, **kwargs):
        seen.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout=json.dumps(result), stderr="")
    monkeypatch.setattr(advice.subprocess, "run", run)
    response = client.post(f"/api/jobs/{job.name}/ai-advice")
    assert response.status_code == 200
    assert response.json() == result
    assert json.loads(seen[0][0][-1])["job"]["geometry_mm"] == [1, 2, 3]
    assert "--no-tools" in seen[0][0]
    assert seen[0][1]["timeout"] == main.CONFIG.ai_advice_timeout


def test_job_ai_advice_mesh_analysis_and_unsupported(setup_advice, monkeypatch):
    import importlib
    from pathlib import Path
    client, job, _, calls = setup_advice
    real_mesh = importlib.reload(main.mesh)
    model = job / "upload" / "model.stl"
    model.write_bytes((Path(__file__).parent / "fixtures" / "cube.stl").read_bytes())
    assert client.post(f"/api/jobs/{job.name}/ai-advice").status_code == 200
    analysis = calls[-1][0]["job"]["mesh"]
    assert analysis["triangle_count"] == 12
    assert analysis["approx_volume_cm3"] == pytest.approx(8)
    assert analysis["bed_contact_ratio"] is not None
    assert analysis["overhang_pct"] is not None
    monkeypatch.setattr(real_mesh, "_ANALYSIS_MAX_BYTES", 1)
    assert client.post(f"/api/jobs/{job.name}/ai-advice").status_code == 200
    assert all(value is None for value in calls[-1][0]["job"]["mesh"].values())
    metadata = json.loads((job / "job.json").read_text())
    metadata["filename"] = "model.3mf"
    (job / "job.json").write_text(json.dumps(metadata))
    (job / "upload" / "model.3mf").write_bytes(b"not a zip")
    assert client.post(f"/api/jobs/{job.name}/ai-advice").status_code == 200
    assert all(value is None for value in calls[-1][0]["job"]["mesh"].values())


def test_job_ai_advice_uses_job_options_and_analyzes_snapshot_outside_lock(setup_advice, monkeypatch):
    client, job, _, calls = setup_advice
    metadata = json.loads((job / "job.json").read_text())
    metadata.update({"profile_snapshot": {"options": {"supports": False}},
                     "pinned_presets": {"options": {"supports": True, "brim": False, "secret": True}},
                     "support_fins": True, "pending_support_fins": True})
    (job / "job.json").write_text(json.dumps(metadata))

    def analyze(path):
        assert not main.STAGE_LOCK._is_owned()
        (job / "upload" / "model.stl").unlink()
        assert path.read_text() == "model"
        return {"bbox_mm": [4, 5, 6]}

    monkeypatch.setattr(main.mesh, "analyze_mesh", analyze)
    monkeypatch.setattr(main.preview, "geometry_capability", lambda path: pytest.fail("redundant preview"))
    assert client.post(f"/api/jobs/{job.name}/ai-advice").status_code == 200
    context = calls[0][0]["job"]
    assert context["geometry_mm"] == [4, 5, 6]
    assert context["options"] == {"supports": True, "brim": False}
    assert context["support_fins"] is True
    assert context["pending_support_fins"] is True


def test_job_ai_advice_3mf_preview_outside_lock(setup_advice, monkeypatch):
    client, job, _, calls = setup_advice
    metadata = json.loads((job / "job.json").read_text())
    metadata["filename"] = "model.3mf"
    (job / "job.json").write_text(json.dumps(metadata))
    (job / "upload" / "model.3mf").write_bytes(b"3mf")

    def geometry(path):
        assert not main.STAGE_LOCK._is_owned()
        assert path.read_bytes() == b"3mf"
        return {"size": [7, 8, 9]}

    monkeypatch.setattr(main.preview, "geometry_capability", geometry)
    monkeypatch.setattr(main.mesh, "analyze_mesh", lambda path: pytest.fail("unsupported mesh analysis"))
    assert client.post(f"/api/jobs/{job.name}/ai-advice").status_code == 200
    assert calls[0][0]["job"]["geometry_mm"] == [7, 8, 9]


def test_job_ai_advice_survives_model_removal_after_open(setup_advice, monkeypatch):
    client, job, _, calls = setup_advice
    temporary_directory = main.tempfile.TemporaryDirectory

    def remove_then_snapshot(*args, **kwargs):
        (job / "upload" / "model.stl").unlink()
        return temporary_directory(*args, **kwargs)

    monkeypatch.setattr(main.tempfile, "TemporaryDirectory", remove_then_snapshot)
    monkeypatch.setattr(main.mesh, "analyze_mesh", lambda path: {"bbox_mm": [1, 2, 3]} if path.read_text() == "model" else {})
    assert client.post(f"/api/jobs/{job.name}/ai-advice").status_code == 200
    assert calls[0][0]["job"]["geometry_mm"] == [1, 2, 3]
