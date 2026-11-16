"""Offline compatibility and bounds checks for the vendored view3mf parser.

The portal renders 3MF in the browser, so the parser is a trust boundary: it
inflates an uploaded ZIP and hands raw triangle data to WebGL. These tests pin
the approved compatibility ceiling (Prusa colours/paint/volume ranges, generic
default-colour meshes, build transforms), the explicit failures for structures
the parser cannot represent, and the archive/geometry caps that keep a hostile
or broken upload from exhausting the tab. Fixtures are generated here with
``zipfile``; no upstream demo or real model is committed.

Node is the runtime the browser would use. The probe is written to a temporary
directory by pytest so the repository only gains this test module.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import warnings
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "app" / "vendor" / "view3mf"
PARSER = VENDOR / "view3mf-parser.js"
VIEWER = VENDOR / "view3mf-viewer.js"
PANEL = VENDOR / "view3mf-panel.js"
LICENSE = VENDOR / "LICENSE"
NOTICE = VENDOR / "NOTICE"
NODE = shutil.which("node")

NS = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
PINNED = "5e3260fc8183694259ae6d77c6c28ff59f287133"
SOURCE = "https://github.com/Azuzula/view3mf"
MIB = 1024 * 1024

pytestmark = pytest.mark.skipif(NODE is None, reason="node is required to exercise the browser parser")

CUBE_VERTICES = [
    (0, 0, 0), (20, 0, 0), (20, 20, 0), (0, 20, 0),
    (0, 0, 20), (20, 0, 20), (20, 20, 20), (0, 20, 20),
]
CUBE_TRIANGLES = [
    (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
    (0, 1, 5), (0, 5, 4), (1, 2, 6), (1, 6, 5),
    (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7),
]
TRIANGLE = [(0, 0, 0), (1, 0, 0), (0, 1, 0)]

PROBE = r"""
'use strict';
const fs = require('fs');
const path = require('path');
const parserPath = process.argv[2];
const command = process.argv[3];
const file = process.argv[4];
const api = require(parserPath);
const write = value => process.stdout.write(JSON.stringify(value));

async function main(){
  if(command === 'api'){
    require(path.join(path.dirname(parserPath), 'view3mf-viewer.js'));
    require(path.join(path.dirname(parserPath), 'view3mf-panel.js'));
    write({
      limits: api.LIMITS,
      version: api.version,
      viewer: typeof globalThis.View3mf.Viewer,
      panel: typeof globalThis.View3mf.Panel,
      defaults: globalThis.View3mf.DEFAULTS,
    });
    return;
  }

  const buf = fs.readFileSync(file);
  const arrayBuffer = buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength);
  try {
    const model = await api.parse(arrayBuffer, { name: path.basename(file) });
    if(command === 'error'){
      write({ ok:true, code:null, message:'unexpectedly parsed' });
      process.exitCode = 3;
      return;
    }
    write({
      ok:true,
      positions: model.positions.length,
      triangles: model.positions.length / 9,
      bbox: model.bbox,
      palette: model.palette,
      paletteMeta: model.paletteMeta,
      stats: model.stats,
      faceExtruder: Array.from(model.faceExtruder),
    });
  } catch (err) {
    write({ ok:false, code:err.code || null, message:String(err.message) });
    if(command !== 'error') process.exitCode = 4;
  }
}
main().catch(err => {
  write({ fatal:String((err && err.stack) || err) });
  process.exitCode = 5;
});
"""


@pytest.fixture(scope="session")
def probe(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("view3mf-probe") / "probe.cjs"
    path.write_text(PROBE)
    return path


def run_node(probe: Path, command: str, target: Path) -> dict:
    proc = subprocess.run(
        [NODE, str(probe), str(PARSER), command, str(target)],
        capture_output=True, text=True, timeout=300,
    )
    assert proc.returncode == 0, f"node exited {proc.returncode}: {proc.stderr}\n{proc.stdout}"
    return json.loads(proc.stdout)


def parse_ok(probe: Path, path: Path) -> dict:
    payload = run_node(probe, "parse", path)
    assert payload["ok"] is True, payload
    return payload


def parse_error(probe: Path, path: Path) -> str:
    payload = run_node(probe, "error", path)
    assert payload["ok"] is False, payload
    return payload["code"]


# ------------------------------------------------------------------ fixture building
def mesh_object(object_id, vertices, triangles) -> str:
    verts = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in vertices)
    tris = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in triangles)
    return (f'<object id="{object_id}" type="model">'
            f"<mesh><vertices>{verts}</vertices><triangles>{tris}</triangles></mesh></object>")


def model_xml(objects: str, items: str = "", unit: str = "millimeter") -> str:
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            f'<model unit="{unit}" xmlns="{NS}">'
            f"<resources>{objects}</resources>"
            f"<build>{items}</build></model>")


def item(object_id, transform: str | None = None) -> str:
    return (f'<item objectid="{object_id}"'
            + (f' transform="{transform}"' if transform else "")
            + "/>")


def write_3mf(path: Path, model: str, *, members: dict[str, bytes] | None = None,
              compression=zipfile.ZIP_DEFLATED) -> Path:
    with zipfile.ZipFile(path, "w", compression) as archive:
        archive.writestr("3D/3dmodel.model", model)
        for name, data in (members or {}).items():
            archive.writestr(name, data)
    return path


def colour_config(*colours: str) -> bytes:
    return ("extruder_colour = " + ";".join(colours) + "\n").encode()


# ------------------------------------------------------------------ provenance / served assets
def test_vendor_tree_matches_the_pinned_mit_sources():
    assert {p.name for p in VENDOR.iterdir()} == {
        "LICENSE", "NOTICE", "view3mf-panel.js", "view3mf-parser.js", "view3mf-viewer.js",
    }
    upstream = {
        "view3mf-viewer.js": "233a95b5d0c40a3a15bea35d057f09f087c4d7c1005711d043cca3c508d6859e",
        "view3mf-panel.js": "01cbf940bcc0e12dca71f62a6f089fab3e64c1fb9550567db0b821dd4b42cfde",
        "LICENSE": "080deb34ca8e0feb543ac14f102d7c7b11dd3b9b7a52131b6493d425b258dc35",
    }
    for name, digest in upstream.items():
        assert hashlib.sha256((VENDOR / name).read_bytes()).hexdigest() == digest

    # The parser is the one deliberately hardened file, so it must differ.
    parser_digest = hashlib.sha256(PARSER.read_bytes()).hexdigest()
    assert parser_digest != "2d047a238b9eed354d090f9fb596d26813d149bc547139347f0782de7b863d54"

    licence = LICENSE.read_text()
    assert "MIT License" in licence
    assert "Copyright (c) 2026 Azuzula" in licence
    assert "WITHOUT WARRANTY OF ANY KIND" in licence

    notice = NOTICE.read_text()
    assert SOURCE in notice
    assert PINNED in notice
    assert "MIT" in notice
    assert parser_digest in notice
    assert str(PARSER.stat().st_size) in notice


def test_vendor_assets_and_licence_are_served_locally(client):
    for name, expected in {
        "view3mf-parser.js": PARSER,
        "view3mf-viewer.js": VIEWER,
        "view3mf-panel.js": PANEL,
        "LICENSE": LICENSE,
        "NOTICE": NOTICE,
    }.items():
        response = client.get(f"/vendor/view3mf/{name}")
        assert response.status_code == 200, name
        assert response.content == expected.read_bytes(), name
        if name.endswith(".js"):
            assert "javascript" in response.headers["content-type"], name


def test_vendor_javascript_has_no_external_loading_upload_or_telemetry():
    banned = (
        "http://", "https://", "fetch(", "XMLHttpRequest", "WebSocket",
        "sendBeacon", "importScripts", "eval(", "new Function", "<script",
    )
    for path in (PARSER, VIEWER, PANEL):
        source = path.read_text()
        # Namespace identifiers are not network destinations. Keep all loading/
        # execution checks and reject any other URL literal.
        for namespace in (NS,
                          "http://schemas.microsoft.com/3dmanufacturing/production/2015/06",
                          "http://schemas.slic3r.org/3mf/2017/06"):
            source = source.replace(namespace, "")
        for token in banned:
            assert token not in source, f"{path.name} must not contain {token!r}"


def test_parser_exposes_server_aligned_limits(probe):
    payload = run_node(probe, "api", VENDOR)
    assert payload["limits"] == {
        "inputBytes": 32 * MIB,
        "expandedMember": 64 * MIB,
        "expandedTotal": 128 * MIB,
        "members": 4096,
        "triangles": 450_000,
        "vertices": 1_350_000,
        "extruders": 512,
        "coordinate": 1_000_000_000,
    }
    assert payload["viewer"] == "function"
    assert payload["panel"] == "function"
    # The portal constructs the viewer with these safe defaults; no auto-rotation
    # or bed is on unless Task 3 explicitly enables it.
    assert payload["defaults"]["autoRotate"]["enabled"] is False
    assert payload["defaults"]["bed"]["enabled"] is False


# ------------------------------------------------------------------ approved compatibility
def test_direct_cube_bounds_and_triangles(tmp_path, probe):
    model = model_xml(mesh_object(1, CUBE_VERTICES, CUBE_TRIANGLES), item(1))
    result = parse_ok(probe, write_3mf(tmp_path / "cube.3mf", model))

    assert result["triangles"] == 12
    assert result["positions"] == 12 * 9
    assert result["bbox"]["min"] == [0, 0, 0]
    assert result["bbox"]["max"] == [20, 20, 20]
    assert result["bbox"]["size"] == [20, 20, 20]
    assert result["stats"]["total"] == 12
    assert result["stats"]["rendered"] == 12


def test_generic_mesh_uses_default_colour_and_face(tmp_path, probe):
    model = model_xml(mesh_object(1, CUBE_VERTICES, CUBE_TRIANGLES), item(1))
    result = parse_ok(probe, write_3mf(tmp_path / "generic.3mf", model))

    assert result["palette"] == ["#CCCCCC"]
    assert set(result["faceExtruder"]) == {1}
    assert result["stats"]["format"] == "3MF"


def test_prusa_extruder_colours_become_the_palette(tmp_path, probe):
    model = model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1))
    path = write_3mf(
        tmp_path / "palette.3mf", model,
        members={"Metadata/Slic3r_PE.config": colour_config("#ff0000", "#00ff00")},
    )
    result = parse_ok(probe, path)

    assert result["palette"] == ["#FF0000", "#00FF00"]
    assert result["stats"]["extruders"] == 2


def test_brush_paint_selects_a_face_extruder(tmp_path, probe):
    painted = (f'<object id="1" type="model"><mesh><vertices>'
               + "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in TRIANGLE)
               + '</vertices><triangles><triangle v1="0" v2="1" v3="2" '
                 'slic3rpe:mmu_segmentation="8"/></triangles></mesh></object>')
    model = model_xml(painted, item(1))
    path = write_3mf(
        tmp_path / "paint.3mf", model,
        members={"Metadata/Slic3r_PE.config": colour_config("#ff0000", "#00ff00")},
    )
    result = parse_ok(probe, path)

    assert result["stats"]["painted"] == 1
    assert result["stats"]["rendered"] == 1
    assert result["faceExtruder"] == [2]
    assert result["palette"] == ["#FF0000", "#00FF00"]


def test_volume_range_sets_the_default_face_extruder(tmp_path, probe):
    settings = (
        '<?xml version="1.0" encoding="UTF-8"?><config>'
        '<object id="1"><metadata key="name" value="part"/>'
        '<volume firstid="0" lastid="0"><metadata key="extruder" value="2"/></volume>'
        "</object></config>"
    )
    model = model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1))
    path = write_3mf(
        tmp_path / "ranges.3mf", model,
        members={
            "Metadata/Slic3r_PE.config": colour_config("#ff0000", "#00ff00"),
            "Metadata/Slic3r_PE_model.config": settings.encode(),
        },
    )
    result = parse_ok(probe, path)

    assert result["stats"]["painted"] == 0
    assert result["faceExtruder"] == [2]


def test_virtual_extruders_from_full_spectrum_are_labelled(tmp_path, probe):
    spectrum = json.dumps({
        "physical_extruders": [{"id": 1, "color": "#FF0000"}],
        "virtual_extruders": [{
            "id": 2, "color": "#00FF00",
            "components": [{"extruder": 1, "ratio": 0.5}, {"extruder": 1, "ratio": 0.5}],
        }],
    }).encode()
    model = model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1))
    path = write_3mf(
        tmp_path / "spectrum.3mf", model,
        members={
            "Metadata/Slic3r_PE.config": colour_config("#FF0000", "#00FF00"),
            "Metadata/full_spectrum.json": spectrum,
        },
    )
    result = parse_ok(probe, path)

    assert result["palette"] == ["#FF0000", "#00FF00"]
    assert result["paletteMeta"][1]["virtual"] is True
    assert "50 % E1" in result["paletteMeta"][1]["mix"]
    assert result["stats"]["virtual"] == 1


def test_build_translation_moves_the_mesh(tmp_path, probe):
    model = model_xml(
        mesh_object(1, TRIANGLE, [(0, 1, 2)]),
        item(1, "1 0 0 0 1 0 0 0 1 10 20 30"),
    )
    result = parse_ok(probe, write_3mf(tmp_path / "moved.3mf", model))

    assert result["bbox"]["min"] == [10, 20, 30]
    assert result["bbox"]["max"] == [11, 21, 30]


def test_build_rotation_rotates_the_mesh(tmp_path, probe):
    model = model_xml(
        mesh_object(1, TRIANGLE, [(0, 1, 2)]),
        item(1, "0 1 0 -1 0 0 0 0 1 0 0 0"),
    )
    result = parse_ok(probe, write_3mf(tmp_path / "rotated.3mf", model))

    assert result["bbox"]["min"] == [-1, 0, 0]
    assert result["bbox"]["max"] == [0, 1, 0]


def test_inch_models_are_scaled_to_millimetres(tmp_path, probe):
    model = model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1), unit="inch")
    result = parse_ok(probe, write_3mf(tmp_path / "inch.3mf", model))

    assert result["bbox"]["max"][0] == pytest.approx(25.4)
    assert result["bbox"]["max"][1] == pytest.approx(25.4)


# ------------------------------------------------------------------ explicit unsupported ceiling
@pytest.mark.parametrize("unit", ["millimeter", "inch"])
def test_real_scale_output_is_browser_readable(tmp_path, probe, unit):
    from app.preview import scale_file

    model = model_xml(
        mesh_object(1, CUBE_VERTICES, CUBE_TRIANGLES),
        item(1, "0 1 0 -1 0 0 0 0 1 10 20 30"), unit=unit,
    )
    original = write_3mf(tmp_path / "original.3mf", model)
    before = parse_ok(probe, original)
    scaled = tmp_path / "scaled.3mf"
    scale_file(original, 2, scaled)
    with zipfile.ZipFile(scaled) as archive:
        xml = archive.read("3D/3dmodel.model")
    assert b":model" in xml and b":vertex" in xml
    after = parse_ok(probe, scaled)
    assert before["triangles"] == after["triangles"] == 12
    assert before["palette"] == after["palette"] == ["#CCCCCC"]
    for key in ("min", "max", "size"):
        assert after["bbox"][key] == pytest.approx([2 * v for v in before["bbox"][key]])


@pytest.mark.parametrize(("code", "faces"), [("8", [2]), ("00003", [1, 1, 1, 1])])
def test_real_scale_output_preserves_namespaced_paint(tmp_path, probe, code, faces):
    from app.preview import scale_file

    obj = mesh_object(1, TRIANGLE, [(0, 1, 2)]).replace(
        'v3="2"', f'v3="2" slic3rpe:mmu_segmentation="{code}"')
    model = model_xml(obj, item(1)).replace(
        "<model ", '<model xmlns:slic3rpe="http://schemas.slic3r.org/3mf/2017/06" ')
    original = write_3mf(tmp_path / "paint.3mf", model)
    scaled = tmp_path / "scaled.3mf"
    scale_file(original, 2, scaled)
    before, after = parse_ok(probe, original), parse_ok(probe, scaled)
    assert before["faceExtruder"] == after["faceExtruder"] == faces
    assert after["stats"]["painted"] == 1
    assert after["stats"]["rendered"] == len(faces)
    assert after["bbox"]["size"] == [2, 2, 0]


def test_mixed_root_bound_core_prefixes_keep_namespace_identity(tmp_path, probe):
    model = model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1))
    model = model.replace("<model ", f'<model xmlns:c="{NS}" xmlns:other="{NS}" ')
    model = model.replace("<vertex ", "<c:vertex ").replace("<item ", "<other:item ")
    model = model.replace("<mesh>", '<mesh><!-- name="A &amp; B" --><![CDATA[irrelevant]]>')
    assert parse_ok(probe, write_3mf(tmp_path / "mixed.3mf", model))["bbox"]["size"] == [1, 1, 0]


@pytest.mark.parametrize(("objects", "items", "unit", "members", "code"), [
    (mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1) + item(1), "millimeter", {},
     "VIEW3MF_UNSUPPORTED_INSTANCES"),
    (mesh_object(1, TRIANGLE, [(0, 1, 2)]) +
     '<object id="2"><components><component objectid="1"/></components></object>',
     item(2), "millimeter", {}, "VIEW3MF_UNSUPPORTED_COMPONENTS"),
    ('<object id="1"><components><component objectid="2" prod:path="/3D/other.model"/>'
     '</components></object>', item(1), "millimeter", {}, "VIEW3MF_UNSUPPORTED_EXTERNAL_PARTS"),
    (mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1), "millimeter",
     {"3D/other.model": b"<model/>"}, "VIEW3MF_UNSUPPORTED_MODEL_PARTS"),
    (mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1, "1 2"), "millimeter", {},
     "VIEW3MF_INVALID_TRANSFORM"),
    (mesh_object(1, TRIANGLE, [(0, 1, 7)]), item(1), "millimeter", {},
     "VIEW3MF_INVALID_GEOMETRY"),
    (mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1), "furlong", {},
     "VIEW3MF_UNSUPPORTED_UNIT"),
])
def test_prefixed_core_keeps_fail_closed_guards(tmp_path, probe, objects, items, unit, members, code):
    model = model_xml(objects, items, unit).replace(
        "<model ", '<model xmlns:prod="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" ')
    prefixed = ET.tostring(ET.fromstring(model), encoding="unicode")
    path = write_3mf(tmp_path / "prefixed.3mf", prefixed, members=members)
    assert parse_error(probe, path) == code


@pytest.mark.parametrize("change", [
    lambda m: m.replace(NS, "urn:not-core"),
    lambda m: m.replace("<vertices>", '<vertices xmlns="urn:extension">'),
    lambda m: m.replace("<vertex ", '<extension:vertex xmlns:extension="urn:extension" ', 1),
    lambda m: m.replace("<model ", '<model xmlns:extension="urn:extension" ').replace(
        "<vertex ", "<extension:vertex ", 1),
    lambda m: m.replace("<model ", '<model xmlns:extension="urn:extension" ').replace(
        'x="0"', 'extension:x="0"', 1),
    lambda m: m.replace("<mesh>", '<mesh xmlns:unused="urn:extension">'),
    lambda m: m.replace("<model ", '<model xmlns:slic3rpe="urn:extension" ').replace(
        'v3="2"', 'v3="2" slic3rpe:mmu_segmentation="8"'),
    lambda m: m.replace("<model ", f'<c:model xmlns:c="{NS}" ').replace(
        "</model>", "</c:model>").replace(f'xmlns="{NS}"', 'xmlns="urn:extension"'),
])
def test_namespace_ambiguity_never_becomes_core_geometry(tmp_path, probe, change):
    model = change(model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1)))
    assert parse_error(probe, write_3mf(tmp_path / "namespace.3mf", model)) == "VIEW3MF_INVALID_GEOMETRY"


def test_comments_and_cdata_cannot_inject_geometry_or_components(tmp_path, probe):
    model = model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1))
    model = model.replace("<resources>", '<resources><!-- <components/> -->'
                          '<![CDATA[<components/>]]>')
    assert parse_ok(probe, write_3mf(tmp_path / "comments.3mf", model))["triangles"] == 1


def test_prefixed_paint_expansion_still_obeys_triangle_cap(tmp_path, probe):
    obj = mesh_object(1, TRIANGLE, [(0, 1, 2)] * 112_501).replace(
        'v3="2"', 'v3="2" slic3rpe:mmu_segmentation="00003"')
    model = model_xml(obj, item(1)).replace(
        "<model ", '<model xmlns:slic3rpe="http://schemas.slic3r.org/3mf/2017/06" ')
    prefixed = ET.tostring(ET.fromstring(model), encoding="unicode")
    path = write_3mf(tmp_path / "paint-cap.3mf", prefixed)
    assert parse_error(probe, path) == "VIEW3MF_EXCESSIVE_GEOMETRY"


def test_repeated_build_instances_fail_clearly(tmp_path, probe):
    model = model_xml(
        mesh_object(1, TRIANGLE, [(0, 1, 2)]),
        item(1, "1 0 0 0 1 0 0 0 1 0 0 0") + item(1, "1 0 0 0 1 0 0 0 1 5 0 0"),
    )
    assert parse_error(probe, write_3mf(tmp_path / "repeat.3mf", model)) == "VIEW3MF_UNSUPPORTED_INSTANCES"


def test_nested_components_fail_clearly(tmp_path, probe):
    objects = (
        mesh_object(1, TRIANGLE, [(0, 1, 2)])
        + '<object id="2" type="model"><components>'
          '<component objectid="1"/></components></object>'
    )
    model = model_xml(objects, item(2))
    assert parse_error(probe, write_3mf(tmp_path / "components.3mf", model)) == "VIEW3MF_UNSUPPORTED_COMPONENTS"


def test_external_production_parts_fail_clearly(tmp_path, probe):
    objects = (
        mesh_object(1, TRIANGLE, [(0, 1, 2)])
        + '<object id="2" type="model"><components>'
          '<component objectid="1" p:path="/3D/Objects/object_1.model"/>'
          "</components></object>"
    )
    model = model_xml(objects, item(2))
    path = write_3mf(
        tmp_path / "production.3mf", model,
        members={"3D/Objects/object_1.model": b"<model/>"},
    )
    assert parse_error(probe, path) == "VIEW3MF_UNSUPPORTED_EXTERNAL_PARTS"


def test_extra_model_parts_fail_clearly(tmp_path, probe):
    model = model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1))
    path = write_3mf(
        tmp_path / "extra-model.3mf", model,
        members={"3D/Objects/object_1.model": b"<model/>"},
    )
    assert parse_error(probe, path) == "VIEW3MF_UNSUPPORTED_MODEL_PARTS"


def test_invalid_build_transform_fails_clearly(tmp_path, probe):
    model = model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1, "1 0 0 0 1 0 0 0 1 0 0"))
    assert parse_error(probe, write_3mf(tmp_path / "transform.3mf", model)) == "VIEW3MF_INVALID_TRANSFORM"


def test_unsupported_unit_fails_clearly(tmp_path, probe):
    model = model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1), unit="furlong")
    assert parse_error(probe, write_3mf(tmp_path / "unit.3mf", model)) == "VIEW3MF_UNSUPPORTED_UNIT"


def test_malformed_volume_range_fails_clearly(tmp_path, probe):
    settings = (
        '<?xml version="1.0" encoding="UTF-8"?><config><object id="1">'
        '<volume firstid="5" lastid="2"><metadata key="extruder" value="1"/></volume>'
        "</object></config>"
    )
    model = model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1))
    path = write_3mf(
        tmp_path / "bad-range.3mf", model,
        members={"Metadata/Slic3r_PE_model.config": settings.encode()},
    )
    assert parse_error(probe, path) == "VIEW3MF_INVALID_RANGE"


# ------------------------------------------------------------------ malformed / bomb / limits
def test_truncated_archive_fails_clearly(tmp_path, probe):
    model = model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1))
    path = write_3mf(tmp_path / "truncated.3mf", model)
    path.write_bytes(path.read_bytes()[:-8])
    assert parse_error(probe, path) == "VIEW3MF_BAD_ARCHIVE"


def test_duplicate_member_names_fail_clearly(tmp_path, probe):
    model = model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1))
    path = tmp_path / "duplicate.3mf"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("3D/3dmodel.model", model)
            archive.writestr("3D/3dmodel.model", model)
    assert parse_error(probe, path) == "VIEW3MF_DUPLICATE_MEMBER"


def test_case_ambiguous_member_names_fail_clearly(tmp_path, probe):
    model = model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1))
    path = tmp_path / "ambiguous.3mf"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("3D/3dmodel.model", model)
        archive.writestr("3d/3DMODEL.MODEL", model)
    assert parse_error(probe, path) == "VIEW3MF_DUPLICATE_MEMBER"


def test_unsupported_compression_fails_clearly(tmp_path, probe):
    model = model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1))
    path = write_3mf(tmp_path / "bzip2.3mf", model, compression=zipfile.ZIP_BZIP2)
    assert parse_error(probe, path) == "VIEW3MF_UNSUPPORTED_COMPRESSION"


def test_input_bytes_are_capped(tmp_path, probe):
    path = tmp_path / "huge.3mf"
    path.write_bytes(b"\0" * (32 * MIB + 1))
    assert parse_error(probe, path) == "VIEW3MF_INPUT_TOO_LARGE"


def test_expanded_size_cap_holds_when_the_header_lies(tmp_path, probe):
    # A deflate bomb whose central directory claims zero uncompressed bytes:
    # only a streaming cap stops it.
    path = tmp_path / "bomb.3mf"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("3D/3dmodel.model", b"\0" * (64 * MIB + 1))

    data = bytearray(path.read_bytes())
    eocd = data.rfind(b"PK\x05\x06")
    assert eocd >= 0
    ptr = int.from_bytes(data[eocd + 16:eocd + 20], "little")
    count = int.from_bytes(data[eocd + 10:eocd + 12], "little")
    for _ in range(count):
        assert data[ptr:ptr + 4] == b"PK\x01\x02"
        name_len = int.from_bytes(data[ptr + 28:ptr + 30], "little")
        extra_len = int.from_bytes(data[ptr + 30:ptr + 32], "little")
        comment_len = int.from_bytes(data[ptr + 32:ptr + 34], "little")
        name = bytes(data[ptr + 46:ptr + 46 + name_len])
        if name == b"3D/3dmodel.model":
            data[ptr + 24:ptr + 28] = (0).to_bytes(4, "little")
            break
        ptr += 46 + name_len + extra_len + comment_len
    else:
        raise AssertionError("model member not found in central directory")
    path.write_bytes(data)

    assert parse_error(probe, path) == "VIEW3MF_ARCHIVE_LIMIT"


def test_triangle_limit_is_enforced_before_upload(tmp_path, probe):
    triangles = '<triangle v1="0" v2="1" v3="2"/>' * 450_001
    vertices = ('<vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/>'
                '<vertex x="0" y="1" z="0"/>')
    objects = (f'<object id="1" type="model"><mesh><vertices>{vertices}</vertices>'
               f"<triangles>{triangles}</triangles></mesh></object>")
    path = write_3mf(tmp_path / "limit.3mf", model_xml(objects, item(1)))
    assert parse_error(probe, path) == "VIEW3MF_EXCESSIVE_GEOMETRY"


def test_invalid_vertex_index_fails_clearly(tmp_path, probe):
    model = model_xml(mesh_object(1, TRIANGLE, [(0, 1, 7)]), item(1))
    assert parse_error(probe, write_3mf(tmp_path / "index.3mf", model)) == "VIEW3MF_INVALID_GEOMETRY"


def test_non_finite_vertex_fails_clearly(tmp_path, probe):
    vertices = [(0, 0, 0), ("NaN", 0, 0), (0, 1, 0)]
    model = model_xml(mesh_object(1, vertices, [(0, 1, 2)]), item(1))
    assert parse_error(probe, write_3mf(tmp_path / "nan.3mf", model)) == "VIEW3MF_INVALID_GEOMETRY"


# ------------------------------------------------------------------ review F1: actual direct build only
@pytest.mark.parametrize("selected", [1, 2])
def test_only_build_referenced_mesh_contributes_geometry(tmp_path, probe, selected):
    objects = (mesh_object(1, TRIANGLE, [(0, 1, 2)]) +
               mesh_object(2, [(500, 0, 0), (501, 0, 0), (500, 1, 0)], [(0, 1, 2)]))
    model = model_xml(objects, item(selected))
    result = parse_ok(probe, write_3mf(tmp_path / "build-only.3mf", model))
    x = 0 if selected == 1 else 500
    assert result["triangles"] == result["stats"]["total"] == 1
    assert result["bbox"]["min"] == [x, 0, 0]
    assert result["bbox"]["max"] == [x + 1, 1, 0]


@pytest.mark.parametrize("change", [
    lambda m: m.replace('objectid="1"', 'objectid="99"'),
    lambda m: m.replace('objectid="1"', 'notobjectid="1"'),
    lambda m: m.replace('<item objectid="1"/>', ""),
    lambda m: m.replace('<build><item objectid="1"/></build>', ""),
    lambda m: m.replace('<build><item objectid="1"/></build>', "<build/>"),
    lambda m: m.replace("</resources>", mesh_object(1, TRIANGLE, [(0, 1, 2)]) + "</resources>"),
    lambda m: m.replace("</resources>", mesh_object("01", TRIANGLE, [(0, 1, 2)]) + "</resources>"),
    lambda m: m.replace("</resources>", '<basematerials id="1"/>' + "</resources>"),
    lambda m: m.replace('id="1" type=', 'notid="1" type='),
    lambda m: m.replace("</model>", '<build><item objectid="1"/></build></model>'),
    lambda m: m.replace("</resources>", '<item objectid="2"/></resources>'),
    lambda m: m.replace("</mesh>", "<vertices></vertices></mesh>"),
    lambda m: m.replace("</resources>", '<object id="2"/></resources>').replace(
        'objectid="1"', 'objectid="2"'),
    lambda m: m.replace('<vertex x="0" y="0" z="0"/>', '<vertex x="0" y="0" z="0"></vertex>'),
    lambda m: m.replace('<triangle v1="0" v2="1" v3="2"/>', ""),
])
def test_invalid_or_ambiguous_direct_build_fails(tmp_path, probe, change):
    model = change(model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1)))
    assert parse_error(probe, write_3mf(tmp_path / "bad-build.3mf", model)) == "VIEW3MF_INVALID_GEOMETRY"


# ------------------------------------------------------------------ review F3: exact attributes / full numeric lexemes
@pytest.mark.parametrize("real_transform", [False, True])
def test_suffix_attributes_cannot_override_real_geometry(tmp_path, probe, real_transform):
    obj = mesh_object(1, TRIANGLE, [(0, 1, 2)]).replace(
        'id="1"', 'notid="999" id="1"').replace(
        'x="0"', 'notx="900" x="0"').replace(
        'v1="0"', 'notv1="2" v1="0"')
    build_item = item(1, "1 0 0 0 1 0 0 0 1 10 20 30" if real_transform else None)
    build_item = build_item.replace(
        '<item ', '<item notobjectid="999" nottransform="1 0 0 0 1 0 0 0 1 100 0 0" ')
    model = model_xml(obj, build_item).replace("<model ", '<model notunit="inch" ')
    result = parse_ok(probe, write_3mf(tmp_path / "exact-attrs.3mf", model))
    origin = [10, 20, 30] if real_transform else [0, 0, 0]
    assert result["bbox"]["min"] == origin
    assert result["bbox"]["max"] == [origin[0] + 1, origin[1] + 1, origin[2]]


@pytest.mark.parametrize(("old", "new"), [
    ('x="0"', 'notx="0"'),
    ('v1="0"', 'notv1="0"'),
    ('id="1" type=', 'notid="1" type='),
])
def test_fake_attributes_do_not_supply_missing_required_values(tmp_path, probe, old, new):
    model = model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1)).replace(old, new, 1)
    assert parse_error(probe, write_3mf(tmp_path / "missing-attr.3mf", model)) == "VIEW3MF_INVALID_GEOMETRY"


@pytest.mark.parametrize("raw", ["1junk", "0x1", "Infinity", "NaN", "", "1 2", "1e", "1e999"])
def test_coordinate_requires_a_complete_finite_decimal(tmp_path, probe, raw):
    model = model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1)).replace(
        'x="0"', f'x="{raw}"', 1)
    assert parse_error(probe, write_3mf(tmp_path / "bad-number.3mf", model)) == "VIEW3MF_INVALID_GEOMETRY"


@pytest.mark.parametrize("raw", ["1junk", "1.0", "1e0", "0x1", "", "-0"])
def test_triangle_index_requires_an_integer_lexeme(tmp_path, probe, raw):
    model = model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]), item(1)).replace(
        'v1="0"', f'v1="{raw}"')
    assert parse_error(probe, write_3mf(tmp_path / "bad-index.3mf", model)) == "VIEW3MF_INVALID_GEOMETRY"


@pytest.mark.parametrize("raw", ["0x64", "100junk", "Infinity", "NaN", "1e999"])
def test_transform_requires_full_decimal_lexemes(tmp_path, probe, raw):
    model = model_xml(mesh_object(1, TRIANGLE, [(0, 1, 2)]),
                      item(1, f"1 0 0 0 1 0 0 0 1 {raw} 0 0"))
    assert parse_error(probe, write_3mf(tmp_path / "bad-transform.3mf", model)) == "VIEW3MF_INVALID_TRANSFORM"


def test_valid_signed_decimal_and_exponent_coordinates_still_work(tmp_path, probe):
    obj = mesh_object(1, [("+0.0", "-0", ".0"), ("1e0", 0, 0), (0, "1.", 0)], [(0, 1, 2)])
    result = parse_ok(probe, write_3mf(tmp_path / "decimal.3mf", model_xml(obj, item("01"))))
    assert result["bbox"]["size"] == [1, 1, 0]


# ------------------------------------------------------------------ review F4: bounded and strict brush-paint decoding
@pytest.mark.parametrize(("code", "expected"), [
    ("4", [1]), ("8", [2]), ("0c", [3]), ("dc", [16]),
    ("01ec", [18]), ("ffec", [272]), ("00003", [1, 1, 1, 1]),
])
def test_valid_v1_v2_and_split_paint_survive_strict_decoder(tmp_path, probe, code, expected):
    obj = mesh_object(1, TRIANGLE, [(0, 1, 2)]).replace(
        'v3="2"', f'v3="2" slic3rpe:mmu_segmentation="{code}"')
    result = parse_ok(probe, write_3mf(tmp_path / "valid-paint.3mf", model_xml(obj, item(1))))
    assert result["faceExtruder"] == expected
    assert result["stats"]["rendered"] == len(expected)


def test_maximum_supported_paint_tree_fits_justified_length_ceiling(tmp_path, probe):
    # Serialization reads right-to-left. Each branch is one nibble, each v2
    # leaf is four; this full depth-6 tree is exactly 17,749 hex characters.
    def tree(depth):
        return "01ec" if depth == 6 else tree(depth + 1) * 4 + "3"

    code = tree(0)
    assert len(code) == 17_749
    obj = mesh_object(1, TRIANGLE, [(0, 1, 2)]).replace(
        'v3="2"', f'v3="2" slic3rpe:mmu_segmentation="{code}"')
    result = parse_ok(probe, write_3mf(tmp_path / "max-paint.3mf", model_xml(obj, item(1))))
    assert result["stats"]["rendered"] == 4096
    assert set(result["faceExtruder"]) == {18}


@pytest.mark.parametrize("code", [
    "", "g", " 8", "8 ", "c", "ec", "3", "fffffff", "10", "0" * 17_750,
])
def test_invalid_truncated_or_oversized_paint_fails_before_expansion(tmp_path, probe, code):
    # 17.4 KiB is enough to prove the pre-decode ceiling; no OOM fixture needed.
    obj = mesh_object(1, TRIANGLE, [(0, 1, 2)]).replace(
        'v3="2"', f'v3="2" slic3rpe:mmu_segmentation="{code}"')
    assert parse_error(probe, write_3mf(tmp_path / "bad-paint.3mf", model_xml(obj, item(1)))) == "VIEW3MF_INVALID_GEOMETRY"
