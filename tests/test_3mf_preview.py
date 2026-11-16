"""The raw 3MF preview endpoint: the job's own archive, bounded and snapshot-safe.

The browser inflates this archive itself, so these tests pin the trust boundary as much
as the happy path: containment, current/original precedence, every archive cap, and the
fact that the response bytes are the ones that were validated — not a later reopen.
"""

import io
import json
import random
import struct
import zipfile
import zlib
from pathlib import Path

import pytest

import main
import preview

NS = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
MODEL = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    f'<model unit="millimeter" xmlns="{NS}"><resources>'
    '<object id="1" type="model"><mesh><vertices>'
    '<vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="0"/>'
    '</vertices><triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh></object>'
    '</resources><build><item objectid="1"/></build></model>'
).encode()
MISSING = "this job has no 3MF model"


def _zip(members, compression=zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as archive:
        for name, blob in members:
            archive.writestr(name, blob)
    return buf.getvalue()


def _archive(**extra) -> bytes:
    members = [(preview.MODEL_MEMBER, MODEL)]
    members += [(name, blob.encode() if isinstance(blob, str) else blob)
                for name, blob in extra.items()]
    return _zip(members)


def _member_headers(blob: bytes, name: str) -> tuple[int, int]:
    """Offsets in synthetic fixtures only; never used to validate product input."""
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        local = archive.getinfo(name).header_offset
    ptr = struct.unpack_from("<I", blob, blob.rindex(b"PK\x05\x06") + 16)[0]
    while ptr < len(blob):
        name_len, extra_len, comment_len = struct.unpack_from("<3H", blob, ptr + 28)
        if blob[ptr + 46:ptr + 46 + name_len].decode() == name:
            return local, ptr
        ptr += 46 + name_len + extra_len + comment_len
    raise AssertionError(f"fixture member not found: {name}")


def _forge_member(blob: bytes, name: str, *, local=None, central=None) -> bytes:
    result = bytearray(blob)
    local_offset, central_offset = _member_headers(blob, name)
    for start, fields, offsets in (
        (local_offset, local, {"flags": 6, "method": 8, "crc": 14, "compressed": 18, "expanded": 22}),
        (central_offset, central, {"flags": 8, "method": 10, "crc": 16, "compressed": 20, "expanded": 24}),
    ):
        for field, value in (fields or {}).items():
            struct.pack_into("<H" if field in ("flags", "method") else "<I",
                             result, start + offsets[field], value)
    return bytes(result)


def _job(jobs_dir: Path, jid: str = "decafbad1234", **fields) -> Path:
    directory = jobs_dir / jid
    (directory / "upload").mkdir(parents=True)
    (directory / "job.json").write_text(json.dumps({"id": jid, **fields}))
    return directory


def _write(directory: Path, name: str, blob: bytes) -> Path:
    path = directory / "upload" / name
    path.write_bytes(blob)
    return path


@pytest.mark.parametrize("status", ["queued", "awaiting_confirm", "sliced"])
def test_3mf_endpoint_returns_the_archive_unchanged(client, jobs_dir, status):
    blob = _archive()
    directory = _job(jobs_dir, status=status, filename="cube.3MF")
    _write(directory, "cube.3MF", blob)

    response = client.get("/api/jobs/decafbad1234/3mf")

    assert response.status_code == 200
    assert response.content == blob
    assert response.headers["content-type"].startswith("model/3mf")
    assert response.headers["content-disposition"] == 'inline; filename="cube.3MF"'
    assert response.headers["cache-control"] == "no-store"


def test_current_3mf_wins_over_the_original(client, jobs_dir):
    current, original = _archive(note="current"), _archive(note="original")
    directory = _job(jobs_dir, status="awaiting_confirm",
                     filename="fins-cube.3mf", original="cube.3mf")
    _write(directory, "fins-cube.3mf", current)
    _write(directory, "cube.3mf", original)

    response = client.get("/api/jobs/decafbad1234/3mf")

    assert response.status_code == 200
    assert response.content == current


def test_missing_current_3mf_fails_closed_instead_of_the_original(client, jobs_dir):
    directory = _job(jobs_dir, status="awaiting_confirm",
                     filename="fins-cube.3MF", original="cube.3mf")
    _write(directory, "cube.3mf", _archive())

    response = client.get("/api/jobs/decafbad1234/3mf")

    assert response.status_code == 409
    assert response.json()["detail"] == MISSING


def test_invalid_current_3mf_fails_closed_instead_of_the_original(client, jobs_dir):
    directory = _job(jobs_dir, status="awaiting_confirm",
                     filename="fins-cube.3mf", original="cube.3mf")
    _write(directory, "fins-cube.3mf", b"not an archive")
    _write(directory, "cube.3mf", _archive())

    response = client.get("/api/jobs/decafbad1234/3mf")

    assert response.status_code == 409
    assert response.json()["detail"] == MISSING


def test_original_3mf_is_used_when_current_model_is_an_stl(client, jobs_dir, cube_stl):
    blob = _archive()
    directory = _job(jobs_dir, status="awaiting_confirm",
                     filename="fins-cube.stl", original="cube.3mf")
    _write(directory, "fins-cube.stl", cube_stl)
    _write(directory, "cube.3mf", blob)

    response = client.get("/api/jobs/decafbad1234/3mf")

    assert response.status_code == 200
    assert response.content == blob


def test_a_job_without_a_3mf_is_refused(client, jobs_dir, cube_stl):
    directory = _job(jobs_dir, status="sliced", filename="cube.stl", original="cube.stl")
    _write(directory, "cube.stl", cube_stl)

    response = client.get("/api/jobs/decafbad1234/3mf")

    assert response.status_code == 409
    assert response.json()["detail"] == MISSING


def test_gcode_renamed_to_3mf_is_refused(client, jobs_dir):
    directory = _job(jobs_dir, status="sliced", filename="cube.3mf")
    _write(directory, "cube.3mf", b"; generated by slicer\nG28\nG1 X1 Y1\n")

    response = client.get("/api/jobs/decafbad1234/3mf")

    assert response.status_code == 409
    assert response.json()["detail"] == MISSING
    assert b"G28" not in response.content


def test_a_symlink_outside_the_upload_is_refused(client, jobs_dir):
    directory = _job(jobs_dir, status="awaiting_confirm", filename="cube.3mf")
    outside = jobs_dir / "secret.3mf"
    outside.write_bytes(_archive())
    (directory / "upload" / "cube.3mf").symlink_to(outside)

    response = client.get("/api/jobs/decafbad1234/3mf")

    assert response.status_code == 409
    assert response.json()["detail"] == MISSING


@pytest.mark.parametrize("jid", ["nothex", "decafbad123"])
def test_unknown_jobs_are_404(client, jid):
    assert client.get(f"/api/jobs/{jid}/3mf").status_code == 404


def test_a_job_without_metadata_is_404(client, jobs_dir):
    (jobs_dir / "decafbad1234" / "upload").mkdir(parents=True)

    assert client.get("/api/jobs/decafbad1234/3mf").status_code == 404


def test_archive_without_a_model_part_is_refused(client, jobs_dir):
    directory = _job(jobs_dir, status="queued", filename="cube.3mf")
    _write(directory, "cube.3mf", _zip([("3D/other.model", MODEL)]))

    response = client.get("/api/jobs/decafbad1234/3mf")

    assert response.status_code == 409
    assert response.json()["detail"] == MISSING


def test_duplicate_member_names_are_refused(client, jobs_dir):
    blob = _zip([(preview.MODEL_MEMBER, MODEL), (preview.MODEL_MEMBER.lower(), MODEL)])
    directory = _job(jobs_dir, status="queued", filename="cube.3mf")
    _write(directory, "cube.3mf", blob)

    response = client.get("/api/jobs/decafbad1234/3mf")

    assert response.status_code == 409
    assert response.json()["detail"] == MISSING


def test_ambiguous_member_names_are_refused(client, jobs_dir):
    blob = _zip([(preview.MODEL_MEMBER, MODEL), ("../escape.model", b"x")])
    directory = _job(jobs_dir, status="queued", filename="cube.3mf")
    _write(directory, "cube.3mf", blob)

    response = client.get("/api/jobs/decafbad1234/3mf")

    assert response.status_code == 409
    assert response.json()["detail"] == MISSING


def test_unsupported_compression_is_refused(client, jobs_dir):
    blob = _zip([(preview.MODEL_MEMBER, MODEL)], compression=zipfile.ZIP_BZIP2)
    directory = _job(jobs_dir, status="queued", filename="cube.3mf")
    _write(directory, "cube.3mf", blob)

    response = client.get("/api/jobs/decafbad1234/3mf")

    assert response.status_code == 409
    assert response.json()["detail"] == MISSING


def test_malformed_model_xml_is_refused(client, jobs_dir):
    directory = _job(jobs_dir, status="queued", filename="cube.3mf")
    _write(directory, "cube.3mf", _zip([(preview.MODEL_MEMBER, b"<model><unclosed>")]))

    response = client.get("/api/jobs/decafbad1234/3mf")

    assert response.status_code == 409
    assert response.json()["detail"] == MISSING


def test_compressed_size_cap_is_enforced(client, jobs_dir, monkeypatch):
    blob = _archive()
    directory = _job(jobs_dir, status="queued", filename="cube.3mf")
    _write(directory, "cube.3mf", blob)
    monkeypatch.setattr(preview, "MAX_BYTES", len(blob) - 1)

    response = client.get("/api/jobs/decafbad1234/3mf")

    assert response.status_code == 409
    assert response.json()["detail"] == MISSING


def test_expanded_member_cap_is_enforced(client, jobs_dir, monkeypatch):
    blob = _archive()
    directory = _job(jobs_dir, status="queued", filename="cube.3mf")
    _write(directory, "cube.3mf", blob)
    monkeypatch.setattr(preview, "MAX_EXPANDED_MEMBER", 32)

    response = client.get("/api/jobs/decafbad1234/3mf")

    assert response.status_code == 409
    assert response.json()["detail"] == MISSING


def test_expanded_total_cap_is_enforced(client, jobs_dir, monkeypatch):
    blob = _archive(note="x" * 1024)
    directory = _job(jobs_dir, status="queued", filename="cube.3mf")
    _write(directory, "cube.3mf", blob)
    monkeypatch.setattr(preview, "MAX_EXPANDED_TOTAL", len(MODEL) + 100)

    response = client.get("/api/jobs/decafbad1234/3mf")

    assert response.status_code == 409
    assert response.json()["detail"] == MISSING


def test_the_response_is_the_validated_snapshot_not_a_reopen(client, jobs_dir, monkeypatch):
    blob = _archive()
    directory = _job(jobs_dir, status="queued", filename="cube.3mf")
    path = _write(directory, "cube.3mf", blob)
    original = preview.snapshot_3mf

    def snapshot_and_replace(target: Path) -> bytes:
        data = original(target)
        target.write_bytes(b"replaced after validation")
        return data

    monkeypatch.setattr(preview, "snapshot_3mf", snapshot_and_replace)

    response = client.get("/api/jobs/decafbad1234/3mf")

    assert response.status_code == 200
    assert response.content == blob
    assert path.read_bytes() == b"replaced after validation"


def test_disposition_cannot_inject_a_header(client, jobs_dir):
    blob = _archive()
    name = 'bad"\r\nSet-Cookie: x.3mf'
    directory = _job(jobs_dir, status="queued", filename=name)
    _write(directory, name, blob)

    response = client.get("/api/jobs/decafbad1234/3mf")

    assert response.status_code == 200
    assert response.content == blob
    disposition = response.headers["content-disposition"]
    assert "\r" not in disposition and "\n" not in disposition
    assert disposition.startswith('inline; filename="')


def test_snapshot_validates_every_member_not_only_the_model(tmp_path, monkeypatch):
    path = tmp_path / "cube.3mf"
    path.write_bytes(_zip([(preview.MODEL_MEMBER, MODEL), ("Metadata/bomb.bin", b"x" * 1024)]))
    monkeypatch.setattr(preview, "MAX_EXPANDED_TOTAL", len(MODEL) + 100)
    with pytest.raises(preview.PreviewError, match="expanded data limit"):
        preview.snapshot_3mf(path)


def test_snapshot_is_bounded_before_reading(tmp_path, monkeypatch):
    path = tmp_path / "cube.3mf"
    path.write_bytes(_archive())
    monkeypatch.setattr(preview, "MAX_BYTES", 8)

    with pytest.raises(preview.PreviewError, match="preview limit"):
        preview.snapshot_3mf(path)


def test_the_stl_endpoint_still_serves_only_stls(client, jobs_dir, cube_stl):
    directory = _job(jobs_dir, status="sliced", filename="cube.stl")
    _write(directory, "cube.stl", cube_stl)
    _write(directory, "cube.3mf", _archive())

    response = client.get("/api/jobs/decafbad1234/stl")

    assert response.status_code == 200
    assert response.content == cube_stl
    assert main.inline_disposition("x") == 'inline; filename="x.3mf"'


@pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
@pytest.mark.parametrize("forge_local", [False, True], ids=["central-only", "both-headers"])
def test_forged_zero_sizes_cannot_hide_actual_expansion(
        client, jobs_dir, monkeypatch, compression, forge_local):
    name = "Metadata/bomb.bin"
    blob = _zip([(preview.MODEL_MEMBER, MODEL), (name, b"x" * 2000)], compression)
    fields = {"crc": 0, "expanded": 0}
    blob = _forge_member(blob, name, central=fields, local=fields if forge_local else None)
    # This is the review reproduction: ZipExtFile hides the actual deflate output.
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        assert archive.read(name) == b""
    monkeypatch.setattr(preview, "MAX_EXPANDED_MEMBER", 1000)
    with pytest.raises(preview.PreviewError,
                       match="expanded data limit" if forge_local else "readable 3MF archive"):
        preview._validate_3mf_bytes(blob, "cube.3mf")
    directory = _job(jobs_dir, filename="cube.3mf")
    _write(directory, "cube.3mf", blob)
    response = client.get("/api/jobs/decafbad1234/3mf")
    assert response.status_code == 409
    assert response.json() == {"detail": MISSING}


@pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
@pytest.mark.parametrize("fields", [
    {"expanded": 0}, {"expanded": 1999}, {"expanded": 2001}, {"crc": 0},
], ids=["zero-size", "short-size", "long-size", "wrong-crc"])
def test_actual_size_and_crc_must_match_even_when_both_headers_agree(compression, fields):
    name = "Metadata/data.bin"
    blob = _zip([(preview.MODEL_MEMBER, MODEL), (name, b"x" * 2000)], compression)
    blob = _forge_member(blob, name, local=fields, central=fields)
    with pytest.raises(preview.PreviewError, match="readable 3MF archive"):
        preview._validate_3mf_bytes(blob, "cube.3mf")


@pytest.mark.parametrize("fields", [
    {"flags": 8}, {"method": zipfile.ZIP_STORED}, {"crc": 0},
    {"compressed": 0}, {"expanded": 0},
], ids=["flags", "method", "crc", "compressed-size", "expanded-size"])
def test_local_and_central_member_fields_must_agree(fields):
    name = "Metadata/data.bin"
    blob = _archive(**{name: b"x" * 100})
    blob = _forge_member(blob, name, local=fields)
    with pytest.raises(preview.PreviewError, match="readable 3MF archive"):
        preview._validate_3mf_bytes(blob, "cube.3mf")


def test_local_and_central_raw_names_must_agree():
    name = "Metadata/data.bin"
    blob = _archive(**{name: b"x"})
    local, _ = _member_headers(blob, name)
    blob = bytearray(blob)
    blob[local + 30] = ord("m")
    with pytest.raises(preview.PreviewError, match="readable 3MF archive"):
        preview._validate_3mf_bytes(bytes(blob), "cube.3mf")


def test_truncated_deflate_is_rejected_even_when_it_emits_the_declared_data():
    name = "Metadata/data.bin"
    blob = _archive(**{name: b"x" * 2000})
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        compressed = archive.getinfo(name).compress_size
    fields = {"compressed": compressed - 1}
    blob = _forge_member(blob, name, local=fields, central=fields)
    with pytest.raises(preview.PreviewError, match="readable 3MF archive"):
        preview._validate_3mf_bytes(blob, "cube.3mf")


@pytest.mark.parametrize("suffix", [b"junk", zlib.compress(b"second stream", wbits=-15)])
def test_deflate_trailing_bytes_and_concatenated_streams_are_rejected(suffix):
    raw = memoryview(zlib.compress(b"first stream", wbits=-15) + suffix)
    with pytest.raises(zipfile.BadZipFile, match="trailing data"):
        list(preview._3mf_member_chunks(raw, zipfile.ZIP_DEFLATED))


@pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_actual_aggregate_expansion_includes_forged_metadata_sizes(monkeypatch, compression):
    name = "Metadata/second.bin"
    blob = _zip([(preview.MODEL_MEMBER, MODEL), ("Metadata/first.bin", b"x" * 600),
                 (name, b"y" * 600)], compression)
    fields = {"expanded": 0, "crc": 0}
    blob = _forge_member(blob, name, local=fields, central=fields)
    monkeypatch.setattr(preview, "MAX_EXPANDED_MEMBER", 1000)
    monkeypatch.setattr(preview, "MAX_EXPANDED_TOTAL", len(MODEL) + 1000)
    # All declared totals and each actual member fit; actual combined output does not.
    with pytest.raises(preview.PreviewError, match="expanded data limit"):
        preview._validate_3mf_bytes(blob, "cube.3mf")


@pytest.mark.parametrize("payload", [b"x" * 196608, random.Random(0).randbytes(196608)],
                         ids=["high-compression", "multi-input-chunk"])
@pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_valid_large_members_are_read_in_bounded_chunks(payload, compression):
    blob = _zip([(preview.MODEL_MEMBER, MODEL), ("Metadata/data.bin", payload)], compression)
    preview._validate_3mf_bytes(blob, "cube.3mf")
    raw = payload if compression == zipfile.ZIP_STORED else zlib.compress(payload, wbits=-15)
    chunks = list(preview._3mf_member_chunks(memoryview(raw), compression))
    assert max(map(len, chunks)) <= 65536
    assert b"".join(chunks) == payload


@pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_streaming_zip_descriptors_are_checked_without_rejecting_valid_archives(compression):
    class Unseekable(io.BytesIO):
        def seek(self, *args):
            raise io.UnsupportedOperation("stream")

    buffer = Unseekable()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        archive.writestr(preview.MODEL_MEMBER, MODEL)
        archive.writestr("Metadata/empty.bin", b"")
    blob = buffer.getvalue()
    preview._validate_3mf_bytes(blob, "cube.3mf")
    descriptor = blob.index(b"PK\x07\x08")
    corrupted = bytearray(blob)
    corrupted[descriptor + 4] ^= 1
    with pytest.raises(preview.PreviewError, match="readable 3MF archive"):
        preview._validate_3mf_bytes(bytes(corrupted), "cube.3mf")


def test_snapshot_validation_holds_stage_lock_but_response_construction_does_not(
        client, jobs_dir, monkeypatch):
    class TrackedLock:
        held = False

        def __enter__(self):
            self.held = True

        def __exit__(self, *args):
            self.held = False

    blob = _archive()
    directory = _job(jobs_dir, filename="cube.3mf")
    _write(directory, "cube.3mf", blob)
    lock = TrackedLock()
    snapshot, response = preview.snapshot_3mf, main.Response

    def locked_snapshot(path):
        assert lock.held
        return snapshot(path)

    def unlocked_response(*args, **kwargs):
        assert not lock.held
        return response(*args, **kwargs)

    monkeypatch.setattr(main, "STAGE_LOCK", lock)
    monkeypatch.setattr(preview, "snapshot_3mf", locked_snapshot)
    monkeypatch.setattr(main, "Response", unlocked_response)
    result = client.get("/api/jobs/decafbad1234/3mf")
    assert result.status_code == 200
    assert result.content == blob
    assert result.headers["cache-control"] == "no-store"
