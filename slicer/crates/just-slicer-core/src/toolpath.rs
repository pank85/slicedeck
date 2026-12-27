use crate::math::Vec2;
use crate::polygon::{clip_line, distance_to_regions, offset_poly, point_in_regions, Poly, Region};
use crate::profile::{InfillPattern, Profile, SeamPosition, SupportStyle};
use crate::slicer::LayerSlice;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Role {
    Skirt,
    Brim,
    OuterWall,
    InnerWall,
    TopShell,
    BottomShell,
    Infill,
    Bridge,
    Support,
    SupportInterface,
    Ironing,
}

#[derive(Debug, Clone)]
pub struct Path {
    pub role: Role,
    pub pts: Vec<Vec2>,
    pub closed: bool,
    pub width: f64,
    pub speed: f64,
    pub flow: f64,
    pub fan: Option<f64>,
}

#[derive(Debug, Clone)]
pub struct ToolLayer {
    pub index: usize,
    pub z: f64,
    pub thickness: f64,
    pub paths: Vec<Path>,
    /// Sliced island regions for this layer (used for smart Z-hop perimeter/island checks).
    pub regions: Vec<Region>,
}

fn path(role: Role, pts: Vec<Vec2>, closed: bool, width: f64, speed: f64) -> Path {
    Path { role, pts, closed, width, speed, flow: 1.0, fan: None }
}

/// Move a closed loop's start vertex nearest to `target` (seam placement).
fn seam_start(pts: &[Vec2], target: Vec2) -> Vec<Vec2> {
    if pts.len() < 2 {
        return pts.to_vec();
    }
    let mut best = 0usize;
    let mut best_d = f64::INFINITY;
    for (i, p) in pts.iter().enumerate() {
        let d = p.dist(target);
        if d < best_d {
            best_d = d;
            best = i;
        }
    }
    let mut out: Vec<Vec2> = Vec::with_capacity(pts.len());
    for k in 0..pts.len() {
        out.push(pts[(best + k) % pts.len()]);
    }
    out
}

fn seam_target(p: &Profile, region: &Region, layer: usize, prev: Option<Vec2>) -> Vec2 {
    let (min, max) = region.outer.bbox();
    let cx = (min.x + max.x) / 2.0;
    match p.seam_position {
        SeamPosition::Back => Vec2::new(cx, max.y + 10.0),
        SeamPosition::Aligned => Vec2::new(cx, max.y + 10.0),
        SeamPosition::Nearest => prev.unwrap_or(Vec2::new(cx, max.y + 10.0)),
        SeamPosition::Random => {
            // deterministic per-layer hash
            let mut h = (layer as u64).wrapping_mul(0x9E3779B97F4A7C15);
            h ^= h >> 29;
            let a = (h % 3600) as f64 / 3600.0 * std::f64::consts::TAU;
            let c = Vec2::new(cx, (min.y + max.y) / 2.0);
            Vec2::new(c.x + a.cos() * 1000.0, c.y + a.sin() * 1000.0)
        }
    }
}

/// Is `p` covered by any region in `other` (used for top/bottom/support tests)?
fn covered(other: &[Region], p: Vec2) -> bool {
    point_in_regions(other, p)
}

/// True when `p` is a real horizontal surface point: not covered by the
/// neighbouring layer and > 0.8 mm away from it. A growing cross-section
/// (round belly) leaves points uncovered but only fractions of a millimetre
/// from the layer below — that is wall, not shell. Classifying whole regions
/// by this test solidified entire layers of organic models (the filament
/// blowup); it is now applied per infill segment instead.
fn far_uncovered(p: Vec2, other: &[Region]) -> bool {
    !other.is_empty() && !covered(other, p) && distance_to_regions(other, p) > 0.8
}

fn inner_region(region: &Region, inset: f64) -> Option<Region> {
    let outer = offset_poly(&region.outer, -inset)?;
    let mut holes = Vec::new();
    for h in &region.holes {
        if let Some(oh) = offset_poly(h, inset) {
            holes.push(oh);
        }
    }
    Some(Region { outer, holes })
}

fn scan_infill(
    regions: &[Region],
    spacing: f64,
    angle_deg: f64,
    role: Role,
    width: f64,
    speed: f64,
) -> Vec<Path> {
    if regions.is_empty() || spacing <= 0.0 {
        return Vec::new();
    }
    let ang = angle_deg.to_radians();
    let dir = Vec2::new(ang.cos(), ang.sin());
    let normal = Vec2::new(-dir.y, dir.x);
    let mut lo = f64::INFINITY;
    let mut hi = f64::NEG_INFINITY;
    for r in regions {
        let (min, max) = r.outer.bbox();
        for c in [min, max, Vec2::new(min.x, max.y), Vec2::new(max.x, min.y)] {
            let d = c.dot(normal);
            lo = lo.min(d);
            hi = hi.max(d);
        }
    }
    let mut paths = Vec::new();
    let mut d = (lo / spacing).floor() * spacing;
    let mut flip = false;
    while d <= hi {
        let origin = normal * d;
        for (a, b) in clip_line(regions, origin, dir) {
            let pts = if flip { vec![b, a] } else { vec![a, b] };
            paths.push(path(role, pts, false, width, speed));
        }
        flip = !flip;
        d += spacing;
    }
    paths
}

fn gyroid_infill(
    regions: &[Region],
    spacing: f64,
    z: f64,
    width: f64,
    speed: f64,
) -> Vec<Path> {
    // TPMS gyroid sliced at height z: sin(x)cos(y)+sin(y)cos(z)+sin(z)cos(x)=0
    // with period tied to line spacing. Marching squares on a half-spacing grid.
    if regions.is_empty() || spacing <= 0.0 {
        return Vec::new();
    }
    let period = spacing * std::f64::consts::PI;
    let k = std::f64::consts::TAU / period;
    let field = |p: Vec2| -> f64 {
        (k * p.x).sin() * (k * p.y).cos()
            + (k * p.y).sin() * (k * z).cos()
            + (k * z).sin() * (k * p.x).cos()
    };
    let mut lo = Vec2::new(f64::INFINITY, f64::INFINITY);
    let mut hi = Vec2::new(f64::NEG_INFINITY, f64::NEG_INFINITY);
    for r in regions {
        let (a, b) = r.outer.bbox();
        lo.x = lo.x.min(a.x);
        lo.y = lo.y.min(a.y);
        hi.x = hi.x.max(b.x);
        hi.y = hi.y.max(b.y);
    }
    let cell = spacing / 2.0;
    let nx = (((hi.x - lo.x) / cell).ceil() as usize).min(4000);
    let ny = (((hi.y - lo.y) / cell).ceil() as usize).min(4000);
    let mut segments: Vec<(Vec2, Vec2)> = Vec::new();
    let val = |i: usize, j: usize| -> f64 {
        field(Vec2::new(lo.x + i as f64 * cell, lo.y + j as f64 * cell))
    };
    let pt = |i: usize, j: usize| Vec2::new(lo.x + i as f64 * cell, lo.y + j as f64 * cell);
    for j in 0..ny {
        for i in 0..nx {
            let corners = [pt(i, j), pt(i + 1, j), pt(i + 1, j + 1), pt(i, j + 1)];
            let vals = [val(i, j), val(i + 1, j), val(i + 1, j + 1), val(i, j + 1)];
            // collect edge crossings (edges 0-1,1-2,2-3,3-0)
            let mut cross: Vec<Vec2> = Vec::new();
            for e in 0..4 {
                let a = corners[e];
                let b = corners[(e + 1) % 4];
                let (fa, fb) = (vals[e], vals[(e + 1) % 4]);
                if (fa < 0.0) != (fb < 0.0) {
                    let t = fa / (fa - fb);
                    cross.push(a + (b - a) * t);
                }
            }
            if cross.len() == 2 {
                segments.push((cross[0], cross[1]));
            } else if cross.len() == 4 {
                segments.push((cross[0], cross[1]));
                segments.push((cross[2], cross[3]));
            }
        }
    }
    // keep only segments whose midpoint is inside, then stitch into polylines
    let segments: Vec<(Vec2, Vec2)> = segments
        .into_iter()
        .filter(|(a, b)| point_in_regions(regions, (*a + *b) * 0.5))
        .collect();
    stitch_segments(segments)
        .into_iter()
        .map(|pts| path(Role::Infill, pts, false, width, speed))
        .collect()
}

fn stitch_segments(segments: Vec<(Vec2, Vec2)>) -> Vec<Vec<Vec2>> {
    fn key(p: Vec2) -> (i64, i64) {
        ((p.x * 1000.0).round() as i64, (p.y * 1000.0).round() as i64)
    }
    let mut adj: std::collections::HashMap<(i64, i64), Vec<usize>> = std::collections::HashMap::new();
    for (i, (a, b)) in segments.iter().enumerate() {
        adj.entry(key(*a)).or_default().push(i);
        adj.entry(key(*b)).or_default().push(i);
    }
    let mut used = vec![false; segments.len()];
    let mut out: Vec<Vec<Vec2>> = Vec::new();
    for start in 0..segments.len() {
        if used[start] {
            continue;
        }
        used[start] = true;
        let (a, b) = segments[start];
        let mut chain = vec![a, b];
        loop {
            let tail = *chain.last().unwrap();
            let mut nxt = None;
            if let Some(cands) = adj.get(&key(tail)) {
                for &ci in cands {
                    if !used[ci] {
                        nxt = Some(ci);
                        break;
                    }
                }
            }
            match nxt {
                Some(ci) => {
                    used[ci] = true;
                    let (p, q) = segments[ci];
                    chain.push(if key(p) == key(tail) { q } else { p });
                }
                None => break,
            }
            if chain.len() > segments.len() + 2 {
                break;
            }
        }
        out.push(chain);
    }
    out
}

fn concentric_infill(regions: &[Region], spacing: f64, width: f64, speed: f64) -> Vec<Path> {
    let mut paths = Vec::new();
    for r in regions {
        let mut cur = Some(r.outer.clone());
        let mut holes: Vec<Poly> = r.holes.clone();
        let mut step = spacing;
        while let Some(p) = cur {
            paths.push(path(Role::Infill, p.pts.clone(), true, width, speed));
            cur = offset_poly(&p, -spacing);
            step += spacing;
            let _ = step;
            let _ = &mut holes;
            if paths.len() > 10000 {
                break;
            }
        }
    }
    paths
}

fn perforate_paths(src: &[Path], dash_mm: f64, gap_mm: f64) -> Vec<Path> {
    let mut out = Vec::new();
    let step = (dash_mm + gap_mm).max(0.5);
    for p in src {
        if p.pts.len() < 2 {
            continue;
        }
        let a = p.pts[0];
        let b = p.pts[p.pts.len() - 1];
        let dx = b.x - a.x;
        let dy = b.y - a.y;
        let len = (dx * dx + dy * dy).sqrt();
        if len < 0.2 {
            continue;
        }
        let ux = dx / len;
        let uy = dy / len;
        let mut t = 0.0;
        while t < len {
            let t_end = (t + dash_mm).min(len);
            if t_end - t >= 0.2 {
                out.push(path(
                    p.role.clone(),
                    vec![
                        Vec2::new(a.x + ux * t, a.y + uy * t),
                        Vec2::new(a.x + ux * t_end, a.y + uy * t_end),
                    ],
                    false,
                    p.width,
                    p.speed,
                ));
            }
            t += step;
        }
    }
    out
}

pub fn build_toolpaths(
    layers: &[LayerSlice],
    p: &Profile,
    support_body: &[Vec<Region>],
    support_interface: &[Vec<Region>],
) -> Vec<ToolLayer> {
    let bottom_n = p
        .bottom_shell_layers
        .max((p.bottom_shell_thickness / p.layer_height).ceil() as u32) as usize;
    let top_n = p
        .top_shell_layers
        .max((p.top_shell_thickness / p.layer_height).ceil() as u32) as usize;
    let loops = if p.spiral_vase { 1 } else { p.wall_loops.max(1) } as usize;
    let mut out: Vec<ToolLayer> = Vec::new();
    let mut prev_seam: Option<Vec2> = None;

    for (idx, layer) in layers.iter().enumerate() {
        let mut paths: Vec<Path> = Vec::new();
        let first = idx == 0;
        let wall_speed = if first { p.speed_first_layer } else { p.speed_inner_wall };
        let outer_speed = if first { p.speed_first_layer } else { p.speed_outer_wall };
        let below: &[Region] = if idx > 0 { &layers[idx - 1].regions } else { &[] };
        let above: &[Region] = layers.get(idx + 1).map(|l| l.regions.as_slice()).unwrap_or(&[]);

        // skirt + brim (first layer / skirt height)
        if first && p.brim_width > 0.0 && !p.spiral_vase {
            let n = if p.brim_loops > 0 {
                p.brim_loops as usize
            } else {
                (p.brim_width / p.line_width).ceil().max(1.0) as usize
            };
            for region in &layer.regions {
                for k in (0..n).rev() {
                    let dist = p.line_width / 2.0 + k as f64 * p.line_width;
                    if let Some(off) = offset_poly(&region.outer, dist) {
                        paths.push(path(Role::Brim, off.pts, true, p.line_width, p.speed_first_layer));
                    }
                }
            }
        }
        if idx < p.skirt_height_layers as usize && p.skirt_loops > 0 && !p.spiral_vase {
            for region in &layer.regions {
                for k in 0..p.skirt_loops as usize {
                    let dist = p.skirt_distance + p.line_width / 2.0 + k as f64 * p.line_width;
                    if let Some(off) = offset_poly(&region.outer, dist) {
                        paths.push(path(Role::Skirt, off.pts, true, p.line_width, p.speed_first_layer));
                    }
                }
            }
        }

        // supports
        let support_speed = if first { p.speed_first_layer } else { p.speed_support };
        if p.support_style == SupportStyle::Fins {
            let spacing = p.fin_spacing.max(p.support_line_width * 2.0);
            if let Some(regs) = support_body.get(idx) {
                for r in regs {
                    // Thin vertical fin blades aligned across every layer (no blocky box).
                    paths.extend(scan_infill(
                        std::slice::from_ref(r),
                        spacing,
                        0.0,
                        Role::Support,
                        p.support_line_width,
                        support_speed,
                    ));
                }
            }
            if let Some(regs) = support_interface.get(idx) {
                for r in regs {
                    // Perforated snap-off contact dashes along each fin top edge.
                    let raw = scan_infill(
                        std::slice::from_ref(r),
                        spacing,
                        0.0,
                        Role::SupportInterface,
                        p.support_line_width,
                        support_speed,
                    );
                    paths.extend(perforate_paths(&raw, 1.6, 1.2));
                }
            }
        } else {
            if let Some(regs) = support_body.get(idx) {
                for r in regs {
                    if let Some(off) = offset_poly(&r.outer, -p.support_line_width / 2.0) {
                        paths.push(path(Role::Support, off.pts, true, p.support_line_width, support_speed));
                    }
                    let (lo, hi) = r.outer.bbox();
                    let min_dim = (hi.x - lo.x).min(hi.y - lo.y);
                    // Skip infill inside narrow support strips where a wall-to-wall infill line
                    // would heavily overlap the perimeter and pile up vertically into the nozzle.
                    if p.support_density > 0.0 && min_dim >= 3.0 * p.support_line_width {
                        let spacing = p.support_line_width / p.support_density;
                        let ang = if idx % 2 == 0 { 0.0 } else { 90.0 };
                        let inner: Vec<Region> = inner_region(r, p.support_line_width / 2.0)
                            .into_iter()
                            .collect();
                        paths.extend(scan_infill(&inner, spacing, ang, Role::Support, p.support_line_width, support_speed));
                    }
                }
            }
            if let Some(regs) = support_interface.get(idx) {
                for r in regs {
                    let spacing = (p.support_line_width / p.support_interface_density.max(0.05)).max(p.support_line_width);
                    let ang = if idx % 2 == 0 { 90.0 } else { 0.0 };
                    paths.extend(scan_infill(
                        std::slice::from_ref(r),
                        spacing,
                        ang,
                        Role::SupportInterface,
                        p.support_line_width,
                        support_speed,
                    ));
                }
            }
        }

        // walls + infill per region
        let mut infill_regions: Vec<Region> = Vec::new();
        let mut solid_regions: Vec<(Region, Role)> = Vec::new();
        for region in &layer.regions {
            // walls: inner first, outer last
            let mut walls: Vec<Path> = Vec::new();
            for k in (0..loops).rev() {
                let width = if k == 0 { p.outer_wall_line_width } else { p.line_width };
                let speed = if k == 0 { outer_speed } else { wall_speed };
                let mut d = -(p.outer_wall_line_width / 2.0) - k as f64 * p.line_width;
                if first {
                    d -= p.elephant_foot_compensation;
                }
                if let Some(off) = offset_poly(&region.outer, d) {
                    let role = if k == 0 { Role::OuterWall } else { Role::InnerWall };
                    let mut pts = off.pts;
                    if k == 0 {
                        let target = seam_target(p, region, idx, prev_seam);
                        pts = seam_start(&pts, target);
                        if let Some(s) = pts.first() {
                            prev_seam = Some(*s);
                        }
                    }
                    walls.push(path(role, pts, true, width, speed));
                }
                for hole in &region.holes {
                    let hd = p.outer_wall_line_width / 2.0 + k as f64 * p.line_width;
                    if let Some(off) = offset_poly(hole, hd) {
                        let role = if k == 0 { Role::OuterWall } else { Role::InnerWall };
                        walls.push(path(role, off.pts, true, width, speed));
                    }
                }
            }
            // overhang slowdown on the outer wall when mostly unsupported below
            if idx > 0 && !below.is_empty() {
                for w in walls.iter_mut().filter(|w| w.role == Role::OuterWall) {
                    let outside = w
                        .pts
                        .iter()
                        .filter(|pt| !covered(below, **pt))
                        .count();
                    if !w.pts.is_empty() && outside * 2 > w.pts.len() {
                        w.speed *= p.overhang_speed_factor;
                    }
                }
            }
            paths.extend(walls);

            let inset = p.outer_wall_line_width / 2.0
                + (loops - 1) as f64 * p.line_width
                + p.line_width / 2.0
                - p.infill_wall_overlap;
            if let Some(inner) = inner_region(region, inset.max(0.0)) {
                if p.spiral_vase {
                    // no infill in vase mode
                } else if idx < bottom_n {
                    solid_regions.push((inner, Role::BottomShell));
                } else if idx + top_n >= layers.len() {
                    solid_regions.push((inner, Role::TopShell));
                } else {
                    // Mid layers: sparse everywhere, plus solid lines only on
                    // the exposed sub-area (per-segment far-uncovered test).
                    let ang = 45.0 + (idx % 2) as f64 * 90.0;
                    for (other, role) in [(below, Role::BottomShell), (above, Role::TopShell)] {
                        if other.is_empty() {
                            continue;
                        }
                        let speed = if first { p.speed_first_layer } else { p.speed_top };
                        for seg in scan_infill(
                            std::slice::from_ref(&inner),
                            p.line_width,
                            ang,
                            role,
                            p.line_width,
                            speed,
                        ) {
                            if seg.pts.len() == 2
                                && far_uncovered((seg.pts[0] + seg.pts[1]) * 0.5, other)
                            {
                                paths.push(seg);
                            }
                        }
                    }
                    infill_regions.push(inner);
                }
            }
        }

        for (reg, role) in &solid_regions {
            let speed = if first { p.speed_first_layer } else { p.speed_top };
            let ang = 45.0 + (idx % 2) as f64 * 90.0;
            paths.extend(scan_infill(
                std::slice::from_ref(reg),
                p.line_width,
                ang,
                *role,
                p.line_width,
                speed,
            ));
        }

        if !infill_regions.is_empty() && p.infill_density > 0.0 && !p.spiral_vase {
            let spacing = p.line_width / p.infill_density;
            // Generate infill per island region so each island's infill is printed
            // contiguously without ping-ponging across gaps between islands.
            let mut fills: Vec<Path> = Vec::new();
            for reg in &infill_regions {
                let reg_slice = std::slice::from_ref(reg);
                let mut reg_fills: Vec<Path> = match p.infill_pattern {
                    InfillPattern::Lines => scan_infill(
                        reg_slice,
                        spacing,
                        p.infill_angle + (idx % 2) as f64 * 90.0,
                        Role::Infill,
                        p.line_width,
                        p.speed_infill,
                    ),
                    InfillPattern::Grid => {
                        let mut v = scan_infill(reg_slice, spacing, p.infill_angle, Role::Infill, p.line_width, p.speed_infill);
                        v.extend(scan_infill(reg_slice, spacing, p.infill_angle + 90.0, Role::Infill, p.line_width, p.speed_infill));
                        v
                    }
                    InfillPattern::Triangles => scan_infill(
                        reg_slice,
                        spacing,
                        p.infill_angle + (idx % 3) as f64 * 60.0,
                        Role::Infill,
                        p.line_width,
                        p.speed_infill,
                    ),
                    InfillPattern::Gyroid => gyroid_infill(reg_slice, spacing, layer.z, p.line_width, p.speed_infill),
                    InfillPattern::Concentric => concentric_infill(reg_slice, spacing, p.line_width, p.speed_infill),
                };
                fills.append(&mut reg_fills);
            }
            // exposed patches already got solid lines above; drop sparse
            // segments landing on them so the area is not extruded twice
            fills.retain(|f| {
                if f.pts.is_empty() {
                    return false;
                }
                let probe = if f.pts.len() == 2 {
                    (f.pts[0] + f.pts[1]) * 0.5
                } else {
                    f.pts[0]
                };
                !far_uncovered(probe, below) && !far_uncovered(probe, above)
            });
            // bridging: unsupported sparse segments become bridge moves
            if idx > 0 && !below.is_empty() {
                for f in fills.iter_mut() {
                    if f.pts.len() == 2 {
                        let mid = (f.pts[0] + f.pts[1]) * 0.5;
                        if !covered(below, mid) {
                            f.role = Role::Bridge;
                            f.speed = p.speed_bridge;
                            f.flow = p.bridge_flow;
                            f.fan = Some(p.bridge_fan);
                        }
                    }
                }
            }
            paths.extend(fills);
        }

        // ironing on the very top
        if p.ironing && idx + 1 == layers.len() {
            for region in &layer.regions {
                if let Some(inner) = inner_region(region, p.outer_wall_line_width) {
                    let mut iron = scan_infill(
                        std::slice::from_ref(&inner),
                        p.ironing_spacing,
                        45.0,
                        Role::Ironing,
                        p.line_width,
                        p.speed_ironing,
                    );
                    for f in iron.iter_mut() {
                        f.flow = p.ironing_flow;
                    }
                    paths.extend(iron);
                }
            }
        }

        out.push(ToolLayer {
            index: idx,
            z: layer.z,
            thickness: layer.thickness,
            paths,
            regions: layer.regions.clone(),
        });
    }
    out
}

