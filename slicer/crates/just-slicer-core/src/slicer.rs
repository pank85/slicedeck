//! Mesh -> layers: intersect every triangle with each layer plane, stitch the
//! segments into closed polygons, classify outers/holes.

use crate::math::Vec2;
use crate::mesh::Mesh;
use crate::polygon::{classify, simplify, Poly, Region};
use crate::profile::Profile;
use std::collections::HashMap;

#[derive(Debug, Clone)]
pub struct LayerSlice {
    pub index: usize,
    pub z: f64,
    pub thickness: f64,
    pub regions: Vec<Region>,
}

fn key(p: Vec2) -> (i64, i64) {
    ((p.x * 10000.0).round() as i64, (p.y * 10000.0).round() as i64)
}

fn slice_at(mesh: &Mesh, z: f64) -> Vec<Poly> {
    let mut segments: Vec<(Vec2, Vec2)> = Vec::new();
    for t in &mesh.triangles {
        let mut pts: Vec<Vec2> = Vec::new();
        for i in 0..3 {
            let a = t[i];
            let b = t[(i + 1) % 3];
            let da = a.z - z;
            let db = b.z - z;
            if (da < 0.0 && db >= 0.0) || (db < 0.0 && da >= 0.0) {
                let s = da / (da - db);
                pts.push(Vec2::new(a.x + (b.x - a.x) * s, a.y + (b.y - a.y) * s));
            }
        }
        if pts.len() == 2 && pts[0].dist(pts[1]) > 1e-9 {
            segments.push((pts[0], pts[1]));
        }
    }
    stitch(segments)
        .into_iter()
        .map(|p| simplify(&p, 0.01))
        .filter(|p| p.pts.len() >= 3)
        .collect()
}

fn stitch(segments: Vec<(Vec2, Vec2)>) -> Vec<Poly> {
    // adjacency: endpoint key -> segment indices touching it
    let mut adj: HashMap<(i64, i64), Vec<usize>> = HashMap::new();
    for (i, (a, b)) in segments.iter().enumerate() {
        adj.entry(key(*a)).or_default().push(i);
        adj.entry(key(*b)).or_default().push(i);
    }
    let mut used = vec![false; segments.len()];
    let mut polys: Vec<Poly> = Vec::new();
    for start in 0..segments.len() {
        if used[start] {
            continue;
        }
        used[start] = true;
        let (a, b) = segments[start];
        let mut chain: Vec<Vec2> = vec![a, b];
        // extend at the tail until we return to the head
        loop {
            let tail = *chain.last().unwrap();
            if chain.len() > 2 && key(tail) == key(chain[0]) {
                chain.pop();
                break;
            }
            let mut next: Option<usize> = None;
            if let Some(cands) = adj.get(&key(tail)) {
                for &ci in cands {
                    if !used[ci] {
                        next = Some(ci);
                        break;
                    }
                }
            }
            let ci = match next {
                Some(v) => v,
                None => break,
            };
            used[ci] = true;
            let (p, q) = segments[ci];
            let other = if key(p) == key(tail) { q } else { p };
            chain.push(other);
            if chain.len() > segments.len() + 2 {
                break;
            }
        }
        if chain.len() >= 3 && key(chain[0]) == key(*chain.last().unwrap()) {
            chain.pop();
        }
        if chain.len() >= 3 {
            // remove collinear-ish duplicate keys
            chain.dedup_by(|a, b| key(*a) == key(*b));
            if chain.len() >= 3 {
                polys.push(Poly { pts: chain });
            }
        }
    }
    polys
}

pub fn slice_mesh(mesh: &Mesh, profile: &Profile) -> Vec<LayerSlice> {
    let bb = mesh.bbox();
    let mut layers = Vec::new();
    let mut index = 0usize;
    loop {
        let top = profile.layer_z(index);
        if top - profile.layer_thickness(index) >= bb.max.z - 1e-9 && index > 0 {
            break;
        }
        if top > bb.max.z + profile.layer_height {
            break;
        }
        let thickness = profile.layer_thickness(index);
        let plane = (top - thickness / 2.0).max(bb.min.z + 1e-6);
        let polys = slice_at(mesh, plane);
        let regions = classify(polys);
        layers.push(LayerSlice { index, z: top, thickness, regions });
        index += 1;
        if index > 100_000 {
            break;
        }
    }
    layers
}
