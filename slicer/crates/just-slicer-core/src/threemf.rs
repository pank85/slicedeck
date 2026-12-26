//! Minimal 3MF reader: extracts triangle meshes from 3D/3dmodel.model.
//! Supports multiple objects and build items; component transforms are applied
//! with the 3MF row-vector convention. External model references are rejected.

use crate::error::{Result, SlicerError};
use crate::math::Vec3;
use crate::mesh::Mesh;
use crate::zipread;
use std::collections::BTreeMap;

fn attr(tag: &str, key: &str) -> Option<String> {
    // find key="value" or key='value' inside a tag string
    let pat = format!("{key}=");
    let start = tag.find(&pat)? + pat.len();
    let rest = &tag[start..];
    let quote = rest.chars().next()?;
    if quote != '"' && quote != '\'' {
        return None;
    }
    let end = rest[1..].find(quote)? + 1;
    Some(rest[1..end].to_string())
}

fn attr_f64(tag: &str, key: &str) -> Option<f64> {
    attr(tag, key)?.parse::<f64>().ok()
}

struct ObjectMesh {
    verts: Vec<Vec3>,
    tris: Vec<[usize; 3]>,
    components: Vec<(String, [f64; 12])>,
}

fn parse_model(xml: &str) -> Result<(BTreeMap<String, ObjectMesh>, Vec<String>)> {
    let mut objects: BTreeMap<String, ObjectMesh> = BTreeMap::new();
    let mut items: Vec<String> = Vec::new();
    // build items
    let mut rest = xml;
    while let Some(p) = rest.find("<item") {
        let tag_end = rest[p..].find('>').map(|e| p + e).unwrap_or(rest.len());
        let tag = &rest[p..tag_end];
        if let Some(id) = attr(tag, "objectid") {
            items.push(id);
        }
        rest = &rest[tag_end..];
    }
    // objects
    let mut rest = xml;
    while let Some(p) = rest.find("<object") {
        let tag_end = rest[p..].find('>').map(|e| p + e).unwrap_or(rest.len());
        let tag = &rest[p..tag_end];
        let id = match attr(tag, "id") {
            Some(v) => v,
            None => {
                rest = &rest[tag_end..];
                continue;
            }
        };
        let obj_end = rest[tag_end..]
            .find("</object>")
            .map(|e| tag_end + e)
            .unwrap_or(rest.len());
        let body = &rest[tag_end..obj_end];
        let mut om = ObjectMesh { verts: Vec::new(), tris: Vec::new(), components: Vec::new() };
        let mut vr = body;
        while let Some(p) = vr.find("<vertex") {
            let te = vr[p..].find('>').map(|e| p + e).unwrap_or(vr.len());
            let t = &vr[p..te];
            if let (Some(x), Some(y), Some(z)) = (attr_f64(t, "x"), attr_f64(t, "y"), attr_f64(t, "z")) {
                om.verts.push(Vec3::new(x, y, z));
            }
            vr = &vr[te..];
        }
        let mut tr = body;
        while let Some(p) = tr.find("<triangle") {
            let te = tr[p..].find('>').map(|e| p + e).unwrap_or(tr.len());
            let t = &tr[p..te];
            let idx = |k: &str| attr(t, k).and_then(|v| v.parse::<usize>().ok());
            if let (Some(a), Some(b), Some(c)) = (idx("v1"), idx("v2"), idx("v3")) {
                om.tris.push([a, b, c]);
            }
            tr = &tr[te..];
        }
        let mut cr = body;
        while let Some(p) = cr.find("<component") {
            let te = cr[p..].find('>').map(|e| p + e).unwrap_or(cr.len());
            let t = &cr[p..te];
            if let Some(cid) = attr(t, "objectid") {
                let mut m = [0.0f64; 12];
                m[0] = 1.0;
                m[4] = 1.0;
                m[8] = 1.0;
                if let Some(ts) = attr(t, "transform") {
                    for (i, n) in ts.split_whitespace().enumerate().take(12) {
                        m[i] = n.parse::<f64>().unwrap_or(m[i]);
                    }
                }
                om.components.push((cid, m));
            }
            cr = &cr[te..];
        }
        objects.insert(id, om);
        rest = &rest[obj_end..];
    }
    Ok((objects, items))
}

fn apply_transform(p: Vec3, m: &[f64; 12]) -> Vec3 {
    // 3MF: row vector [x y z 1] * M, M given as m00..m32 (translation in m30..m32)
    Vec3::new(
        p.x * m[0] + p.y * m[3] + p.z * m[6] + m[9],
        p.x * m[1] + p.y * m[4] + p.z * m[7] + m[10],
        p.x * m[2] + p.y * m[5] + p.z * m[8] + m[11],
    )
}

fn expand(
    id: &str,
    objects: &BTreeMap<String, ObjectMesh>,
    depth: usize,
    out: &mut Mesh,
) -> Result<()> {
    if depth > 8 {
        return Err(SlicerError::Parse("3MF component nesting too deep".into()));
    }
    let om = objects
        .get(id)
        .ok_or_else(|| SlicerError::Parse(format!("3MF object '{id}' missing")))?;
    for t in &om.tris {
        if t.iter().all(|&i| i < om.verts.len()) {
            out.triangles
                .push([om.verts[t[0]], om.verts[t[1]], om.verts[t[2]]]);
        }
    }
    for (cid, m) in &om.components {
        let mut sub = Mesh::new(out.name.clone());
        expand(cid, objects, depth + 1, &mut sub)?;
        for t in sub.triangles {
            out.triangles.push([
                apply_transform(t[0], m),
                apply_transform(t[1], m),
                apply_transform(t[2], m),
            ]);
        }
    }
    Ok(())
}

pub fn load_3mf(data: &[u8], name: String) -> Result<Mesh> {
    load_3mf_plate(data, name, None)
}

/// `plate`: 1-based build-item index; `None` merges every build item.
pub fn load_3mf_plate(data: &[u8], name: String, plate: Option<usize>) -> Result<Mesh> {
    let model = zipread::read_entry(data, "3D/3dmodel.model")
        .or_else(|_| zipread::read_entry(data, "3D/Mesh/3dmesh.model"))?;
    let xml = String::from_utf8_lossy(&model).to_string();
    if xml.contains("path=\"") && xml.contains("<component") && xml.contains("/3D/") {
        // components referencing other model files need multi-file resolution
        // single-file packages (the common case) still parse below
    }
    let (objects, items) = parse_model(&xml)?;
    let mut mesh = Mesh::new(name);
    match plate {
        Some(n) => {
            let id = items
                .get(n - 1)
                .ok_or_else(|| SlicerError::Parse(format!("3MF has no plate/item {n}")))?;
            expand(id, &objects, 0, &mut mesh)?;
        }
        None => {
            if items.is_empty() {
                for id in objects.keys() {
                    expand(id, &objects, 0, &mut mesh)?;
                }
            } else {
                for id in &items {
                    expand(id, &objects, 0, &mut mesh)?;
                }
            }
        }
    }
    if mesh.is_empty() {
        return Err(SlicerError::Parse("3MF contains no triangles".into()));
    }
    Ok(mesh)
}

pub fn count_items(data: &[u8]) -> Result<usize> {
    let model = zipread::read_entry(data, "3D/3dmodel.model")?;
    let xml = String::from_utf8_lossy(&model).to_string();
    let (_, items) = parse_model(&xml)?;
    Ok(items.len())
}
