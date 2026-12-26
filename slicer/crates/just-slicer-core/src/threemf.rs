//! 3MF reader: extracts triangle meshes from 3D/3dmodel.model and referenced
//! sub-model files (`p:path="..."` on `<component>` elements, used by Bambu /
//! Orca / MakerWorld 3MFs). Supports multiple objects, build items, and
//! row-vector affine transforms on both `<component>` and `<item>`.

use crate::error::{Result, SlicerError};
use crate::math::Vec3;
use crate::mesh::Mesh;
use crate::zipread;
use std::collections::BTreeMap;

const IDENTITY: [f64; 12] = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0];

fn attr(tag: &str, key: &str) -> Option<String> {
    // find key="value" or key='value' inside a tag string (handles optional prefix like p:path=)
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

fn parse_transform(tag: &str) -> [f64; 12] {
    let mut m = IDENTITY;
    if let Some(ts) = attr(tag, "transform") {
        for (i, n) in ts.split_whitespace().enumerate().take(12) {
            m[i] = n.parse::<f64>().unwrap_or(m[i]);
        }
    }
    m
}

fn normalize_zip_path(raw: &str) -> String {
    raw.trim().replace('\\', "/").trim_start_matches('/').to_string()
}

struct ComponentRef {
    path: Option<String>,
    object_id: String,
    transform: [f64; 12],
}

struct ObjectMesh {
    verts: Vec<Vec3>,
    tris: Vec<[usize; 3]>,
    components: Vec<ComponentRef>,
}

struct BuildItem {
    object_id: String,
    transform: [f64; 12],
}

fn parse_model(xml: &str) -> (BTreeMap<String, ObjectMesh>, Vec<BuildItem>) {
    let mut objects: BTreeMap<String, ObjectMesh> = BTreeMap::new();
    let mut items: Vec<BuildItem> = Vec::new();
    // build items
    let mut rest = xml;
    while let Some(p) = rest.find("<item") {
        let tag_end = rest[p..].find('>').map(|e| p + e).unwrap_or(rest.len());
        let tag = &rest[p..tag_end];
        if let Some(id) = attr(tag, "objectid") {
            items.push(BuildItem {
                object_id: id,
                transform: parse_transform(tag),
            });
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
        let mut om = ObjectMesh {
            verts: Vec::new(),
            tris: Vec::new(),
            components: Vec::new(),
        };
        let mut vr = body;
        while let Some(p) = vr.find("<vertex") {
            let te = vr[p..].find('>').map(|e| p + e).unwrap_or(vr.len());
            let t = &vr[p..te];
            if let (Some(x), Some(y), Some(z)) =
                (attr_f64(t, "x"), attr_f64(t, "y"), attr_f64(t, "z"))
            {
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
                let path = attr(t, "path")
                    .map(|s| normalize_zip_path(&s))
                    .filter(|s| !s.is_empty());
                om.components.push(ComponentRef {
                    path,
                    object_id: cid,
                    transform: parse_transform(t),
                });
            }
            cr = &cr[te..];
        }
        objects.insert(id, om);
        rest = &rest[obj_end..];
    }
    (objects, items)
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
    model_path: &str,
    id: &str,
    data: &[u8],
    cache: &mut BTreeMap<String, BTreeMap<String, ObjectMesh>>,
    depth: usize,
    out: &mut Mesh,
) -> Result<()> {
    if depth > 8 {
        return Err(SlicerError::Parse("3MF component nesting too deep".into()));
    }
    if !cache.contains_key(model_path) {
        let bytes = zipread::read_entry(data, model_path)?;
        let xml = String::from_utf8_lossy(&bytes);
        let (objects, _) = parse_model(&xml);
        cache.insert(model_path.to_string(), objects);
    }
    let (tris, verts, components) = {
        let objects = cache.get(model_path).expect("inserted above");
        let om = objects
            .get(id)
            .ok_or_else(|| SlicerError::Parse(format!("3MF object '{id}' missing in '{model_path}'")))?;
        let comp_tuples: Vec<(String, String, [f64; 12])> = om
            .components
            .iter()
            .map(|c| {
                (
                    c.path.clone().unwrap_or_else(|| model_path.to_string()),
                    c.object_id.clone(),
                    c.transform,
                )
            })
            .collect();
        (om.tris.clone(), om.verts.clone(), comp_tuples)
    };
    for t in &tris {
        if t.iter().all(|&i| i < verts.len()) {
            out.triangles.push([verts[t[0]], verts[t[1]], verts[t[2]]]);
        }
    }
    for (target_path, cid, m) in components {
        let mut sub = Mesh::new(out.name.clone());
        expand(&target_path, &cid, data, cache, depth + 1, &mut sub)?;
        for t in sub.triangles {
            out.triangles.push([
                apply_transform(t[0], &m),
                apply_transform(t[1], &m),
                apply_transform(t[2], &m),
            ]);
        }
    }
    Ok(())
}

fn expand_item(
    root_path: &str,
    item: &BuildItem,
    data: &[u8],
    cache: &mut BTreeMap<String, BTreeMap<String, ObjectMesh>>,
    out: &mut Mesh,
) -> Result<()> {
    let mut sub = Mesh::new(out.name.clone());
    expand(root_path, &item.object_id, data, cache, 0, &mut sub)?;
    for t in sub.triangles {
        out.triangles.push([
            apply_transform(t[0], &item.transform),
            apply_transform(t[1], &item.transform),
            apply_transform(t[2], &item.transform),
        ]);
    }
    Ok(())
}

pub fn load_3mf(data: &[u8], name: String) -> Result<Mesh> {
    load_3mf_plate(data, name, None)
}

/// `plate`: 1-based build-item index; `None` merges every build item.
pub fn load_3mf_plate(data: &[u8], name: String, plate: Option<usize>) -> Result<Mesh> {
    let (root_path, model) = match zipread::read_entry(data, "3D/3dmodel.model") {
        Ok(bytes) => ("3D/3dmodel.model", bytes),
        Err(_) => (
            "3D/Mesh/3dmesh.model",
            zipread::read_entry(data, "3D/Mesh/3dmesh.model")?,
        ),
    };
    let xml = String::from_utf8_lossy(&model).to_string();
    let (objects, items) = parse_model(&xml);
    let mut cache: BTreeMap<String, BTreeMap<String, ObjectMesh>> = BTreeMap::new();
    let object_ids: Vec<String> = objects.keys().cloned().collect();
    cache.insert(root_path.to_string(), objects);

    let mut mesh = Mesh::new(name);
    match plate {
        Some(n) => {
            let item = items
                .get(n - 1)
                .ok_or_else(|| SlicerError::Parse(format!("3MF has no plate/item {n}")))?;
            expand_item(root_path, item, data, &mut cache, &mut mesh)?;
        }
        None => {
            if items.is_empty() {
                for id in &object_ids {
                    expand(root_path, id, data, &mut cache, 0, &mut mesh)?;
                }
            } else {
                for item in &items {
                    expand_item(root_path, item, data, &mut cache, &mut mesh)?;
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
    let (_, items) = parse_model(&xml);
    Ok(items.len())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn stored_zip(entries: &[(&str, &[u8])]) -> Vec<u8> {
        let mut out = Vec::new();
        for (name, body) in entries {
            out.extend_from_slice(b"PK\x03\x04");
            out.extend_from_slice(&20u16.to_le_bytes()); // version
            out.extend_from_slice(&0u16.to_le_bytes()); // flags
            out.extend_from_slice(&0u16.to_le_bytes()); // method = store
            out.extend_from_slice(&0u16.to_le_bytes()); // mod time
            out.extend_from_slice(&0u16.to_le_bytes()); // mod date
            out.extend_from_slice(&0u32.to_le_bytes()); // crc
            out.extend_from_slice(&(body.len() as u32).to_le_bytes());
            out.extend_from_slice(&(body.len() as u32).to_le_bytes());
            out.extend_from_slice(&(name.len() as u16).to_le_bytes());
            out.extend_from_slice(&0u16.to_le_bytes()); // extra len
            out.extend_from_slice(name.as_bytes());
            out.extend_from_slice(body);
        }
        out
    }

    #[test]
    fn loads_multifile_component_with_item_transform() {
        let root = br#"<model>
  <resources>
    <object id="2">
      <components>
        <component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 10 0 0"/>
      </components>
    </object>
  </resources>
  <build>
    <item objectid="2" transform="1 0 0 0 1 0 0 0 1 0 5 0"/>
  </build>
</model>"#;
        let sub = br#"<model>
  <resources>
    <object id="1">
      <mesh>
        <vertices>
          <vertex x="0" y="0" z="0"/>
          <vertex x="1" y="0" z="0"/>
          <vertex x="0" y="1" z="0"/>
        </vertices>
        <triangles>
          <triangle v1="0" v2="1" v3="2"/>
        </triangles>
      </mesh>
    </object>
  </resources>
</model>"#;
        let archive = stored_zip(&[
            ("3D/3dmodel.model", root),
            ("3D/Objects/object_1.model", sub),
        ]);
        let mesh = load_3mf(&archive, "test".into()).expect("load multi-file 3mf");
        assert_eq!(mesh.triangles.len(), 1);
        assert_eq!(mesh.triangles[0][0], Vec3::new(10.0, 5.0, 0.0));
        assert_eq!(mesh.triangles[0][1], Vec3::new(11.0, 5.0, 0.0));
        assert_eq!(mesh.triangles[0][2], Vec3::new(10.0, 6.0, 0.0));
    }
}
