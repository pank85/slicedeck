//! Toolpaths -> G-code: relative-E (M83) Klipper writer (Marlin best-effort) with retraction,
//! Z-hop, fan and minimum-layer-time handling. Pure function, no I/O.

use crate::math::Vec2;
use crate::polygon::{segment_stays_inside_same_region, segments_intersect_interior};
use crate::profile::{Flavor, Profile};
use crate::toolpath::{Path, Role, ToolLayer};
use std::f64::consts::PI;

const RETRACT_MIN_TRAVEL_MM: f64 = 2.0;
const INFILL_NO_RETRACT_MAX_TRAVEL_MM: f64 = 15.0;

fn effective_z_hop_height(layer_thickness: f64, profile: &Profile) -> f64 {
    if profile.z_hop_height > 0.0 {
        return profile.z_hop_height;
    }
    let upper = (profile.nozzle_diameter * 1.5).max(0.4);
    (layer_thickness * 2.0).clamp(0.4, upper)
}

fn path_bbox(p: &Path) -> (f64, f64, f64, f64) {
    let mut min_x = f64::INFINITY;
    let mut min_y = f64::INFINITY;
    let mut max_x = f64::NEG_INFINITY;
    let mut max_y = f64::NEG_INFINITY;
    for pt in &p.pts {
        min_x = min_x.min(pt.x);
        min_y = min_y.min(pt.y);
        max_x = max_x.max(pt.x);
        max_y = max_y.max(pt.y);
    }
    (min_x, min_y, max_x, max_y)
}

/// True when the travel segment `(a, b)` crosses ANY already-extruded path on the
/// current layer (walls, infill lines, shells, supports).
fn segment_crosses_extruded_paths(
    paths: &[Path],
    bboxes: &[(f64, f64, f64, f64)],
    a: Vec2,
    b: Vec2,
) -> bool {
    let min_x = a.x.min(b.x);
    let max_x = a.x.max(b.x);
    let min_y = a.y.min(b.y);
    let max_y = a.y.max(b.y);
    for (p, &(bx0, by0, bx1, by1)) in paths.iter().zip(bboxes.iter()) {
        if p.pts.len() < 2 {
            continue;
        }
        if max_x < bx0 - 1e-3 || min_x > bx1 + 1e-3 || max_y < by0 - 1e-3 || min_y > by1 + 1e-3 {
            continue;
        }
        for pair in p.pts.windows(2) {
            if segments_intersect_interior(a, b, pair[0], pair[1]) {
                return true;
            }
        }
        if p.closed && segments_intersect_interior(a, b, p.pts[p.pts.len() - 1], p.pts[0]) {
            return true;
        }
    }
    false
}

/// Safety-first smart travel rule: skip retract and Z-hop ONLY when the travel
/// is a short infill-to-infill move that lies completely in empty space inside
/// the same island (does not leave the object and does not cross ANY extruded
/// path of the current layer — walls or infill). When uncertain, retract + hop.
fn is_safe_empty_infill_travel(
    travel_dist: f64,
    prev_role: Option<Role>,
    next_role: Role,
    same_island: bool,
    crosses_extruded: bool,
) -> bool {
    same_island
        && !crosses_extruded
        && prev_role == Some(Role::Infill)
        && next_role == Role::Infill
        && travel_dist <= INFILL_NO_RETRACT_MAX_TRAVEL_MM
}

fn feature_accel(role: Role, layer_index: usize, profile: &Profile) -> f64 {
    if layer_index == 0 && profile.accel_first_layer > 0.0 {
        return profile.accel_first_layer;
    }
    let specific = match role {
        Role::OuterWall => profile.accel_outer_wall,
        Role::InnerWall => profile.accel_inner_wall,
        Role::Infill => profile.accel_infill,
        Role::TopShell | Role::BottomShell => profile.accel_top,
        _ => 0.0,
    };
    if specific > 0.0 {
        specific
    } else {
        profile.accel_default
    }
}

fn travel_accel(layer_index: usize, profile: &Profile) -> f64 {
    if layer_index == 0 && profile.accel_first_layer > 0.0 {
        return profile.accel_first_layer;
    }
    if profile.accel_travel > 0.0 {
        profile.accel_travel
    } else {
        profile.accel_default
    }
}

fn clamped_hop_z(base_z: f64, hop: f64, max_height: f64) -> f64 {
    let target = base_z + hop;
    if max_height > 0.0 && max_height.is_finite() {
        target.min(max_height)
    } else {
        target
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct GcodeStats {
    pub layer_count: usize,
    pub filament_mm: f64,
    pub filament_g: f64,
    pub filament_cm3: f64,
    pub print_time_secs: f64,
}

fn flavour_name(flavor: &Flavor) -> &'static str {
    match flavor {
        Flavor::Klipper => "klipper",
        Flavor::Marlin => "marlin",
    }
}

fn substitute_tokens(text: &str, profile: &Profile) -> String {
    text.replace(
        "{nozzle_temp_first_layer}",
        &format!("{:.0}", profile.nozzle_temp_first_layer),
    )
    .replace(
        "{bed_temp_first_layer}",
        &format!("{:.0}", profile.bed_temp_first_layer),
    )
    .replace("{nozzle_temp}", &format!("{:.0}", profile.nozzle_temp))
    .replace("{bed_temp}", &format!("{:.0}", profile.bed_temp))
}

fn start_gcode_owns_heating(start_gcode: &str) -> bool {
    start_gcode.lines().any(|line| {
        let cmd = line.split(';').next().unwrap_or("").trim();
        let head = cmd.split_whitespace().next().unwrap_or("");
        head.eq_ignore_ascii_case("PRINT_START") || head.eq_ignore_ascii_case("START_PRINT")
    })
}

fn substitute_layer_tokens(text: &str, profile: &Profile, layer_num: usize, layer_z: f64) -> String {
    substitute_tokens(text, profile)
        .replace("{layer_num}", &layer_num.to_string())
        .replace("{layer_z}", &format!("{layer_z:.3}"))
}

fn effective_fan_percent(layer_index: usize, path_fan: Option<f64>, profile: &Profile) -> f64 {
    if (layer_index as u64) < u64::from(profile.fan_disable_first_layers) {
        return 0.0;
    }
    let mut pct = path_fan.unwrap_or(profile.fan_max);
    if !pct.is_finite() {
        pct = 0.0;
    }
    if pct > 0.0 && pct < profile.fan_min {
        pct = profile.fan_min;
    }
    if !pct.is_finite() {
        return 0.0;
    }
    pct.max(0.0).min(100.0)
}

fn path_extrusion_length(path: &Path) -> f64 {
    if path.pts.len() < 2 {
        return 0.0;
    }
    let mut total = 0.0;
    for pair in path.pts.windows(2) {
        total += pair[0].dist(pair[1]);
    }
    if path.closed {
        total += path.pts[path.pts.len() - 1].dist(path.pts[0]);
    }
    total
}

fn compute_effective_speeds(layers: &[ToolLayer], profile: &Profile) -> Vec<Vec<f64>> {
    let mut out: Vec<Vec<f64>> = Vec::with_capacity(layers.len());
    let mut current_xy: Option<crate::math::Vec2> = None;
    for layer in layers {
        let mut extrusion_time = 0.0;
        let mut travel_time = 0.0;
        for path in &layer.paths {
            if path.pts.len() < 2 {
                continue;
            }
            if path.speed > 0.0 {
                extrusion_time += path_extrusion_length(path) / path.speed;
            }
            if let Some(cur) = current_xy {
                if profile.speed_travel > 0.0 {
                    travel_time += cur.dist(path.pts[0]) / profile.speed_travel;
                }
            }
            let end = if path.closed {
                path.pts[0]
            } else {
                path.pts[path.pts.len() - 1]
            };
            current_xy = Some(end);
        }
        let raw_time = extrusion_time + travel_time;
        let slowed = profile.min_layer_time > 0.0
            && raw_time > 0.0
            && raw_time < profile.min_layer_time;
        let scale = if slowed {
            raw_time / profile.min_layer_time
        } else {
            1.0
        };
        let mut speeds = Vec::with_capacity(layer.paths.len());
        for path in &layer.paths {
            let eff = if slowed {
                (path.speed * scale).max(profile.min_print_speed)
            } else {
                path.speed
            };
            speeds.push(eff);
        }
        out.push(speeds);
    }
    out
}

fn footprint_bbox(layers: &[ToolLayer]) -> Option<(f64, f64, f64, f64)> {
    let mut min_x = f64::INFINITY;
    let mut min_y = f64::INFINITY;
    let mut max_x = f64::NEG_INFINITY;
    let mut max_y = f64::NEG_INFINITY;
    for layer in layers {
        for path in &layer.paths {
            if path.role == Role::Skirt {
                continue;
            }
            for pt in &path.pts {
                if pt.x.is_finite() && pt.y.is_finite() {
                    min_x = min_x.min(pt.x);
                    min_y = min_y.min(pt.y);
                    max_x = max_x.max(pt.x);
                    max_y = max_y.max(pt.y);
                }
            }
        }
    }
    if min_x.is_finite() && max_x >= min_x && max_y >= min_y {
        Some((min_x, min_y, max_x, max_y))
    } else {
        None
    }
}

pub fn write_gcode(layers: &[ToolLayer], profile: &Profile) -> (String, GcodeStats) {
    let filament_area = PI * (profile.filament_diameter / 2.0) * (profile.filament_diameter / 2.0);
    let effective_speeds = compute_effective_speeds(layers, profile);
    let travel_feed = profile.speed_travel * 60.0;

    let mut body = String::new();
    let mut filament_mm: f64 = 0.0;
    let mut print_time_secs: f64 = 0.0;
    let mut current_xy: Option<crate::math::Vec2> = None;
    let mut current_z: Option<f64> = None;
    let mut retracted = false;
    let mut hop_pending = false;
    let mut current_fan: f64 = 0.0;
    let mut current_accel: f64 = 0.0;
    let mut last_role: Option<Role> = None;

    // Klipper adaptive bed mesh / exclude_object: define printed footprint BEFORE start_gcode
    // so PRINT_START (BED_MESH_CALIBRATE ADAPTIVE=1 / KAMP) probes only around the object.
    if profile.flavor == Flavor::Klipper {
        if let Some((min_x, min_y, max_x, max_y)) = footprint_bbox(layers) {
            let cx = (min_x + max_x) * 0.5;
            let cy = (min_y + max_y) * 0.5;
            body.push_str(&format!(
                "EXCLUDE_OBJECT_DEFINE NAME=model CENTER={cx:.3},{cy:.3} POLYGON=[[{min_x:.3},{min_y:.3}],[{max_x:.3},{min_y:.3}],[{max_x:.3},{max_y:.3}],[{min_x:.3},{max_y:.3}]]\n"
            ));
        }
    }

    // Temperatures: set then wait, first-layer values (skipped when PRINT_START/START_PRINT owns heating).
    if !start_gcode_owns_heating(&profile.start_gcode) {
        body.push_str(&format!("M140 S{:.0}\n", profile.bed_temp_first_layer));
        body.push_str(&format!("M104 S{:.0}\n", profile.nozzle_temp_first_layer));
        body.push_str(&format!("M190 S{:.0}\n", profile.bed_temp_first_layer));
        body.push_str(&format!("M109 S{:.0}\n", profile.nozzle_temp_first_layer));
    }

    // Start G-code (verbatim apart from token substitution).
    if !profile.start_gcode.is_empty() {
        for line in profile.start_gcode.lines() {
            body.push_str(&substitute_tokens(line, profile));
            body.push('\n');
        }
        // Re-assert relative extrusion in case custom start G-code / PRINT_START switched to M82.
        body.push_str("M83\n");
    }
    body.push_str("G92 E0\n");

    // Pressure advance, once, right after start block + G92 E0.
    if profile.pressure_advance > 0.0 {
        match profile.flavor {
            Flavor::Klipper => {
                body.push_str(&format!(
                    "SET_PRESSURE_ADVANCE ADVANCE={:.3}\n",
                    profile.pressure_advance
                ));
            }
            // Best-effort Marlin pressure advance; Klipper is the declared target.
            Flavor::Marlin => {
                body.push_str(&format!("M900 K{:.3}\n", profile.pressure_advance));
            }
        }
    }

    for (layer_pos, layer) in layers.iter().enumerate() {
        // Layer-1 temperature change: set only, no waits.
        if layer.index == 1 {
            body.push_str(&format!("M140 S{:.0}\n", profile.bed_temp));
            body.push_str(&format!("M104 S{:.0}\n", profile.nozzle_temp));
        }
        if !profile.before_layer_change_gcode.is_empty() {
            for line in profile.before_layer_change_gcode.lines() {
                body.push_str(&substitute_layer_tokens(line, profile, layer.index, layer.z));
                body.push('\n');
            }
            // Re-assert relative extrusion in case custom layer hook switched to M82.
            body.push_str("M83\n");
        }
        body.push_str(";LAYER_CHANGE\n");
        body.push_str(&format!(";Z:{:.3}\n", layer.z));
        body.push_str(&format!(";HEIGHT:{:.3}\n", layer.thickness));

        // Layer-change retraction / Z positioning.
        let want_layer_retract = layer_pos > 0
            && profile.retract_on_layer_change
            && profile.retraction_length > 0.0
            && !retracted
            && current_xy.is_some();
        if want_layer_retract {
            body.push_str(&format!(
                "G1 E{:.5} F{:.0}\n",
                -profile.retraction_length,
                profile.retraction_speed * 60.0
            ));
            if profile.retraction_speed > 0.0 {
                print_time_secs += profile.retraction_length / profile.retraction_speed;
            }
            retracted = true;
            if profile.z_hop {
                let hop = effective_z_hop_height(layer.thickness, profile);
                let target_z = clamped_hop_z(layer.z, hop, profile.max_height);
                if current_z.map_or(true, |z| (z - target_z).abs() > 1e-9) {
                    body.push_str(&format!("G0 Z{:.3} F{:.0}\n", target_z, travel_feed));
                    if let Some(z) = current_z {
                        if profile.speed_travel > 0.0 {
                            print_time_secs += (target_z - z).abs() / profile.speed_travel;
                        }
                    }
                    current_z = Some(target_z);
                }
                hop_pending = true;
            } else if current_z.map_or(true, |z| (z - layer.z).abs() > 1e-9) {
                body.push_str(&format!("G0 Z{:.3} F{:.0}\n", layer.z, travel_feed));
                if let Some(z) = current_z {
                    if profile.speed_travel > 0.0 {
                        print_time_secs += (layer.z - z).abs() / profile.speed_travel;
                    }
                }
                current_z = Some(layer.z);
            }
        } else if current_z.map_or(true, |z| (z - layer.z).abs() > 1e-9) {
            body.push_str(&format!("G0 Z{:.3} F{:.0}\n", layer.z, travel_feed));
            if let Some(z) = current_z {
                if profile.speed_travel > 0.0 {
                    print_time_secs += (layer.z - z).abs() / profile.speed_travel;
                }
            }
            current_z = Some(layer.z);
        }
        if !profile.after_layer_change_gcode.is_empty() {
            for line in profile.after_layer_change_gcode.lines() {
                body.push_str(&substitute_layer_tokens(line, profile, layer.index, layer.z));
                body.push('\n');
            }
            body.push_str("M83\n");
        }

        let path_bboxes: Vec<(f64, f64, f64, f64)> =
            layer.paths.iter().map(path_bbox).collect();

        for (path_idx, path) in layer.paths.iter().enumerate() {
            if path.pts.len() < 2 {
                continue;
            }
            let effective_speed = effective_speeds[layer_pos][path_idx];

            let prev_role = last_role;
            if last_role != Some(path.role) {
                body.push_str(&format!(";TYPE:{:?}\n", path.role));
                last_role = Some(path.role);
            }

            let fan_pct = effective_fan_percent(layer.index, path.fan, profile);
            if (fan_pct - current_fan).abs() > 1e-9 {
                if fan_pct <= 0.0 {
                    body.push_str("M107\n");
                } else {
                    let s = (fan_pct / 100.0 * 255.0).round() as u32;
                    body.push_str(&format!("M106 S{}\n", s));
                }
                current_fan = fan_pct;
            }

            // Travel to path start, with safety-first smart retraction / Z-hop sequencing.
            // Z-hop is decoupled from retraction: ANY travel of any length that crosses
            // an extruded path of the layer or leaves the island MUST hop when z_hop is enabled.
            let dest = path.pts[0];
            let travel_dist = current_xy.map(|cur| cur.dist(dest)).unwrap_or(0.0);
            let (same_island, crosses_extruded) = if let Some(cur) = current_xy {
                if travel_dist > 1e-6 {
                    let same = !layer.regions.is_empty()
                        && segment_stays_inside_same_region(&layer.regions, cur, dest);
                    let crosses = same
                        && segment_crosses_extruded_paths(
                            &layer.paths[..path_idx],
                            &path_bboxes[..path_idx],
                            cur,
                            dest,
                        );
                    (same, crosses)
                } else {
                    (true, false)
                }
            } else {
                (true, false)
            };
            let safe_gap = is_safe_empty_infill_travel(
                travel_dist,
                prev_role,
                path.role,
                same_island,
                crosses_extruded,
            );
            let need_retract = !retracted
                && profile.retraction_length > 0.0
                && current_xy.is_some()
                && travel_dist > RETRACT_MIN_TRAVEL_MM
                && !safe_gap;
            if need_retract {
                body.push_str(&format!(
                    "G1 E{:.5} F{:.0}\n",
                    -profile.retraction_length,
                    profile.retraction_speed * 60.0
                ));
                if profile.retraction_speed > 0.0 {
                    print_time_secs += profile.retraction_length / profile.retraction_speed;
                }
                retracted = true;
            }
            let need_hop = profile.z_hop
                && !hop_pending
                && current_xy.is_some()
                && travel_dist > 1e-6
                && (need_retract || crosses_extruded || !same_island);
            if need_hop {
                let cur_z = current_z.unwrap_or(layer.z);
                let hop = effective_z_hop_height(layer.thickness, profile);
                let target_z = clamped_hop_z(cur_z, hop, profile.max_height);
                if (target_z - cur_z).abs() > 1e-9 {
                    body.push_str(&format!("G0 Z{:.3} F{:.0}\n", target_z, travel_feed));
                    if profile.speed_travel > 0.0 {
                        print_time_secs += (target_z - cur_z).abs() / profile.speed_travel;
                    }
                    current_z = Some(target_z);
                    hop_pending = true;
                }
            }
            let t_accel = travel_accel(layer.index, profile);
            if t_accel > 0.0 && (t_accel - current_accel).abs() > 1e-3 && travel_dist > 1e-6 {
                body.push_str(&format!("M204 S{:.0}\n", t_accel));
                current_accel = t_accel;
            }
            body.push_str(&format!(
                "G0 X{:.3} Y{:.3} F{:.0}\n",
                dest.x, dest.y, travel_feed
            ));
            if profile.speed_travel > 0.0 && travel_dist > 0.0 {
                print_time_secs += travel_dist / profile.speed_travel;
            }
            current_xy = Some(dest);
            if hop_pending {
                if current_z.map_or(true, |z| (z - layer.z).abs() > 1e-9) {
                    body.push_str(&format!("G0 Z{:.3} F{:.0}\n", layer.z, travel_feed));
                    if let Some(z) = current_z {
                        if profile.speed_travel > 0.0 {
                            print_time_secs += (layer.z - z).abs() / profile.speed_travel;
                        }
                    }
                }
                current_z = Some(layer.z);
                hop_pending = false;
            }

            let f_accel = feature_accel(path.role, layer.index, profile);
            if f_accel > 0.0 && (f_accel - current_accel).abs() > 1e-3 {
                body.push_str(&format!("M204 S{:.0}\n", f_accel));
                current_accel = f_accel;
            }

            // Extrusion segments.
            let mut destinations: Vec<crate::math::Vec2> =
                Vec::with_capacity(path.pts.len());
            destinations.extend_from_slice(&path.pts[1..]);
            if path.closed {
                destinations.push(path.pts[0]);
            }
            // Rounded-stadium bead cross-section (matches OrcaSlicer / PrusaSlicer),
            // avoiding the ~12% over-extrusion of a rectangular w*h model.
            let bead_area = (path.width - layer.thickness).max(0.0) * layer.thickness
                + PI * (layer.thickness * 0.5) * (layer.thickness * 0.5);
            let mut prev = dest;
            for dest_pt in destinations {
                let seg_len = prev.dist(dest_pt);
                if seg_len <= 1e-12 {
                    prev = dest_pt;
                    continue;
                }
                if retracted {
                    body.push_str(&format!(
                        "G1 E{:.5} F{:.0}\n",
                        profile.retraction_length,
                        profile.deretraction_speed * 60.0
                    ));
                    if profile.deretraction_speed > 0.0 {
                        print_time_secs +=
                            profile.retraction_length / profile.deretraction_speed;
                    }
                    retracted = false;
                }
                let delta_e = if filament_area > 0.0 {
                    bead_area * seg_len * path.flow * profile.flow_ratio / filament_area
                } else {
                    0.0
                };
                if delta_e > 0.0 {
                    filament_mm += delta_e;
                }
                if effective_speed > 0.0 {
                    print_time_secs += seg_len / effective_speed;
                }
                body.push_str(&format!(
                    "G1 X{:.3} Y{:.3} E{:.5} F{:.0}\n",
                    dest_pt.x,
                    dest_pt.y,
                    delta_e,
                    effective_speed * 60.0
                ));
                prev = dest_pt;
                current_xy = Some(dest_pt);
            }
        }
    }

    body.push_str("M107\n");
    if !profile.end_gcode.is_empty() {
        for line in profile.end_gcode.lines() {
            body.push_str(&substitute_tokens(line, profile));
            body.push('\n');
        }
    }

    let filament_cm3 = if filament_area > 0.0 {
        filament_mm * filament_area / 1000.0
    } else {
        0.0
    };
    let filament_g = filament_cm3 * profile.filament_density;
    let stats = GcodeStats {
        layer_count: layers.len(),
        filament_mm,
        filament_g,
        filament_cm3,
        print_time_secs,
    };

    let mut out = String::new();
    out.push_str("; generated by just-slicer\n");
    out.push_str(&format!("; flavour: {}\n", flavour_name(&profile.flavor)));
    out.push_str(&format!("; total filament used [g] = {:.2}\n", stats.filament_g));
    out.push_str(&format!("; filament used [cm3] = {:.2}\n", stats.filament_cm3));
    out.push_str(&format!("; filament used [mm] = {:.1}\n", stats.filament_mm));
    out.push_str(&format!(
        "; estimated printing time (normal mode) = {:.0}s\n",
        stats.print_time_secs
    ));
    out.push_str(&format!("; total layers count = {}\n", stats.layer_count));
    out.push_str(&format!("; layer_height = {:.3}\n", profile.layer_height));
    out.push_str("G21\n");
    out.push_str("G90\n");
    out.push_str("M83\n");
    out.push_str(&body);
    (out, stats)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::math::Vec2;
    use crate::toolpath::Path;

    fn make_path(
        role: Role,
        pts: &[(f64, f64)],
        closed: bool,
        width: f64,
        speed: f64,
    ) -> Path {
        Path {
            role,
            pts: pts.iter().map(|&(x, y)| Vec2::new(x, y)).collect(),
            closed,
            width,
            speed,
            flow: 1.0,
            fan: None,
        }
    }

    fn make_layer(index: usize, z: f64, thickness: f64, paths: Vec<Path>) -> ToolLayer {
        ToolLayer {
            index,
            z,
            thickness,
            paths,
            regions: Vec::new(),
        }
    }

    fn base_profile() -> Profile {
        let mut p = Profile::default();
        p.min_layer_time = 0.0;
        p.retraction_length = 0.0;
        p.fan_disable_first_layers = 0;
        p.pressure_advance = 0.0;
        // Isolate tests from the default end G-code's own `G1 E-4` move.
        p.start_gcode = String::new();
        p.end_gcode = String::new();
        p
    }

    fn token_f64(line: &str, prefix: char) -> Option<f64> {
        for tok in line.split_whitespace() {
            if tok.starts_with(prefix) {
                return tok[1..].parse::<f64>().ok();
            }
        }
        None
    }

    fn extrusion_lines(gcode: &str) -> Vec<&str> {
        gcode
            .lines()
            .filter(|l| l.starts_with("G1 X"))
            .collect()
    }

    #[test]
    fn a_closed_square_e_math_and_feed() {
        let mut p = base_profile();
        p.flow_ratio = 1.0;
        let path = make_path(
            Role::OuterWall,
            &[(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)],
            true,
            0.42,
            40.0,
        );
        let layers = vec![make_layer(0, 0.2, 0.2, vec![path])];
        let (gcode, stats) = write_gcode(&layers, &p);
        assert!(gcode.contains("\nM83\n"), "relative extrusion M83 missing: {}", gcode);
        assert!(!gcode.contains("\nM82\n"), "absolute extrusion M82 must not be emitted: {}", gcode);
        let lines = extrusion_lines(&gcode);
        assert_eq!(lines.len(), 4, "closed square must have 4 segments: {}", gcode);
        let area = std::f64::consts::PI * (p.filament_diameter / 2.0).powi(2);
        let bead_area = (0.42 - 0.2) * 0.2 + std::f64::consts::PI * 0.1 * 0.1;
        let expected_delta = bead_area * 10.0 * 1.0 * p.flow_ratio / area;
        for line in &lines {
            assert!(line.contains("F2400"), "feed must be F2400: {}", line);
            let delta = token_f64(line, 'E').expect("extrusion line has E");
            assert!(
                (delta - expected_delta).abs() < 1e-4,
                "relative delta {} vs expected {} in {}",
                delta,
                expected_delta,
                line
            );
        }
        assert!((stats.filament_mm - expected_delta * 4.0).abs() < 1e-4);
        assert_eq!(stats.layer_count, 1);
    }

    #[test]
    fn b_retraction_and_z_hop_over_long_travel() {
        let mut p = base_profile();
        p.retraction_length = 0.8;
        p.retraction_speed = 40.0;
        p.deretraction_speed = 30.0;
        p.z_hop = true;
        p.z_hop_height = 0.4;
        let first = make_path(Role::OuterWall, &[(0.0, 0.0), (10.0, 0.0)], false, 0.42, 40.0);
        let second = make_path(Role::OuterWall, &[(20.0, 0.0), (30.0, 0.0)], false, 0.42, 40.0);
        let layers = vec![make_layer(0, 0.2, 0.2, vec![first, second])];
        let (gcode, _stats) = write_gcode(&layers, &p);
        let lines: Vec<&str> = gcode.lines().collect();
        // Pure-E lines are retract / deretract moves.
        let e_lines: Vec<(usize, f64)> = lines
            .iter()
            .enumerate()
            .filter(|(_, l)| l.starts_with("G1 E"))
            .map(|(i, l)| (i, token_f64(l, 'E').expect("E value")))
            .collect();
        assert_eq!(e_lines.len(), 2, "expected retract+deretract: {}", gcode);
        let (retract_idx, retract_e) = e_lines[0];
        let (deretract_idx, deretract_e) = e_lines[1];
        assert!(
            (retract_e + 0.8).abs() < 1e-4,
            "relative retract must be -0.8: got {}",
            retract_e
        );
        assert!(
            (deretract_e - 0.8).abs() < 1e-4,
            "relative deretract must be +0.8: got {}",
            deretract_e
        );
        assert!(retract_idx < deretract_idx);
        // A Z lift above the layer Z must appear between retract and deretract.
        let between = &lines[retract_idx + 1..deretract_idx];
        let has_lift = between.iter().any(|l| {
            l.starts_with("G0 Z") && token_f64(l, 'Z').map(|z| z > 0.2 + 1e-9).unwrap_or(false)
        });
        assert!(has_lift, "Z-hop lift missing between retract/deretract: {}", gcode);
        let has_lower = between.iter().any(|l| {
            l.starts_with("G0 Z") && token_f64(l, 'Z').map(|z| (z - 0.2).abs() < 1e-9).unwrap_or(false)
        });
        assert!(has_lower, "Z-hop lower missing: {}", gcode);
    }

    #[test]
    fn c_pressure_advance_per_flavour() {
        let mut p = base_profile();
        p.pressure_advance = 0.04;
        p.flavor = Flavor::Klipper;
        let (gcode, _) = write_gcode(&[], &p);
        assert!(
            gcode.contains("SET_PRESSURE_ADVANCE ADVANCE=0.040"),
            "klipper PA missing: {}",
            gcode
        );
        assert!(!gcode.contains("M900"), "marlin PA must not appear for klipper");

        p.flavor = Flavor::Marlin;
        let (gcode, _) = write_gcode(&[], &p);
        assert!(gcode.contains("M900 K0.040"), "marlin PA missing: {}", gcode);
        assert!(!gcode.contains("SET_PRESSURE_ADVANCE"));

        p.pressure_advance = 0.0;
        p.flavor = Flavor::Klipper;
        let (gcode, _) = write_gcode(&[], &p);
        assert!(!gcode.contains("SET_PRESSURE_ADVANCE"));
        assert!(!gcode.contains("M900"));
    }

    #[test]
    fn d_fan_disable_first_layers_and_bridge_restore() {
        // Disabled on layer 0, enabled on layer 1.
        let mut p = base_profile();
        p.fan_disable_first_layers = 1;
        p.fan_min = 40.0;
        p.fan_max = 100.0;
        let layer0 = make_layer(
            0,
            0.2,
            0.2,
            vec![make_path(Role::OuterWall, &[(0.0, 0.0), (10.0, 0.0)], false, 0.42, 40.0)],
        );
        let layer1 = make_layer(
            1,
            0.4,
            0.2,
            vec![make_path(Role::OuterWall, &[(0.0, 0.0), (10.0, 0.0)], false, 0.42, 40.0)],
        );
        let (gcode, _) = write_gcode(&[layer0, layer1], &p);
        let sections: Vec<&str> = gcode.split(";LAYER_CHANGE").collect();
        assert_eq!(sections.len(), 3, "two layers expected: {}", gcode);
        assert!(
            !sections[1].contains("M106"),
            "layer 0 fan must stay off: {}",
            sections[1]
        );
        assert!(
            sections[2].contains("M106 S255"),
            "layer 1 fan must be M106 S255: {}",
            sections[2]
        );

        // Bridge fan overrides the layer fan and is restored afterwards.
        let mut p2 = base_profile();
        p2.fan_disable_first_layers = 0;
        p2.fan_min = 40.0;
        p2.fan_max = 50.0;
        let mut bridge = make_path(Role::Bridge, &[(20.0, 0.0), (30.0, 0.0)], false, 0.42, 25.0);
        bridge.fan = Some(100.0);
        let layer = make_layer(
            0,
            0.2,
            0.2,
            vec![
                make_path(Role::OuterWall, &[(0.0, 0.0), (10.0, 0.0)], false, 0.42, 40.0),
                bridge,
                make_path(Role::OuterWall, &[(40.0, 0.0), (50.0, 0.0)], false, 0.42, 40.0),
            ],
        );
        let (gcode2, _) = write_gcode(&[layer], &p2);
        let fan_lines: Vec<&str> = gcode2
            .lines()
            .filter(|l| l.starts_with("M106"))
            .collect();
        assert_eq!(
            fan_lines,
            vec!["M106 S128", "M106 S255", "M106 S128"],
            "bridge fan must override then restore: {}",
            gcode2
        );
    }

    #[test]
    fn e_min_layer_time_slowdown_floor() {
        let mut p = base_profile();
        p.min_layer_time = 100.0;
        p.min_print_speed = 10.0;
        let layer = make_layer(
            0,
            0.2,
            0.2,
            vec![make_path(Role::OuterWall, &[(0.0, 0.0), (10.0, 0.0)], false, 0.42, 40.0)],
        );
        let (gcode, _) = write_gcode(&[layer], &p);
        let lines = extrusion_lines(&gcode);
        assert_eq!(lines.len(), 1);
        for line in &lines {
            let f = token_f64(line, 'F').expect("feed");
            assert!(f < 2400.0, "slowdown must lower feed below F2400: {}", line);
            assert!(
                (f - 600.0).abs() < 1e-9,
                "feed must floor at min_print_speed*60=600: {}",
                line
            );
        }
    }

    #[test]
    fn f_empty_input_is_total() {
        let p = Profile::default();
        let (gcode, stats) = write_gcode(&[], &p);
        assert_eq!(stats.layer_count, 0);
        assert_eq!(stats.filament_mm, 0.0);
        assert_eq!(stats.filament_g, 0.0);
        assert_eq!(stats.filament_cm3, 0.0);
        assert_eq!(stats.print_time_secs, 0.0);
        assert!(gcode.contains("; generated by just-slicer"));
        assert!(gcode.contains("G92 E0"));
        assert!(gcode.contains("M107"));
        // Default end G-code must be present at the very end.
        assert!(
            gcode.trim_end().ends_with("M84"),
            "end gcode missing: {}",
            gcode
        );
        for line in p.end_gcode.lines() {
            assert!(gcode.contains(line), "end line missing: {}", line);
        }
    }

    #[test]
    fn g_klipper_macros_skip_heat_and_fire_layer_hooks() {
        let mut p = Profile::default();
        p.start_gcode = "PRINT_START BED={bed_temp_first_layer} EXTRUDER={nozzle_temp_first_layer}".into();
        p.end_gcode = "PRINT_END".into();
        p.before_layer_change_gcode = "BEFORE_LAYER_CHANGE LAYER={layer_num} HEIGHT={layer_z}".into();
        p.after_layer_change_gcode = "AFTER_LAYER_CHANGE LAYER={layer_num} HEIGHT={layer_z}".into();
        let layers = vec![ToolLayer {
            index: 0,
            z: 0.28,
            thickness: 0.28,
            paths: Vec::new(),
            regions: Vec::new(),
        }];
        let (gcode, _) = write_gcode(&layers, &p);
        assert!(!gcode.contains("M190 S"), "PRINT_START must skip built-in M190");
        assert!(!gcode.contains("M109 S"), "PRINT_START must skip built-in M109");
        assert!(gcode.contains("PRINT_START BED=65 EXTRUDER=215"));
        assert!(gcode.contains("BEFORE_LAYER_CHANGE LAYER=0 HEIGHT=0.280"));
        assert!(gcode.contains("AFTER_LAYER_CHANGE LAYER=0 HEIGHT=0.280"));
        assert!(gcode.trim_end().ends_with("PRINT_END"));
    }

    #[test]
    fn h_klipper_emits_exclude_object_define_before_start() {
        let mut p = Profile::default();
        p.start_gcode = "PRINT_START BED={bed_temp_first_layer} EXTRUDER={nozzle_temp_first_layer}".into();
        let layers = vec![ToolLayer {
            index: 0,
            z: 0.28,
            thickness: 0.28,
            paths: vec![Path {
                role: Role::OuterWall,
                pts: vec![
                    crate::math::Vec2::new(100.0, 90.0),
                    crate::math::Vec2::new(140.0, 90.0),
                    crate::math::Vec2::new(140.0, 150.0),
                    crate::math::Vec2::new(100.0, 150.0),
                ],
                closed: true,
                width: 0.42,
                speed: 40.0,
                flow: 1.0,
                fan: None,
            }],
            regions: Vec::new(),
        }];
        let (gcode, _) = write_gcode(&layers, &p);
        let def_pos = gcode
            .find("EXCLUDE_OBJECT_DEFINE NAME=model CENTER=120.000,120.000 POLYGON=[[100.000,90.000],[140.000,90.000],[140.000,150.000],[100.000,150.000]]")
            .expect("missing EXCLUDE_OBJECT_DEFINE");
        let start_pos = gcode.find("PRINT_START").expect("missing PRINT_START");
        assert!(def_pos < start_pos, "EXCLUDE_OBJECT_DEFINE must precede PRINT_START");
    }

    #[test]
    fn i_clever_zhop_auto_height_and_smart_skip() {
        use crate::polygon::{Poly, Region};
        let mut p = base_profile();
        p.retraction_length = 0.8;
        p.retraction_speed = 40.0;
        p.deretraction_speed = 30.0;
        // Auto Z-hop: default on, height=0 -> derived from layer thickness (0.2 -> 0.4).
        p.z_hop = true;
        p.z_hop_height = 0.0;
        p.max_height = 10.0;

        let island = Region {
            outer: Poly {
                pts: vec![
                    Vec2::new(0.0, 0.0),
                    Vec2::new(30.0, 0.0),
                    Vec2::new(30.0, 30.0),
                    Vec2::new(0.0, 30.0),
                ],
            },
            holes: Vec::new(),
        };

        // 1) Short 4mm Infill -> Infill in empty gap inside same island: NO retract, NO Z-hop.
        let i1 = make_path(Role::Infill, &[(5.0, 5.0), (20.0, 5.0)], false, 0.45, 80.0);
        let i2 = make_path(Role::Infill, &[(20.0, 9.0), (5.0, 9.0)], false, 0.45, 80.0);
        let (gcode_gap, _) = write_gcode(
            &[ToolLayer {
                index: 0,
                z: 0.2,
                thickness: 0.2,
                paths: vec![i1, i2],
                regions: vec![island],
            }],
            &p,
        );
        assert!(
            !gcode_gap.contains("G0 Z0.600"),
            "short empty-gap infill travel should skip Z-hop: {}",
            gcode_gap
        );

        // 2) Short 4mm OuterWall -> Support (uncertain / leaves object): retract WITH auto 0.4mm Z-hop (Z0.2 -> Z0.6).
        let s2 = make_path(Role::Support, &[(9.0, 0.0), (14.0, 0.0)], false, 0.42, 40.0);
        let (gcode_sup, _) = write_gcode(&[make_layer(0, 0.2, 0.2, vec![
            make_path(Role::OuterWall, &[(0.0, 0.0), (5.0, 0.0)], false, 0.42, 40.0),
            s2,
        ])], &p);
        assert!(
            gcode_sup.contains("G0 Z0.600"),
            "wall-to-support travel should auto Z-hop to 0.600: {}",
            gcode_sup
        );

        // 3) Clamps hop to max_height.
        let (gcode_top, _) = write_gcode(&[make_layer(0, 9.8, 0.2, vec![
            make_path(Role::OuterWall, &[(0.0, 0.0), (5.0, 0.0)], false, 0.42, 40.0),
            make_path(Role::Support, &[(9.0, 0.0), (14.0, 0.0)], false, 0.42, 40.0),
        ])], &p);
        assert!(
            gcode_top.contains("G0 Z10.000") && !gcode_top.contains("G0 Z10.200"),
            "Z-hop must clamp to max_height: {}",
            gcode_top
        );
    }

    #[test]
    fn j_before_layer_change_g92_e0_and_custom_macros_no_spike() {
        let mut p = base_profile();
        p.flow_ratio = 1.0;
        p.retraction_length = 0.8;
        p.retraction_speed = 40.0;
        p.deretraction_speed = 30.0;
        p.retract_on_layer_change = true;
        // Simulate custom start/layer G-code that resets E (G92 E0) and even switches to M82.
        p.start_gcode =
            "PRINT_START BED={bed_temp_first_layer} EXTRUDER={nozzle_temp_first_layer}\nM82\nG92 E0"
                .into();
        p.before_layer_change_gcode =
            "BEFORE_LAYER_CHANGE LAYER={layer_num} HEIGHT={layer_z}\nM82\nG92 E0".into();
        p.after_layer_change_gcode =
            "AFTER_LAYER_CHANGE LAYER={layer_num} HEIGHT={layer_z}\nG92 E0".into();
        p.end_gcode = Profile::default().end_gcode;

        let sq_a = make_path(
            Role::OuterWall,
            &[(0.0, 0.0), (20.0, 0.0), (20.0, 20.0), (0.0, 20.0)],
            true,
            0.42,
            40.0,
        );
        let sq_b = make_path(
            Role::OuterWall,
            &[(40.0, 0.0), (60.0, 0.0), (60.0, 20.0), (40.0, 20.0)],
            true,
            0.42,
            40.0,
        );
        let layers = vec![
            make_layer(0, 0.2, 0.2, vec![sq_a.clone(), sq_b.clone()]),
            make_layer(1, 0.4, 0.2, vec![sq_a.clone(), sq_b.clone()]),
            make_layer(2, 0.6, 0.2, vec![sq_a, sq_b]),
        ];

        let (gcode, stats) = write_gcode(&layers, &p);

        let area = std::f64::consts::PI * (p.filament_diameter / 2.0).powi(2);
        let bead_area = (0.42 - 0.2) * 0.2 + std::f64::consts::PI * 0.1 * 0.1;
        let expected_seg_delta = bead_area * 20.0 / area;

        // Simulate firmware execution, treating BEFORE_LAYER_CHANGE as also running G92 E0.
        let mut relative_e = false;
        let mut e_pos = 0.0_f64;
        let mut net_physical_e = 0.0_f64;
        let mut max_pos_delta = 0.0_f64;
        let mut saw_end_retract = false;
        let mut in_end_gcode = false;

        for raw in gcode.lines() {
            let line = raw.split(';').next().unwrap_or("").trim();
            if line.is_empty() {
                continue;
            }
            if line == "M400" {
                in_end_gcode = true;
            }
            if line == "M83" {
                relative_e = true;
                continue;
            }
            if line == "M82" {
                relative_e = false;
                continue;
            }
            if line.starts_with("G92") || line.starts_with("BEFORE_LAYER_CHANGE") {
                if let Some(e) = token_f64(line, 'E') {
                    e_pos = e;
                } else if line.starts_with("BEFORE_LAYER_CHANGE") {
                    e_pos = 0.0;
                }
                continue;
            }
            if line.starts_with("G1 ") {
                if let Some(e_arg) = token_f64(line, 'E') {
                    assert!(
                        relative_e,
                        "extruder must be in M83 relative mode on move: {}",
                        line
                    );
                    let delta = if relative_e { e_arg } else { e_arg - e_pos };
                    e_pos += delta;
                    if in_end_gcode {
                        assert!(
                            (delta + 4.0).abs() < 1e-4,
                            "end_gcode retract must be -4.0mm, got {} on {}",
                            delta,
                            line
                        );
                        saw_end_retract = true;
                    } else {
                        net_physical_e += delta;
                        if delta > max_pos_delta {
                            max_pos_delta = delta;
                        }
                        if line.contains('X') {
                            assert!(
                                (delta - expected_seg_delta).abs() < 1e-4,
                                "segment delta {} != expected {} on {}",
                                delta,
                                expected_seg_delta,
                                line
                            );
                        } else {
                            assert!(
                                (delta.abs() - p.retraction_length).abs() < 1e-4,
                                "retract/deretract delta {} != +/-{} on {}",
                                delta,
                                p.retraction_length,
                                line
                            );
                        }
                    }
                }
            }
        }

        assert!(saw_end_retract, "default end_gcode retract was not observed");
        assert!(
            max_pos_delta <= expected_seg_delta.max(p.retraction_length) + 1e-4,
            "unexpected extrusion spike: max_pos_delta={} vs expected_seg_delta={}",
            max_pos_delta,
            expected_seg_delta
        );
        assert!(
            (net_physical_e - stats.filament_mm).abs() < 1e-3,
            "simulated net physical extrusion {} != stats.filament_mm {}",
            net_physical_e,
            stats.filament_mm
        );
    }

    #[test]
    fn k_smart_zhop_gap_vs_crossing_infill_line() {
        use crate::polygon::{Poly, Region};
        let mut p = base_profile();
        p.retraction_length = 0.8;
        p.retraction_speed = 40.0;
        p.deretraction_speed = 30.0;
        p.z_hop = true;
        p.z_hop_height = 0.4;

        let island = Region {
            outer: Poly {
                pts: vec![
                    Vec2::new(0.0, 0.0),
                    Vec2::new(40.0, 0.0),
                    Vec2::new(40.0, 40.0),
                    Vec2::new(0.0, 40.0),
                ],
            },
            holes: Vec::new(),
        };

        // 1) Travel in empty gap between parallel infill lines (same island, short) -> NO retract, NO Z-hop.
        let inf1 = make_path(Role::Infill, &[(5.0, 5.0), (20.0, 5.0)], false, 0.45, 100.0);
        let inf2 = make_path(Role::Infill, &[(20.0, 10.0), (5.0, 10.0)], false, 0.45, 100.0);
        let layer_gap = ToolLayer {
            index: 1,
            z: 0.4,
            thickness: 0.2,
            paths: vec![inf1, inf2],
            regions: vec![island.clone()],
        };
        let (gcode_gap, _) = write_gcode(&[layer_gap], &p);
        assert_eq!(
            gcode_gap.lines().filter(|l| l.starts_with("G1 E-")).count(),
            0,
            "short travel in empty gap between infill lines must not retract: {}",
            gcode_gap
        );
        assert_eq!(
            gcode_gap.lines().filter(|l| l.starts_with("G0 Z0.800")).count(),
            0,
            "short travel in empty gap between infill lines must not Z-hop: {}",
            gcode_gap
        );

        // 2) Travel crossing an already-extruded infill line inside the same island -> MUST retract + Z-hop!
        //    Path 1: horizontal y=10 from x=5..25.
        //    Path 2: horizontal y=5 from x=15..16 (ends at (16, 5)).
        //    Path 3: starts at (16, 15) -> travel (16,5)->(16,15) crosses Path 1 at (16,10)!
        let cross_layer = ToolLayer {
            index: 1,
            z: 0.4,
            thickness: 0.2,
            paths: vec![
                make_path(Role::Infill, &[(5.0, 10.0), (25.0, 10.0)], false, 0.45, 100.0),
                make_path(Role::Infill, &[(15.0, 5.0), (16.0, 5.0)], false, 0.45, 100.0),
                make_path(Role::Infill, &[(16.0, 15.0), (25.0, 15.0)], false, 0.45, 100.0),
            ],
            regions: vec![island.clone()],
        };
        let (gcode_cross, _) = write_gcode(&[cross_layer], &p);
        assert!(
            gcode_cross.lines().filter(|l| l.starts_with("G1 E-")).count() >= 1,
            "travel crossing an extruded infill line must retract: {}",
            gcode_cross
        );
        assert!(
            gcode_cross.contains("G0 Z0.800"),
            "travel crossing an extruded infill line must Z-hop: {}",
            gcode_cross
        );

        // 3) Long (>15mm) travel even in empty space -> safety first: retract + Z-hop!
        let inf_a = make_path(Role::Infill, &[(5.0, 5.0), (10.0, 5.0)], false, 0.45, 100.0);
        let inf_b = make_path(Role::Infill, &[(30.0, 5.0), (35.0, 5.0)], false, 0.45, 100.0);
        let layer_long = ToolLayer {
            index: 1,
            z: 0.4,
            thickness: 0.2,
            paths: vec![inf_a, inf_b],
            regions: vec![island],
        };
        let (gcode_long, _) = write_gcode(&[layer_long], &p);
        assert_eq!(gcode_long.lines().filter(|l| l.starts_with("G1 E-")).count(), 1);
        assert!(
            gcode_long.contains("G0 Z0.800"),
            "long travel must Z-hop (safety first): {}",
            gcode_long
        );
    }

    #[test]
    fn l_smart_zhop_hops_when_crossing_wall_or_leaving_object() {
        use crate::polygon::{Poly, Region};
        let mut p = base_profile();
        p.retraction_length = 0.8;
        p.retraction_speed = 40.0;
        p.deretraction_speed = 30.0;
        p.z_hop = true;
        p.z_hop_height = 0.4;

        // 1) Crossing a wall inside the same island (OuterWall -> InnerWall -> Infill): MUST retract + Z-hop.
        let r_single = Region {
            outer: Poly {
                pts: vec![
                    Vec2::new(0.0, 0.0),
                    Vec2::new(30.0, 0.0),
                    Vec2::new(30.0, 30.0),
                    Vec2::new(0.0, 30.0),
                ],
            },
            holes: Vec::new(),
        };
        let inner_wall = make_path(
            Role::InnerWall,
            &[(2.0, 2.0), (28.0, 2.0), (28.0, 28.0), (2.0, 28.0)],
            true,
            0.45,
            60.0,
        );
        let outer_wall = make_path(
            Role::OuterWall,
            &[(1.0, 1.0), (29.0, 1.0), (29.0, 29.0), (1.0, 29.0)],
            true,
            0.42,
            40.0,
        );
        let infill_inside = make_path(Role::Infill, &[(5.0, 5.0), (25.0, 5.0)], false, 0.45, 100.0);
        let layer_wall = ToolLayer {
            index: 1,
            z: 0.4,
            thickness: 0.2,
            paths: vec![inner_wall, outer_wall, infill_inside],
            regions: vec![r_single],
        };
        let (gcode_wall, _) = write_gcode(&[layer_wall], &p);
        assert!(
            gcode_wall.lines().filter(|l| l.starts_with("G1 E-")).count() >= 1,
            "crossing wall to infill must retract: {}",
            gcode_wall
        );
        assert!(
            gcode_wall.contains("G0 Z0.800"),
            "crossing wall to infill must Z-hop: {}",
            gcode_wall
        );

        // 2) Leaving the object (two separate islands): MUST retract + Z-hop.
        let r1 = Region {
            outer: Poly {
                pts: vec![
                    Vec2::new(0.0, 0.0),
                    Vec2::new(15.0, 0.0),
                    Vec2::new(15.0, 15.0),
                    Vec2::new(0.0, 15.0),
                ],
            },
            holes: Vec::new(),
        };
        let r2 = Region {
            outer: Poly {
                pts: vec![
                    Vec2::new(20.0, 0.0),
                    Vec2::new(35.0, 0.0),
                    Vec2::new(35.0, 15.0),
                    Vec2::new(20.0, 15.0),
                ],
            },
            holes: Vec::new(),
        };
        let layer_two = ToolLayer {
            index: 1,
            z: 0.4,
            thickness: 0.2,
            paths: vec![
                make_path(Role::Infill, &[(2.0, 5.0), (13.0, 5.0)], false, 0.45, 100.0),
                make_path(Role::Infill, &[(22.0, 5.0), (33.0, 5.0)], false, 0.45, 100.0),
            ],
            regions: vec![r1, r2],
        };
        let (gcode_two, _) = write_gcode(&[layer_two], &p);
        assert_eq!(gcode_two.lines().filter(|l| l.starts_with("G1 E-")).count(), 1);
        assert!(
            gcode_two.contains("G0 Z0.800"),
            "leaving object to another island must Z-hop: {}",
            gcode_two
        );

        // 3) Single island with a hole: travel crosses hole perimeter (leaves object) -> MUST retract + Z-hop.
        let r_hole = Region {
            outer: Poly {
                pts: vec![
                    Vec2::new(0.0, 0.0),
                    Vec2::new(30.0, 0.0),
                    Vec2::new(30.0, 30.0),
                    Vec2::new(0.0, 30.0),
                ],
            },
            holes: vec![Poly {
                pts: vec![
                    Vec2::new(10.0, 10.0),
                    Vec2::new(10.0, 20.0),
                    Vec2::new(20.0, 20.0),
                    Vec2::new(20.0, 10.0),
                ],
            }],
        };
        let layer_hole = ToolLayer {
            index: 1,
            z: 0.4,
            thickness: 0.2,
            paths: vec![
                make_path(Role::Infill, &[(2.0, 15.0), (8.0, 15.0)], false, 0.45, 100.0),
                make_path(Role::Infill, &[(22.0, 15.0), (28.0, 15.0)], false, 0.45, 100.0),
            ],
            regions: vec![r_hole],
        };
        let (gcode_hole, _) = write_gcode(&[layer_hole], &p);
        assert_eq!(gcode_hole.lines().filter(|l| l.starts_with("G1 E-")).count(), 1);
        assert!(
            gcode_hole.contains("G0 Z0.800"),
            "travel crossing hole perimeter must Z-hop: {}",
            gcode_hole
        );
    }

    #[test]
    fn m_emits_m204_accelerations_when_configured() {
        let mut p = base_profile();
        p.accel_default = 1000.0;
        p.accel_first_layer = 500.0;
        p.accel_outer_wall = 800.0;
        let l0 = make_layer(
            0,
            0.2,
            0.2,
            vec![make_path(Role::OuterWall, &[(0.0, 0.0), (10.0, 0.0)], false, 0.42, 40.0)],
        );
        let l1 = make_layer(
            1,
            0.4,
            0.2,
            vec![
                make_path(Role::OuterWall, &[(0.0, 0.0), (10.0, 0.0)], false, 0.42, 40.0),
                make_path(Role::Infill, &[(2.0, 2.0), (8.0, 2.0)], false, 0.45, 100.0),
            ],
        );
        let (gcode, _) = write_gcode(&[l0, l1], &p);
        assert!(gcode.contains("M204 S500\n"), "first layer accel missing: {}", gcode);
        assert!(gcode.contains("M204 S800\n"), "outer wall accel missing: {}", gcode);
        assert!(gcode.contains("M204 S1000\n"), "default/infill accel missing: {}", gcode);
    }

    #[test]
    fn n_zhop_decoupled_from_retract_for_short_crossings_and_zero_retract() {
        use crate::polygon::{Poly, Region};
        let island = Region {
            outer: Poly {
                pts: vec![
                    Vec2::new(0.0, 0.0),
                    Vec2::new(40.0, 0.0),
                    Vec2::new(40.0, 40.0),
                    Vec2::new(0.0, 40.0),
                ],
            },
            holes: Vec::new(),
        };

        // 1) Short <=2.0mm travel (1.2mm) crossing an extruded wall:
        //    no retract (<= RETRACT_MIN_TRAVEL_MM), but MUST Z-hop!
        let mut p = base_profile();
        p.retraction_length = 0.8;
        p.retraction_speed = 40.0;
        p.deretraction_speed = 30.0;
        p.z_hop = true;
        p.z_hop_height = 0.4;

        let layer_short_cross = ToolLayer {
            index: 1,
            z: 0.4,
            thickness: 0.2,
            paths: vec![
                // Horizontal wall at y=10 from x=5..25.
                make_path(Role::OuterWall, &[(5.0, 10.0), (25.0, 10.0)], false, 0.42, 40.0),
                // Ends at (15, 9.4), 0.6mm below wall.
                make_path(Role::InnerWall, &[(10.0, 9.4), (15.0, 9.4)], false, 0.45, 60.0),
                // Starts at (15, 10.6), 0.6mm above wall -> 1.2mm travel crosses y=10!
                make_path(Role::Infill, &[(15.0, 10.6), (20.0, 10.6)], false, 0.45, 100.0),
            ],
            regions: vec![island.clone()],
        };
        let (gcode_short, _) = write_gcode(&[layer_short_cross], &p);
        assert!(
            gcode_short.contains("G0 Z0.800"),
            "short <=2mm travel crossing extruded wall must Z-hop: {}",
            gcode_short
        );
        // The 1.2mm travel itself should not trigger a retract, though the first travel
        // (25,10)->(10,9.4) is >2mm and retracts; verify the second travel (15,9.4)->(15,10.6) hops.
        let after_second_extrude = gcode_short
            .split("X15.000 Y9.400")
            .nth(1)
            .expect("second path end missing");
        let before_third_travel = after_second_extrude
            .split("G0 X15.000 Y10.600")
            .next()
            .expect("third path travel missing");
        assert!(
            before_third_travel.contains("G0 Z0.800"),
            "1.2mm crossing travel must Z-hop before XY move: {}",
            before_third_travel
        );
        assert!(
            !before_third_travel.contains("G1 E-"),
            "1.2mm travel may skip retract while still hopping: {}",
            before_third_travel
        );

        // 2) retraction_length == 0.0: travel crossing extruded path MUST still Z-hop.
        let mut p_no_ret = base_profile();
        p_no_ret.retraction_length = 0.0;
        p_no_ret.z_hop = true;
        p_no_ret.z_hop_height = 0.4;
        let layer_no_ret = ToolLayer {
            index: 1,
            z: 0.4,
            thickness: 0.2,
            paths: vec![
                make_path(Role::OuterWall, &[(5.0, 10.0), (25.0, 10.0)], false, 0.42, 40.0),
                make_path(Role::Infill, &[(15.0, 5.0), (16.0, 5.0)], false, 0.45, 100.0),
                make_path(Role::Infill, &[(16.0, 15.0), (25.0, 15.0)], false, 0.45, 100.0),
            ],
            regions: vec![island],
        };
        let (gcode_no_ret, _) = write_gcode(&[layer_no_ret], &p_no_ret);
        assert_eq!(
            gcode_no_ret.lines().filter(|l| l.starts_with("G1 E-")).count(),
            0,
            "retraction_length=0 must not emit retracts: {}",
            gcode_no_ret
        );
        assert!(
            gcode_no_ret.contains("G0 Z0.800"),
            "crossing travel must Z-hop even when retraction_length==0: {}",
            gcode_no_ret
        );

        // 3) Short <=2mm travel leaving island (two islands 1.0mm apart): MUST Z-hop.
        let r1 = Region {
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
        let r2 = Region {
            outer: Poly {
                pts: vec![
                    Vec2::new(11.0, 0.0),
                    Vec2::new(20.0, 0.0),
                    Vec2::new(20.0, 10.0),
                    Vec2::new(11.0, 10.0),
                ],
            },
            holes: Vec::new(),
        };
        let layer_gap_islands = ToolLayer {
            index: 1,
            z: 0.4,
            thickness: 0.2,
            paths: vec![
                make_path(Role::Infill, &[(2.0, 5.0), (9.5, 5.0)], false, 0.45, 100.0),
                make_path(Role::Infill, &[(11.3, 5.0), (18.0, 5.0)], false, 0.45, 100.0),
            ],
            regions: vec![r1, r2],
        };
        let (gcode_islands, _) = write_gcode(&[layer_gap_islands], &p);
        assert!(
            gcode_islands.contains("G0 Z0.800"),
            "1.8mm travel leaving island must Z-hop: {}",
            gcode_islands
        );
    }
}



