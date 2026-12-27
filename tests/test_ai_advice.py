"""Pi advice subprocess contract and output validation."""
import json
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import ai_advice
import config


@pytest.fixture
def advice():
    return {
        "summary": "Use supports",
        "options": {key: False for key in ("supports", "brim", "auto_orient", "shrink_to_fit", "support_fins")},
        "suggested_process": None,
        "preset_notes": ["Use the default preset"],
        "warnings": [],
    }


def test_get_advice_invocation_and_sanitized_environment(monkeypatch, advice):
    monkeypatch.setenv("MOONRAKER_API_KEY", "secret")
    monkeypatch.setenv("UNRELATED_SECRET", "secret")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", "/tmp/pi")
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, 'Result:\n```json\n' + json.dumps(advice) + '\n```', '')

    monkeypatch.setattr(ai_advice.subprocess, "run", run)
    assert ai_advice.get_advice({"model": "example"}, timeout=3) == advice
    command, kwargs = calls[0]
    assert command[:7] == [ai_advice.PI_BIN, "--print", "--no-session", "--no-tools", "--extension", ai_advice.PI_EXTENSION, "--system-prompt"]
    assert command[-1] == '{"model":"example"}'
    assert kwargs["timeout"] == 3
    assert kwargs["env"]["PI_CODING_AGENT_DIR"] == "/tmp/pi"
    assert set(kwargs["env"]) <= {"PATH", "HOME", "PI_CODING_AGENT_DIR"}


@pytest.mark.parametrize("change", [
    lambda x: x.pop("summary"),
    lambda x: x["options"].update(supports=1),
    lambda x: x.update(warnings="warning"),
    lambda x: x.update(suggested_process=3),
    lambda x: x.update(extra=True),
])
def test_rejects_invalid_json_schema(monkeypatch, advice, change):
    change(advice)
    monkeypatch.setattr(ai_advice.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a[0], 0, json.dumps(advice), ""))
    with pytest.raises(ai_advice.AdviceError, match="invalid advice JSON"):
        ai_advice.get_advice({})


@pytest.mark.parametrize("error,exception", [
    (FileNotFoundError(), ai_advice.AdviceUnavailable),
    (subprocess.TimeoutExpired("pi", 1), ai_advice.AdviceError),
    (OSError("failed"), ai_advice.AdviceError),
])
def test_subprocess_errors(monkeypatch, error, exception):
    def run(*args, **kwargs):
        raise error
    monkeypatch.setattr(ai_advice.subprocess, "run", run)
    with pytest.raises(exception):
        ai_advice.get_advice({})


@pytest.mark.parametrize("stderr,exception", [
    ("No model configured", ai_advice.AdviceUnavailable),
    ("No API key found", ai_advice.AdviceUnavailable),
    ("Something went wrong", ai_advice.AdviceError),
])
def test_failed_process(monkeypatch, stderr, exception):
    monkeypatch.setattr(ai_advice.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", stderr))
    with pytest.raises(exception):
        ai_advice.get_advice({})


def test_limits_concurrent_pi_processes(monkeypatch, advice):
    lock = threading.Lock()
    active = maximum = 0

    def run(command, **kwargs):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return subprocess.CompletedProcess(command, 0, json.dumps(advice), "")

    monkeypatch.setattr(ai_advice.subprocess, "run", run)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len(list(pool.map(ai_advice.get_advice, [{}] * 4))) == 4
    assert maximum == 2


def test_times_out_waiting_for_available_slot(monkeypatch):
    semaphore = threading.BoundedSemaphore(1)
    semaphore.acquire()
    monkeypatch.setattr(ai_advice, "_SEMAPHORE", semaphore)
    called = False

    def run(*args, **kwargs):
        nonlocal called
        called = True

    monkeypatch.setattr(ai_advice.subprocess, "run", run)
    try:
        with pytest.raises(ai_advice.AdviceError, match="timed out waiting"):
            ai_advice.get_advice({}, timeout=0.01)
        assert not called
        assert not semaphore.acquire(blocking=False)
    finally:
        semaphore.release()


def test_parser_handles_deeply_nested_json(advice):
    output = '{"nested":' + '[' * 2000 + '0' + ']' * 2000 + '}'
    with pytest.raises(ai_advice.AdviceError, match="invalid advice JSON"):
        ai_advice._parse_result(output)
    assert ai_advice._parse_result(output + json.dumps(advice)) == advice


def test_parser_limits_output_and_candidates(advice):
    valid = json.dumps(advice)
    assert ai_advice._parse_result("{}" * (ai_advice._MAX_JSON_CANDIDATES - 1) + valid) == advice
    with pytest.raises(ai_advice.AdviceError, match="invalid advice JSON"):
        ai_advice._parse_result("{}" * ai_advice._MAX_JSON_CANDIDATES + valid)
    with pytest.raises(ai_advice.AdviceError, match="invalid advice JSON"):
        ai_advice._parse_result(" " * ai_advice._MAX_OUTPUT_CHARS + valid)


def test_advice_timeout_config():
    assert config.load_config({}, printer_seed_required=False).ai_advice_timeout == 60
    assert config.load_config({"AI_ADVICE_TIMEOUT": "2.5"}, printer_seed_required=False).ai_advice_timeout == 2.5
    for value in ("0", "-1", "nan", "inf", "invalid"):
        with pytest.raises(config.ConfigError, match="AI_ADVICE_TIMEOUT"):
            config.load_config({"AI_ADVICE_TIMEOUT": value}, printer_seed_required=False)
