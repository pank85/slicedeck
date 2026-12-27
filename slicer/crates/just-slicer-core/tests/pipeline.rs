// Integration tests for the public just-slicer-core pipeline API.
// Public-API tests live here (unitTestsMode = new); private-helper tests
// live in-module. Imports are only `just_slicer_core::` paths and `std::`.

use just_slicer_core::mesh::load_file;
use just_slicer_core::{
    build_tool_layers, slice_file, write_gcode, Flavor, Profile, Role, SliceOptions, SlicerError,
};
use std::path::Path;

fn cube_path() -> &'static str {
    concat!(env!("CARGO_MANIFEST_DIR"), "/tests/fixtures/cube.stl")
}

fn default_profile_path() -> String {
    format!("{}/../../profiles/default.json", env!("CARGO_MANIFEST_DIR"))
}

#[test]
fn load_file_cube_has_12_triangles_and_20mm_bbox() {
    let mesh = load_file(Path::new(cube_path())).expect("cube fixture loads");
    assert_eq!(mesh.triangles.len(), 12);
    let size = mesh.bbox().size();
    assert!((size.x - 20.0).abs() <= 1e-9, "size.x = {}", size.x);
    assert!((size.y - 20.0).abs() <= 1e-9, "size.y = {}", size.y);
    assert!((size.z - 20.0).abs() <= 1e-9, "size.z = {}", size.z);
}

#[test]
fn empty_json_profile_equals_default_on_pinned_fields() {
    let parsed = Profile::from_json_text("{}").expect("empty object parses");
    let default = Profile::default();
    assert_eq!(parsed.layer_height, default.layer_height);
    assert_eq!(parsed.bed_x, default.bed_x);
    assert_eq!(parsed.flavor, default.flavor);
}

#[test]
fn default_json_profile_matches_defaults_on_listed_keys() {
    let text =
        std::fs::read_to_string(default_profile_path()).expect("profiles/default.json readable");
    let parsed = Profile::from_json_text(&text).expect("profiles/default.json parses");
    let default = Profile::default();
    // profiles/default.json lists exactly these keys; each must equal the
    // Profile::default() value.
    assert_eq!(parsed.flavor, Flavor::Klipper);
    assert_eq!(parsed.flavor, default.flavor);
    assert_eq!(parsed.layer_height, default.layer_height);
    assert_eq!(parsed.first_layer_height, default.first_layer_height);
    assert_eq!(parsed.nozzle_temp, default.nozzle_temp);
    assert_eq!(parsed.nozzle_temp_first_layer, default.nozzle_temp_first_layer);
    assert_eq!(parsed.bed_temp, default.bed_temp);
    assert_eq!(parsed.bed_temp_first_layer, default.bed_temp_first_layer);
    assert_eq!(parsed.fan_disable_first_layers, default.fan_disable_first_layers);
    assert_eq!(parsed.retraction_length, default.retraction_length);
    assert_eq!(parsed.pressure_advance, default.pressure_advance);
}

#[test]
fn slice_file_cube_produces_100_layers_and_stats() {
    // Layer-count derivation: Profile::layer_z is 0.28 for index 0 and
    // 0.28 + 0.2 * index afterwards (first_layer_height 0.28, layer_height
    // 0.2); slicer::slice_mesh stops once top - thickness >= max_z, which
    // for the 20 mm cube first happens at index 100, so indices 0..=99
    // produce exactly 100 layers.
    let out = slice_file(
        Path::new(cube_path()),
        &Profile::default(),
        &SliceOptions::default(),
    )
    .expect("cube slices");
    assert_eq!(out.stats.layer_count, 100);
    assert!(out.stats.filament_mm > 0.0, "filament_mm = {}", out.stats.filament_mm);
    assert!(out.stats.filament_g > 0.0, "filament_g = {}", out.stats.filament_g);
    assert!(
        out.stats.print_time_secs > 0.0,
        "print_time_secs = {}",
        out.stats.print_time_secs
    );
    assert_eq!(out.gcode.matches(";LAYER_CHANGE").count(), 100);
    assert!(out.gcode.contains(";TYPE:OuterWall"));
}

#[test]
fn build_tool_layers_without_support_has_outer_wall_and_no_support() {
    let mesh = load_file(Path::new(cube_path())).expect("cube fixture loads");
    let mut profile = Profile::default();
    profile.enable_support = false;
    let layers = build_tool_layers(&mesh, &profile);
    assert!(!layers.is_empty());
    let has_outer_wall = layers
        .iter()
        .flat_map(|layer| layer.paths.iter())
        .any(|path| path.role == Role::OuterWall);
    assert!(has_outer_wall, "expected at least one OuterWall path");
    let has_support = layers
        .iter()
        .flat_map(|layer| layer.paths.iter())
        .any(|path| path.role == Role::Support);
    assert!(!has_support, "expected no Support paths with enable_support: false");
}

#[test]
fn slice_file_rejects_zero_scale_as_geometry_error() {
    let opts = SliceOptions {
        scale: Some(0.0),
        ..Default::default()
    };
    let result = slice_file(Path::new(cube_path()), &Profile::default(), &opts);
    assert!(
        matches!(result, Err(SlicerError::Geometry(_))),
        "expected Geometry error, got {:?}",
        result
    );
}

#[test]
fn write_gcode_empty_input_returns_zeroed_stats() {
    let (_gcode, stats) = write_gcode(&[], &Profile::default());
    assert_eq!(stats.layer_count, 0);
    assert_eq!(stats.filament_mm, 0.0);
    assert_eq!(stats.filament_g, 0.0);
    assert_eq!(stats.filament_cm3, 0.0);
    assert_eq!(stats.print_time_secs, 0.0);
}

#[test]
fn fins_support_emits_open_blades_and_perforated_interface() {
    use just_slicer_core::math::Vec2;
    use just_slicer_core::polygon::{Poly, Region};
    use just_slicer_core::slicer::LayerSlice;
    use just_slicer_core::toolpath::build_toolpaths;
    use just_slicer_core::SupportStyle;

    let mut p = Profile::from_json_text(r#"{"enable_support":true,"support_style":"fins","fin_spacing":3.0}"#)
        .expect("parse fins profile");
    assert_eq!(p.support_style, SupportStyle::Fins);
    p.fin_spacing = 3.0;

    let rect = Region {
        outer: Poly {
            pts: vec![
                Vec2::new(0.0, 0.0),
                Vec2::new(10.0, 0.0),
                Vec2::new(10.0, 10.0),
                Vec2::new(0.0, 10.0),
            ],
        },
        holes: Vec::new(),
    };
    let layers = vec![LayerSlice {
        index: 0,
        z: 0.2,
        thickness: 0.2,
        regions: Vec::new(),
    }];
    let body = vec![vec![rect.clone()]];
    let iface = vec![vec![rect]];
    let tool_layers = build_toolpaths(&layers, &p, &body, &iface);
    let support_paths: Vec<_> = tool_layers[0]
        .paths
        .iter()
        .filter(|path| path.role == Role::Support)
        .collect();
    let iface_paths: Vec<_> = tool_layers[0]
        .paths
        .iter()
        .filter(|path| path.role == Role::SupportInterface)
        .collect();
    assert!(!support_paths.is_empty(), "expected fin blade paths");
    assert!(
        support_paths.iter().all(|path| !path.closed),
        "fin blades must be open lines, not closed box perimeters"
    );
    assert!(
        iface_paths.len() > support_paths.len(),
        "perforated interface should split each fin into multiple snap-off dashes"
    );
}

#[test]
fn slice_file_cube_with_before_layer_change_g92_e0_has_no_extrusion_spike() {
    let mut profile = Profile::default();
    profile.start_gcode =
        "PRINT_START BED={bed_temp_first_layer} EXTRUDER={nozzle_temp_first_layer}".into();
    profile.end_gcode = "PRINT_END".into();
    profile.before_layer_change_gcode =
        "BEFORE_LAYER_CHANGE LAYER={layer_num} HEIGHT={layer_z}".into();

    let out = slice_file(Path::new(cube_path()), &profile, &SliceOptions::default())
        .expect("cube slices with Klipper macros");
    assert!(out.gcode.contains("\nM83\n"), "M83 must be emitted");
    assert!(!out.gcode.contains("\nM82\n"), "M82 must not be emitted");

    let mut relative_e = false;
    let mut e_pos = 0.0_f64;
    let mut net_e = 0.0_f64;
    let mut max_single_move_e = 0.0_f64;
    let mut layer_resets = 0usize;

    for raw in out.gcode.lines() {
        let line = raw.split(';').next().unwrap_or("").trim();
        if line.is_empty() {
            continue;
        }
        if line == "M83" {
            relative_e = true;
            continue;
        }
        if line == "M82" {
            relative_e = false;
            continue;
        }
        if line.starts_with("BEFORE_LAYER_CHANGE") {
            // Klipper BEFORE_LAYER_CHANGE macro resets extruder position with G92 E0.
            e_pos = 0.0;
            layer_resets += 1;
            continue;
        }
        if line.starts_with("G92") {
            for tok in line.split_whitespace() {
                if let Some(v) = tok.strip_prefix('E') {
                    if let Ok(val) = v.parse::<f64>() {
                        e_pos = val;
                    }
                }
            }
            continue;
        }
        if line.starts_with("G1 ") {
            for tok in line.split_whitespace() {
                if let Some(v) = tok.strip_prefix('E') {
                    if let Ok(arg) = v.parse::<f64>() {
                        assert!(relative_e, "expected M83 active on move: {}", line);
                        let delta = if relative_e { arg } else { arg - e_pos };
                        e_pos += delta;
                        net_e += delta;
                        if delta > max_single_move_e {
                            max_single_move_e = delta;
                        }
                    }
                }
            }
        }
    }

    assert_eq!(layer_resets, 100);
    // For a 20mm cube, the longest single move is <= ~28mm (< 2mm filament),
    // whereas an M82 layer-reset spike would jump by hundreds of mm.
    assert!(
        max_single_move_e < 5.0,
        "layer-reset extrusion spike detected: max_single_move_e={} mm",
        max_single_move_e
    );
    assert!(
        (net_e - out.stats.filament_mm).abs() < 0.2,
        "net simulated extrusion {} mm diverged from stats.filament_mm {} mm",
        net_e,
        out.stats.filament_mm
    );
}

#[test]
fn crosshatch_pattern_parses_as_lines_and_smart_zhop_avoids_infill_hops() {
    use just_slicer_core::InfillPattern;
    let p = Profile::from_json_text(
        r#"{"infill_pattern":"crosshatch","infill_density":0.10,"wall_loops":2,"z_hop":true,"retraction_length":0.8}"#,
    )
    .expect("parse crosshatch profile");
    assert_eq!(p.infill_pattern, InfillPattern::Lines);

    let out = slice_file(Path::new(cube_path()), &p, &SliceOptions::default())
        .expect("cube slices with crosshatch + smart z-hop");
    let retracts = out.gcode.lines().filter(|l| l.starts_with("G1 E-")).count();
    let z_moves = out
        .gcode
        .lines()
        .filter(|l| l.starts_with("G0 Z") || l.starts_with("G1 Z"))
        .count();
    // Single-island 20mm cube (100 layers): infill-to-infill travels inside the cube
    // should not retract or Z-hop (only ~3 role-transition retracts per layer).
    let mut in_infill = false;
    let mut infill_internal_retracts = 0usize;
    let mut infill_internal_hops = 0usize;
    let mut saw_first_infill_extrude = false;
    for line in out.gcode.lines() {
        if line == ";LAYER_CHANGE" {
            in_infill = false;
            saw_first_infill_extrude = false;
        } else if let Some(t) = line.strip_prefix(";TYPE:") {
            in_infill = t.trim() == "Infill";
            saw_first_infill_extrude = false;
        } else if in_infill {
            if line.starts_with("G1 X") && line.contains(" E") {
                saw_first_infill_extrude = true;
            } else if saw_first_infill_extrude {
                if line.starts_with("G1 E-") {
                    infill_internal_retracts += 1;
                } else if line.starts_with("G0 Z") {
                    infill_internal_hops += 1;
                }
            }
        }
    }
    assert_eq!(
        infill_internal_retracts, 0,
        "short same-island infill travels should not retract"
    );
    assert_eq!(
        infill_internal_hops, 0,
        "same-island infill travels should not Z-hop"
    );
    assert!(
        retracts <= 350,
        "too many retracts on single-island cube: {}",
        retracts
    );
    assert!(
        z_moves <= 550,
        "too many Z moves on single-island cube: {}",
        z_moves
    );
}
