//! just-slicer core: mesh -> layers -> toolpaths -> G-code pipeline.
//! Flat re-export surface over the internal modules; all fallible calls
//! return `Result<T>` with `SlicerError`.

pub mod error;
pub mod gcode;
pub mod json;
pub mod math;
pub mod mesh;
pub mod polygon;
pub mod profile;
pub mod slicer;
pub mod support;
pub mod threemf;
pub mod toolpath;
pub mod zipread;

pub use error::{Result, SlicerError};
pub use gcode::{write_gcode, GcodeStats};
pub use mesh::Mesh;
pub use profile::{Flavor, InfillPattern, Profile, SeamPosition, SupportStyle};
pub use slicer::LayerSlice;
pub use toolpath::{Path, Role, ToolLayer};

#[derive(Debug, Clone, Default)]
pub struct SliceOptions {
    pub orient: bool,
    pub scale: Option<f64>,
    pub plate: Option<usize>,
}

#[derive(Debug, Clone)]
pub struct SliceOutput {
    pub gcode: String,
    pub stats: GcodeStats,
}

pub fn prepare_mesh(mesh: &mut Mesh, profile: &Profile, opts: &SliceOptions) -> Result<()> {
    if let Some(k) = opts.scale {
        if !k.is_finite() || k <= 0.0 {
            return Err(SlicerError::Geometry(
                "scale must be a positive finite number".into(),
            ));
        }
        mesh.scale_uniform(k);
    }
    if opts.orient {
        mesh.auto_orient();
    }
    mesh.place_on_bed(profile.bed_x, profile.bed_y);
    if mesh.is_empty() {
        return Err(SlicerError::Geometry("empty model: no triangles".into()));
    }
    Ok(())
}

pub fn build_tool_layers(mesh: &Mesh, profile: &Profile) -> Vec<ToolLayer> {
    let layers = slicer::slice_mesh(mesh, profile);
    let (body, iface) = support::generate_supports(&layers, profile);
    toolpath::build_toolpaths(&layers, profile, &body, &iface)
}

pub fn slice_file(input: &std::path::Path, profile: &Profile, opts: &SliceOptions) -> Result<SliceOutput> {
    let mut mesh = if let Some(n) = opts.plate {
        if n < 1 {
            return Err(SlicerError::Geometry("plate index is 1-based".into()));
        }
        let ext = input
            .extension()
            .and_then(|e| e.to_str())
            .unwrap_or("")
            .to_ascii_lowercase();
        if ext != "3mf" {
            return Err(SlicerError::Unsupported(
                "--plate only applies to .3mf files".into(),
            ));
        }
        let data = std::fs::read(input)?;
        let name = input
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or("model")
            .to_string();
        threemf::load_3mf_plate(&data, name, Some(n))?
    } else {
        mesh::load_file(input)?
    };
    prepare_mesh(&mut mesh, profile, opts)?;
    let tool_layers = build_tool_layers(&mesh, profile);
    if tool_layers.is_empty() || tool_layers.iter().all(|l| l.paths.is_empty()) {
        return Err(SlicerError::Geometry(
            "nothing to slice: model produced no toolpaths".into(),
        ));
    }
    let (gcode, stats) = gcode::write_gcode(&tool_layers, profile);
    Ok(SliceOutput { gcode, stats })
}
