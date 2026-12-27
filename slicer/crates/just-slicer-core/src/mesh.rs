use crate::error::{Result, SlicerError};
use crate::math::{BBox, Vec3};
use std::path::Path;

#[derive(Debug, Clone)]
pub struct Mesh {
    pub triangles: Vec<[Vec3; 3]>,
    pub name: String,
}

impl Mesh {
    pub fn new(name: String) -> Self {
        Self { triangles: Vec::new(), name }
    }
    pub fn bbox(&self) -> BBox {
        let mut b = BBox::empty();
        for t in &self.triangles {
            for v in t {
                b.expand(*v);
            }
        }
        b
    }
    pub fn is_empty(&self) -> bool {
        self.triangles.is_empty()
    }
    pub fn translate(&mut self, d: Vec3) {
        for t in &mut self.triangles {
            for v in t.iter_mut() {
                v.x += d.x;
                v.y += d.y;
                v.z += d.z;
            }
        }
    }
    pub fn scale_uniform(&mut self, k: f64) {
        for t in &mut self.triangles {
            for v in t.iter_mut() {
                v.x *= k;
                v.y *= k;
                v.z *= k;
            }
        }
    }
    /// Centre on the bed and sit on Z=0.
    pub fn place_on_bed(&mut self, bed_x: f64, bed_y: f64) {
        let b = self.bbox();
        let c = b.center_xy();
        self.translate(Vec3::new(bed_x / 2.0 - c.x, bed_y / 2.0 - c.y, -b.min.z));
    }
    /// Rotate so a different axis points up. `axis`: 0=X, 1=Y, 2=Z (current up is Z).
    fn rotate_axis_up(&mut self, axis: u8) {
        for t in &mut self.triangles {
            for v in t.iter_mut() {
                *v = match axis {
                    0 => Vec3::new(v.z, v.y, v.x),
                    1 => Vec3::new(v.x, v.z, v.y),
                    _ => *v,
                };
            }
        }
    }
    /// Simple auto-orient: try X/Y/Z up, keep the one with most downward-facing
    /// contact area, breaking ties toward the lower height. Not a stability solver.
    pub fn auto_orient(&mut self) {
        let mut best: Option<(f64, u8, Vec<[Vec3; 3]>)> = None;
        for axis in [2u8, 0, 1] {
            let mut cand = self.clone();
            cand.rotate_axis_up(axis);
            let b = cand.bbox();
            cand.translate(Vec3::new(0.0, 0.0, -b.min.z));
            let mut contact = 0.0;
            for t in &cand.triangles {
                let n = tri_normal(*t);
                if n.z < -0.9 {
                    let near_bed = t.iter().all(|v| v.z < 0.6);
                    if near_bed {
                        contact += tri_area_xy(*t);
                    }
                }
            }
            let score = contact - b.size().z * 0.01;
            if best.as_ref().map(|(s, _, _)| score > *s).unwrap_or(true) {
                best = Some((score, axis, cand.triangles));
            }
        }
        if let Some((_, _, tris)) = best {
            self.triangles = tris;
        }
        let b = self.bbox();
        self.translate(Vec3::new(0.0, 0.0, -b.min.z));
    }
}

pub fn tri_normal(t: [Vec3; 3]) -> Vec3 {
    let a = Vec3::new(t[1].x - t[0].x, t[1].y - t[0].y, t[1].z - t[0].z);
    let b = Vec3::new(t[2].x - t[0].x, t[2].y - t[0].y, t[2].z - t[0].z);
    let n = Vec3::new(
        a.y * b.z - a.z * b.y,
        a.z * b.x - a.x * b.z,
        a.x * b.y - a.y * b.x,
    );
    let l = (n.x * n.x + n.y * n.y + n.z * n.z).sqrt();
    if l < 1e-18 {
        Vec3::new(0.0, 0.0, 0.0)
    } else {
        Vec3::new(n.x / l, n.y / l, n.z / l)
    }
}

fn tri_area_xy(t: [Vec3; 3]) -> f64 {
    ((t[1].x - t[0].x) * (t[2].y - t[0].y) - (t[2].x - t[0].x) * (t[1].y - t[0].y)).abs() / 2.0
}

pub fn load_file(path: &Path) -> Result<Mesh> {
    let data = std::fs::read(path)?;
    let ext = path
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    let name = path
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("model")
        .to_string();
    match ext.as_str() {
        "stl" => load_stl(&data, name),
        "obj" => load_obj(&data, name),
        "3mf" => crate::threemf::load_3mf(&data, name),
        _ => Err(SlicerError::Unsupported(format!(
            "extension '.{ext}' (want .stl, .obj or .3mf)"
        ))),
    }
}

pub fn load_stl(data: &[u8], name: String) -> Result<Mesh> {
    // Binary STL: 84-byte header, then 50 bytes per triangle.
    if data.len() >= 84 {
        let n = u32::from_le_bytes([data[80], data[81], data[82], data[83]]) as usize;
        if data.len() == 84 + n * 50 {
            let mut mesh = Mesh::new(name);
            for i in 0..n {
                let off = 84 + i * 50 + 12;
                let mut tri = [Vec3::new(0.0, 0.0, 0.0); 3];
                for (j, v) in tri.iter_mut().enumerate() {
                    let o = off + j * 12;
                    *v = Vec3::new(
                        f32::from_le_bytes([data[o], data[o + 1], data[o + 2], data[o + 3]]) as f64,
                        f32::from_le_bytes([data[o + 4], data[o + 5], data[o + 6], data[o + 7]]) as f64,
                        f32::from_le_bytes([data[o + 8], data[o + 9], data[o + 10], data[o + 11]]) as f64,
                    );
                }
                mesh.triangles.push(tri);
            }
            return Ok(mesh);
        }
    }
    let text = String::from_utf8_lossy(data);
    if !text.contains("facet") {
        return Err(SlicerError::Parse("not an STL file".into()));
    }
    let mut mesh = Mesh::new(name);
    let mut verts: Vec<Vec3> = Vec::new();
    for line in text.lines() {
        let line = line.trim();
        if let Some(rest) = line.strip_prefix("vertex ") {
            let p: Vec<f64> = rest
                .split_whitespace()
                .filter_map(|s| s.parse::<f64>().ok())
                .collect();
            if p.len() == 3 {
                verts.push(Vec3::new(p[0], p[1], p[2]));
            }
        }
    }
    if verts.len() % 3 != 0 || verts.is_empty() {
        return Err(SlicerError::Parse("STL has no complete facets".into()));
    }
    for c in verts.chunks_exact(3) {
        mesh.triangles.push([c[0], c[1], c[2]]);
    }
    Ok(mesh)
}

pub fn load_obj(data: &[u8], name: String) -> Result<Mesh> {
    let text = String::from_utf8_lossy(data);
    let mut verts: Vec<Vec3> = Vec::new();
    let mut mesh = Mesh::new(name);
    for line in text.lines() {
        let line = line.trim();
        if let Some(rest) = line.strip_prefix("v ") {
            let p: Vec<f64> = rest
                .split_whitespace()
                .filter_map(|s| s.parse::<f64>().ok())
                .collect();
            if p.len() >= 3 {
                verts.push(Vec3::new(p[0], p[1], p[2]));
            }
        } else if let Some(rest) = line.strip_prefix("f ") {
            let idx: Vec<usize> = rest
                .split_whitespace()
                .filter_map(|tok| {
                    let first = tok.split('/').next()?;
                    let n: i64 = first.parse().ok()?;
                    if n < 0 {
                        Some((verts.len() as i64 + n) as usize)
                    } else {
                        Some((n - 1) as usize)
                    }
                })
                .collect();
            if idx.len() >= 3 && idx.iter().all(|&i| i < verts.len()) {
                for k in 1..idx.len() - 1 {
                    mesh.triangles
                        .push([verts[idx[0]], verts[idx[k]], verts[idx[k + 1]]]);
                }
            }
        }
    }
    if mesh.is_empty() {
        return Err(SlicerError::Parse("OBJ has no faces".into()));
    }
    Ok(mesh)
}
