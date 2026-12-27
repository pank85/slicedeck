//! Clean profile: one flat JSON object, ~50 keys. This is the whole config surface —
//! there is no preset inheritance, no vendor tree, no hidden defaults elsewhere.

use crate::error::{Result, SlicerError};
use crate::json::{self, Json};

#[derive(Debug, Clone, PartialEq)]
pub enum Flavor {
    Klipper,
    Marlin,
}

#[derive(Debug, Clone, PartialEq)]
pub enum InfillPattern {
    Lines,
    Grid,
    Gyroid,
    Triangles,
    Concentric,
}

#[derive(Debug, Clone, PartialEq)]
pub enum SeamPosition {
    Aligned,
    Back,
    Random,
    Nearest,
}

#[derive(Debug, Clone, PartialEq)]
pub enum SupportStyle {
    Grid,
    Fins,
}

#[derive(Debug, Clone)]
pub struct Profile {
    // machine
    pub bed_x: f64,
    pub bed_y: f64,
    pub max_height: f64,
    pub nozzle_diameter: f64,
    pub flavor: Flavor,
    pub start_gcode: String,
    pub end_gcode: String,
    pub before_layer_change_gcode: String,
    pub after_layer_change_gcode: String,
    // filament
    pub filament_diameter: f64,
    pub filament_density: f64,
    pub flow_ratio: f64,
    pub nozzle_temp: f64,
    pub nozzle_temp_first_layer: f64,
    pub bed_temp: f64,
    pub bed_temp_first_layer: f64,
    pub fan_min: f64,
    pub fan_max: f64,
    pub fan_disable_first_layers: u32,
    pub pressure_advance: f64,
    // layers & walls
    pub layer_height: f64,
    pub first_layer_height: f64,
    pub wall_loops: u32,
    pub line_width: f64,
    pub outer_wall_line_width: f64,
    pub top_shell_layers: u32,
    pub bottom_shell_layers: u32,
    pub top_shell_thickness: f64,
    pub bottom_shell_thickness: f64,
    // infill
    pub infill_density: f64,
    pub infill_pattern: InfillPattern,
    pub infill_angle: f64,
    pub infill_wall_overlap: f64,
    // speeds (mm/s)
    pub speed_outer_wall: f64,
    pub speed_inner_wall: f64,
    pub speed_infill: f64,
    pub speed_top: f64,
    pub speed_travel: f64,
    pub speed_first_layer: f64,
    pub speed_bridge: f64,
    pub speed_support: f64,
    pub speed_ironing: f64,
    // accelerations (mm/s^2; 0 = unset / leave firmware default)
    pub accel_default: f64,
    pub accel_outer_wall: f64,
    pub accel_inner_wall: f64,
    pub accel_infill: f64,
    pub accel_top: f64,
    pub accel_travel: f64,
    pub accel_first_layer: f64,
    // bridging / overhang
    pub bridge_flow: f64,
    pub bridge_fan: f64,
    pub overhang_speed_factor: f64,
    // seam
    pub seam_position: SeamPosition,
    pub seam_gap: f64,
    // ironing
    pub ironing: bool,
    pub ironing_flow: f64,
    pub ironing_spacing: f64,
    // supports
    pub enable_support: bool,
    pub support_threshold_angle: f64,
    pub support_density: f64,
    pub support_line_width: f64,
    pub support_top_z_distance: f64,
    pub support_bottom_z_distance: f64,
    pub support_interface_layers: u32,
    pub support_interface_density: f64,
    pub support_xy_distance: f64,
    pub support_style: SupportStyle,
    pub fin_spacing: f64,
    // brim / skirt / adhesion
    pub brim_width: f64,
    pub brim_loops: u32,
    pub skirt_loops: u32,
    pub skirt_distance: f64,
    pub skirt_height_layers: u32,
    pub elephant_foot_compensation: f64,
    // retraction
    pub retraction_length: f64,
    pub retraction_speed: f64,
    pub deretraction_speed: f64,
    pub z_hop: bool,
    pub z_hop_height: f64,
    pub retract_on_layer_change: bool,
    // cooling
    pub min_layer_time: f64,
    pub min_print_speed: f64,
    // misc
    pub arc_fitting: bool,
    pub spiral_vase: bool,
}

impl Default for Profile {
    fn default() -> Self {
        Self {
            bed_x: 220.0,
            bed_y: 220.0,
            max_height: 250.0,
            nozzle_diameter: 0.4,
            flavor: Flavor::Klipper,
            start_gcode: "G28\nG1 Z5 F3000".into(),
            end_gcode: "M400\nG1 E-4 F2700\nG91\nG1 Z10\nG90\nM104 S0\nM140 S0\nM107\nM84".into(),
            before_layer_change_gcode: String::new(),
            after_layer_change_gcode: String::new(),
            filament_diameter: 1.75,
            filament_density: 1.24,
            flow_ratio: 1.0,
            nozzle_temp: 210.0,
            nozzle_temp_first_layer: 215.0,
            bed_temp: 60.0,
            bed_temp_first_layer: 65.0,
            fan_min: 40.0,
            fan_max: 100.0,
            fan_disable_first_layers: 1,
            pressure_advance: 0.0,
            layer_height: 0.2,
            first_layer_height: 0.28,
            wall_loops: 3,
            line_width: 0.45,
            outer_wall_line_width: 0.42,
            top_shell_layers: 4,
            bottom_shell_layers: 3,
            top_shell_thickness: 0.8,
            bottom_shell_thickness: 0.6,
            infill_density: 0.15,
            infill_pattern: InfillPattern::Gyroid,
            infill_angle: 45.0,
            infill_wall_overlap: 0.15,
            speed_outer_wall: 40.0,
            speed_inner_wall: 60.0,
            speed_infill: 80.0,
            speed_top: 30.0,
            speed_travel: 150.0,
            speed_first_layer: 20.0,
            speed_bridge: 25.0,
            speed_support: 60.0,
            speed_ironing: 15.0,
            accel_default: 0.0,
            accel_outer_wall: 0.0,
            accel_inner_wall: 0.0,
            accel_infill: 0.0,
            accel_top: 0.0,
            accel_travel: 0.0,
            accel_first_layer: 0.0,
            bridge_flow: 1.0,
            bridge_fan: 100.0,
            overhang_speed_factor: 0.6,
            seam_position: SeamPosition::Back,
            seam_gap: 0.1,
            ironing: false,
            ironing_flow: 0.1,
            ironing_spacing: 0.15,
            enable_support: false,
            support_threshold_angle: 45.0,
            support_density: 0.15,
            support_line_width: 0.42,
            support_top_z_distance: 0.2,
            support_bottom_z_distance: 0.2,
            support_interface_layers: 2,
            support_interface_density: 0.6,
            support_xy_distance: 0.35,
            support_style: SupportStyle::Grid,
            fin_spacing: 3.0,
            brim_width: 0.0,
            brim_loops: 0,
            skirt_loops: 1,
            skirt_distance: 4.0,
            skirt_height_layers: 1,
            elephant_foot_compensation: 0.0,
            retraction_length: 0.8,
            retraction_speed: 40.0,
            deretraction_speed: 30.0,
            z_hop: true,
            z_hop_height: 0.0, // 0 = auto clever Z-hop scaled from layer height & nozzle
            retract_on_layer_change: false,
            min_layer_time: 8.0,
            min_print_speed: 10.0,
            arc_fitting: false,
            spiral_vase: false,
        }
    }
}

fn f(p: &Json, key: &str, cur: f64) -> f64 {
    p.get(key).and_then(|v| v.as_f64()).unwrap_or(cur)
}
fn u(p: &Json, key: &str, cur: u32) -> u32 {
    p.get(key).and_then(|v| v.as_f64()).map(|n| n.max(0.0) as u32).unwrap_or(cur)
}
fn b(p: &Json, key: &str, cur: bool) -> bool {
    p.get(key).and_then(|v| v.as_bool()).unwrap_or(cur)
}
fn s(p: &Json, key: &str, cur: &str) -> String {
    p.get(key).and_then(|v| v.as_str()).unwrap_or(cur).to_string()
}

impl Profile {
    pub fn from_json_text(text: &str) -> Result<Self> {
        let j = json::parse(text)?;
        let mut p = Profile::default();
        p.bed_x = f(&j, "bed_x", p.bed_x);
        p.bed_y = f(&j, "bed_y", p.bed_y);
        p.max_height = f(&j, "max_height", p.max_height);
        p.nozzle_diameter = f(&j, "nozzle_diameter", p.nozzle_diameter);
        p.flavor = match s(&j, "flavor", "klipper").to_ascii_lowercase().as_str() {
            "marlin" => Flavor::Marlin,
            _ => Flavor::Klipper,
        };
        p.start_gcode = s(&j, "start_gcode", &p.start_gcode.clone());
        p.end_gcode = s(&j, "end_gcode", &p.end_gcode.clone());
        p.before_layer_change_gcode = s(&j, "before_layer_change_gcode", &p.before_layer_change_gcode.clone());
        p.after_layer_change_gcode = s(&j, "after_layer_change_gcode", &p.after_layer_change_gcode.clone());
        p.filament_diameter = f(&j, "filament_diameter", p.filament_diameter);
        p.filament_density = f(&j, "filament_density", p.filament_density);
        p.flow_ratio = f(&j, "flow_ratio", p.flow_ratio);
        p.nozzle_temp = f(&j, "nozzle_temp", p.nozzle_temp);
        p.nozzle_temp_first_layer = f(&j, "nozzle_temp_first_layer", p.nozzle_temp_first_layer);
        p.bed_temp = f(&j, "bed_temp", p.bed_temp);
        p.bed_temp_first_layer = f(&j, "bed_temp_first_layer", p.bed_temp_first_layer);
        p.fan_min = f(&j, "fan_min", p.fan_min);
        p.fan_max = f(&j, "fan_max", p.fan_max);
        p.fan_disable_first_layers = u(&j, "fan_disable_first_layers", p.fan_disable_first_layers);
        p.pressure_advance = f(&j, "pressure_advance", p.pressure_advance);
        p.layer_height = f(&j, "layer_height", p.layer_height);
        p.first_layer_height = f(&j, "first_layer_height", p.first_layer_height);
        p.wall_loops = u(&j, "wall_loops", p.wall_loops).max(1);
        p.line_width = f(&j, "line_width", p.line_width);
        p.outer_wall_line_width = f(&j, "outer_wall_line_width", p.outer_wall_line_width);
        p.top_shell_layers = u(&j, "top_shell_layers", p.top_shell_layers);
        p.bottom_shell_layers = u(&j, "bottom_shell_layers", p.bottom_shell_layers);
        p.top_shell_thickness = f(&j, "top_shell_thickness", p.top_shell_thickness);
        p.bottom_shell_thickness = f(&j, "bottom_shell_thickness", p.bottom_shell_thickness);
        p.infill_density = f(&j, "infill_density", p.infill_density).clamp(0.0, 1.0);
        p.infill_pattern = match s(&j, "infill_pattern", "gyroid").to_ascii_lowercase().as_str() {
            "grid" => InfillPattern::Grid,
            "triangles" => InfillPattern::Triangles,
            "concentric" => InfillPattern::Concentric,
            "lines" | "line" | "rectilinear" | "alignedrectilinear" | "crosshatch" => InfillPattern::Lines,
            _ => InfillPattern::Gyroid,
        };
        p.infill_angle = f(&j, "infill_angle", p.infill_angle);
        p.infill_wall_overlap = f(&j, "infill_wall_overlap", p.infill_wall_overlap);
        p.speed_outer_wall = f(&j, "speed_outer_wall", p.speed_outer_wall);
        p.speed_inner_wall = f(&j, "speed_inner_wall", p.speed_inner_wall);
        p.speed_infill = f(&j, "speed_infill", p.speed_infill);
        p.speed_top = f(&j, "speed_top", p.speed_top);
        p.speed_travel = f(&j, "speed_travel", p.speed_travel);
        p.speed_first_layer = f(&j, "speed_first_layer", p.speed_first_layer);
        p.speed_bridge = f(&j, "speed_bridge", p.speed_bridge);
        p.speed_support = f(&j, "speed_support", p.speed_support);
        p.speed_ironing = f(&j, "speed_ironing", p.speed_ironing);
        p.accel_default = f(&j, "accel_default", p.accel_default).max(0.0);
        p.accel_outer_wall = f(&j, "accel_outer_wall", p.accel_outer_wall).max(0.0);
        p.accel_inner_wall = f(&j, "accel_inner_wall", p.accel_inner_wall).max(0.0);
        p.accel_infill = f(&j, "accel_infill", p.accel_infill).max(0.0);
        p.accel_top = f(&j, "accel_top", p.accel_top).max(0.0);
        p.accel_travel = f(&j, "accel_travel", p.accel_travel).max(0.0);
        p.accel_first_layer = f(&j, "accel_first_layer", p.accel_first_layer).max(0.0);
        p.bridge_flow = f(&j, "bridge_flow", p.bridge_flow);
        p.bridge_fan = f(&j, "bridge_fan", p.bridge_fan);
        p.overhang_speed_factor = f(&j, "overhang_speed_factor", p.overhang_speed_factor);
        p.seam_position = match s(&j, "seam_position", "back").to_ascii_lowercase().as_str() {
            "aligned" => SeamPosition::Aligned,
            "random" => SeamPosition::Random,
            "nearest" => SeamPosition::Nearest,
            _ => SeamPosition::Back,
        };
        p.seam_gap = f(&j, "seam_gap", p.seam_gap);
        p.ironing = b(&j, "ironing", p.ironing);
        p.ironing_flow = f(&j, "ironing_flow", p.ironing_flow);
        p.ironing_spacing = f(&j, "ironing_spacing", p.ironing_spacing);
        p.enable_support = b(&j, "enable_support", p.enable_support);
        p.support_threshold_angle = f(&j, "support_threshold_angle", p.support_threshold_angle);
        p.support_density = f(&j, "support_density", p.support_density).clamp(0.0, 1.0);
        p.support_line_width = f(&j, "support_line_width", p.support_line_width);
        p.support_top_z_distance = f(&j, "support_top_z_distance", p.support_top_z_distance);
        p.support_bottom_z_distance = f(&j, "support_bottom_z_distance", p.support_bottom_z_distance);
        p.support_interface_layers = u(&j, "support_interface_layers", p.support_interface_layers);
        p.support_interface_density = f(&j, "support_interface_density", p.support_interface_density).clamp(0.0, 1.0);
        p.support_xy_distance = f(&j, "support_xy_distance", p.support_xy_distance);
        p.support_style = match s(&j, "support_style", "grid").to_ascii_lowercase().as_str() {
            "fins" => SupportStyle::Fins,
            _ => SupportStyle::Grid,
        };
        p.fin_spacing = f(&j, "fin_spacing", p.fin_spacing).max(0.8);
        p.brim_width = f(&j, "brim_width", p.brim_width);
        p.brim_loops = u(&j, "brim_loops", p.brim_loops);
        p.skirt_loops = u(&j, "skirt_loops", p.skirt_loops);
        p.skirt_distance = f(&j, "skirt_distance", p.skirt_distance);
        p.skirt_height_layers = u(&j, "skirt_height_layers", p.skirt_height_layers);
        p.elephant_foot_compensation = f(&j, "elephant_foot_compensation", p.elephant_foot_compensation);
        p.retraction_length = f(&j, "retraction_length", p.retraction_length);
        p.retraction_speed = f(&j, "retraction_speed", p.retraction_speed);
        p.deretraction_speed = f(&j, "deretraction_speed", p.deretraction_speed);
        p.z_hop = b(&j, "z_hop", p.z_hop);
        p.z_hop_height = f(&j, "z_hop_height", p.z_hop_height);
        p.retract_on_layer_change = b(&j, "retract_on_layer_change", p.retract_on_layer_change);
        p.min_layer_time = f(&j, "min_layer_time", p.min_layer_time);
        p.min_print_speed = f(&j, "min_print_speed", p.min_print_speed);
        p.arc_fitting = b(&j, "arc_fitting", p.arc_fitting);
        p.spiral_vase = b(&j, "spiral_vase", p.spiral_vase);
        p.validate()?;
        Ok(p)
    }

    pub fn validate(&self) -> Result<()> {
        if self.layer_height <= 0.0 || self.layer_height > self.nozzle_diameter {
            return Err(SlicerError::Profile(format!(
                "layer_height {} outside (0, nozzle {}]",
                self.layer_height, self.nozzle_diameter
            )));
        }
        if self.bed_x <= 0.0 || self.bed_y <= 0.0 || self.max_height <= 0.0 {
            return Err(SlicerError::Profile("bed size / max_height must be positive".into()));
        }
        if self.filament_diameter <= 0.0 || self.line_width <= 0.0 {
            return Err(SlicerError::Profile("filament_diameter / line_width must be positive".into()));
        }
        Ok(())
    }

    pub fn layer_z(&self, index: usize) -> f64 {
        if index == 0 {
            self.first_layer_height
        } else {
            self.first_layer_height + self.layer_height * index as f64
        }
    }
    pub fn layer_thickness(&self, index: usize) -> f64 {
        if index == 0 {
            self.first_layer_height
        } else {
            self.layer_height
        }
    }
}
