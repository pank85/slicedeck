//! Grid-based supports: find overhang cells (inside this layer, not supported by
//! the layer below within the threshold angle), grow columns down to the bed or
//! to the model, and split off dense interface layers under the contact surface.

use crate::math::Vec2;
use crate::polygon::{point_in_regions, Poly, Region};
use crate::profile::Profile;
use crate::slicer::LayerSlice;
use std::collections::{HashMap, HashSet};

type Cell = (i64, i64);

const CELL: f64 = 1.0;

fn cell_center(c: Cell, origin: Vec2) -> Vec2 {
    Vec2::new(
        origin.x + (c.0 as f64 + 0.5) * CELL,
        origin.y + (c.1 as f64 + 0.5) * CELL,
    )
}

fn cells_to_regions(cells: &HashSet<Cell>, origin: Vec2) -> Vec<Region> {
    // merge contiguous cells per row into rectangles
    let mut rows: HashMap<i64, Vec<i64>> = HashMap::new();
    for (i, j) in cells {
        rows.entry(*j).or_default().push(*i);
    }
    let mut regions = Vec::new();
    for (j, mut cols) in rows {
        cols.sort_unstable();
        cols.dedup();
        let mut start: Option<i64> = None;
        let mut prev = 0i64;
        let mut runs: Vec<(i64, i64)> = Vec::new();
        for c in cols {
            match start {
                None => {
                    start = Some(c);
                    prev = c;
                }
                Some(_) if c == prev + 1 => prev = c,
                Some(s) => {
                    runs.push((s, prev));
                    start = Some(c);
                    prev = c;
                }
            }
        }
        if let Some(s) = start {
            runs.push((s, prev));
        }
        for (a, b) in runs {
            let x0 = origin.x + a as f64 * CELL;
            let x1 = origin.x + (b + 1) as f64 * CELL;
            let y0 = origin.y + j as f64 * CELL;
            let y1 = origin.y + (j + 1) as f64 * CELL;
            regions.push(Region {
                outer: Poly {
                    pts: vec![
                        Vec2::new(x0, y0),
                        Vec2::new(x1, y0),
                        Vec2::new(x1, y1),
                        Vec2::new(x0, y1),
                    ],
                },
                holes: Vec::new(),
            });
        }
    }
    regions
}

pub fn generate_supports(
    layers: &[LayerSlice],
    p: &Profile,
) -> (Vec<Vec<Region>>, Vec<Vec<Region>>) {
    let n = layers.len();
    let mut body: Vec<Vec<Region>> = vec![Vec::new(); n];
    let mut iface: Vec<Vec<Region>> = vec![Vec::new(); n];
    if !p.enable_support || n < 2 {
        return (body, iface);
    }
    // global grid origin
    let mut origin = Vec2::new(f64::INFINITY, f64::INFINITY);
    let mut hi = Vec2::new(f64::NEG_INFINITY, f64::NEG_INFINITY);
    for l in layers {
        for r in &l.regions {
            let (a, b) = r.outer.bbox();
            origin.x = origin.x.min(a.x);
            origin.y = origin.y.min(a.y);
            hi.x = hi.x.max(b.x);
            hi.y = hi.y.max(b.y);
        }
    }
    if !origin.x.is_finite() {
        return (body, iface);
    }
    let nx = (((hi.x - origin.x) / CELL).ceil() as i64).max(0);
    let ny = (((hi.y - origin.y) / CELL).ceil() as i64).max(0);
    let inside = |layer: usize, c: Cell| -> bool {
        point_in_regions(&layers[layer].regions, cell_center(c, origin))
    };
    let near_model = |layer: usize, c: Cell, dist: f64| -> bool {
        let ctr = cell_center(c, origin);
        for (dx, dy) in [(dist, 0.0), (-dist, 0.0), (0.0, dist), (0.0, -dist)] {
            if point_in_regions(&layers[layer].regions, Vec2::new(ctr.x + dx, ctr.y + dy)) {
                return true;
            }
        }
        false
    };
    // overhang needs per layer
    let step_allow = p.layer_height / (90.0 - p.support_threshold_angle.min(89.0)).to_radians().tan().max(1e-6);
    let mut need: Vec<HashSet<Cell>> = vec![HashSet::new(); n];
    for i in 1..n {
        for cj in 0..ny {
            for ci in 0..nx {
                let c = (ci, cj);
                if !inside(i, c) || inside(i - 1, c) {
                    continue;
                }
                // shallow overhang within the allowed step needs no support
                if step_allow > 0.0 && near_model(i - 1, c, step_allow) {
                    continue;
                }
                need[i].insert(c);
            }
        }
    }
    let gap_layers = (p.support_top_z_distance / p.layer_height).round() as usize;
    let iface_layers = p.support_interface_layers as usize;
    // grow columns downward; value = layer index of the overhang they serve
    let mut active: HashMap<Cell, usize> = HashMap::new();
    let mut body_cells: Vec<HashSet<Cell>> = vec![HashSet::new(); n];
    let mut iface_cells: Vec<HashSet<Cell>> = vec![HashSet::new(); n];
    for i in (0..n).rev() {
        for (c, src) in active.iter() {
            if inside(i, *c) {
                continue;
            }
            if near_model(i, *c, p.support_xy_distance) {
                continue;
            }
            let dist = src - i;
            if dist <= gap_layers {
                continue;
            }
            if dist <= gap_layers + iface_layers {
                iface_cells[i].insert(*c);
            } else {
                body_cells[i].insert(*c);
            }
        }
        // columns that reached the model stop below it (must run BEFORE inserting need[i],
        // because every cell in need[i] is inside layer i and would otherwise be deleted at once)
        active.retain(|c, _| !inside(i, *c));
        for c in &need[i] {
            active.insert(*c, i);
        }
    }
    for i in 0..n {
        body[i] = cells_to_regions(&body_cells[i], origin);
        iface[i] = cells_to_regions(&iface_cells[i], origin);
    }
    (body, iface)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn rect(x0: f64, y0: f64, x1: f64, y1: f64) -> Region {
        Region {
            outer: Poly {
                pts: vec![
                    Vec2::new(x0, y0),
                    Vec2::new(x1, y0),
                    Vec2::new(x1, y1),
                    Vec2::new(x0, y1),
                ],
            },
            holes: Vec::new(),
        }
    }

    #[test]
    fn detects_narrow_overhang_smaller_than_old_grid() {
        let mut p = Profile::default();
        p.enable_support = true;
        p.layer_height = 0.2;
        p.support_top_z_distance = 0.2;
        p.support_interface_layers = 2;
        p.support_xy_distance = 0.35;

        // Pillar at x=0..10, y=0..10 for 10 layers, with a 1.5mm overhanging ledge at x=10..11.5
        // (narrower than the old 2.5mm cell size) starting at layer 6.
        let mut layers = Vec::new();
        for i in 0..10 {
            let x1 = if i >= 6 { 11.5 } else { 10.0 };
            layers.push(LayerSlice {
                index: i,
                z: (i + 1) as f64 * 0.2,
                thickness: 0.2,
                regions: vec![rect(0.0, 0.0, x1, 10.0)],
            });
        }
        let (body, iface) = generate_supports(&layers, &p);
        let body_count: usize = body.iter().map(|v| v.len()).sum();
        let iface_count: usize = iface.iter().map(|v| v.len()).sum();
        assert!(body_count > 0, "expected support body under 1.5mm ledge");
        assert!(iface_count > 0, "expected support interface under 1.5mm ledge");
    }
}
