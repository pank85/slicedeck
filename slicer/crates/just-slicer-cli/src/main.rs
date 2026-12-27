//! just-slicer CLI: slice 3D models to G-code and report model info.
//! Hand-rolled std-only argument parsing; exit code 0 is success, 1 is a
//! runtime failure, and 2 is a usage error.

mod klipper;

use just_slicer_core::mesh;
use just_slicer_core::threemf;
use just_slicer_core::{slice_file, Profile, SliceOptions, SlicerError};
use std::path::Path;
use std::process::ExitCode;

const USAGE: &str = "Usage:\n  just-slicer slice <MODEL> [--profile <FILE>] [--output <FILE>] [--layer-height <MM>] [--orient] [--scale <K>] [--plate <N>] [--moonraker <URL> [--moonraker-api-key <KEY>] | --klipper-ssh <TARGET>]\n  just-slicer info <MODEL> [--plate <N>]\n  just-slicer --help\n  just-slicer --version\n\nCommands:\n  slice <MODEL>  Slice a model (.stl, .obj, .3mf) to G-code\n  info <MODEL>   Print model info (triangles, bounding box)\n\nOptions for slice:\n  --profile <FILE>         Profile JSON file (default: built-in defaults)\n  --output <FILE>          Output G-code file (default: <model stem>.gcode)\n  --layer-height <MM>      Layer height in mm (overrides the profile)\n  --orient                 Auto-orient the model before slicing\n  --scale <K>              Uniform scale factor\n  --plate <N>              3MF build-item index, 1-based (.3mf only)\n  --moonraker <URL>        Fetch Klipper max_velocity via Moonraker HTTP and cap speeds\n  --moonraker-api-key <K>  Moonraker X-Api-Key header (or MOONRAKER_API_KEY env var)\n  --klipper-ssh <HOST>     Fetch Klipper max_velocity from printer.cfg via SSH and cap speeds\n\nOptions for info:\n  --plate <N>              3MF build-item index, 1-based (.3mf only)\n\nGlobal options:\n  --help, -h               Show this help and exit\n  --version, -V            Show version and exit\n";

fn usage_error(msg: &str) -> u8 {
    eprintln!("error: {}", msg);
    eprint!("{}", USAGE);
    2
}

fn runtime_error(err: &SlicerError) -> u8 {
    eprintln!("error: {}", err);
    1
}

fn flag_value(args: &[String], index: usize, flag: &str) -> Result<String, String> {
    match args.get(index + 1) {
        Some(value) if !value.starts_with("--") => Ok(value.clone()),
        _ => Err(format!("missing value for {flag}")),
    }
}

fn parse_number(flag: &str, value: &str) -> Result<f64, String> {
    match value.parse::<f64>() {
        Ok(n) => Ok(n),
        Err(_) => Err(format!("{flag} expects a number, got '{value}'")),
    }
}

fn parse_plate(value: &str) -> Result<usize, String> {
    match value.parse::<usize>() {
        Ok(n) if n >= 1 => Ok(n),
        _ => Err(format!("--plate expects a positive integer, got '{value}'")),
    }
}

struct SliceArgs {
    model: String,
    profile: Option<String>,
    output: Option<String>,
    layer_height: Option<f64>,
    orient: bool,
    scale: Option<f64>,
    plate: Option<usize>,
    moonraker: Option<String>,
    moonraker_api_key: Option<String>,
    klipper_ssh: Option<String>,
}

struct InfoArgs {
    model: String,
    plate: Option<usize>,
}

fn parse_slice_args(args: &[String]) -> Result<SliceArgs, String> {
    let mut model: Option<String> = None;
    let mut profile: Option<String> = None;
    let mut output: Option<String> = None;
    let mut layer_height: Option<f64> = None;
    let mut orient = false;
    let mut scale: Option<f64> = None;
    let mut plate: Option<usize> = None;
    let mut moonraker: Option<String> = None;
    let mut moonraker_api_key: Option<String> = None;
    let mut klipper_ssh: Option<String> = None;
    let mut i = 0usize;
    while i < args.len() {
        let arg = match args.get(i) {
            Some(a) => a.clone(),
            None => break,
        };
        if arg == "--orient" {
            orient = true;
            i += 1;
        } else if arg == "--profile" {
            profile = Some(flag_value(args, i, "--profile")?);
            i += 2;
        } else if arg == "--output" {
            output = Some(flag_value(args, i, "--output")?);
            i += 2;
        } else if arg == "--layer-height" {
            let raw = flag_value(args, i, "--layer-height")?;
            layer_height = Some(parse_number("--layer-height", &raw)?);
            i += 2;
        } else if arg == "--scale" {
            let raw = flag_value(args, i, "--scale")?;
            scale = Some(parse_number("--scale", &raw)?);
            i += 2;
        } else if arg == "--plate" {
            let raw = flag_value(args, i, "--plate")?;
            plate = Some(parse_plate(&raw)?);
            i += 2;
        } else if arg == "--moonraker" {
            moonraker = Some(flag_value(args, i, "--moonraker")?);
            i += 2;
        } else if arg == "--moonraker-api-key" {
            moonraker_api_key = Some(flag_value(args, i, "--moonraker-api-key")?);
            i += 2;
        } else if arg == "--klipper-ssh" {
            klipper_ssh = Some(flag_value(args, i, "--klipper-ssh")?);
            i += 2;
        } else if arg.starts_with('-') && arg != "-" {
            return Err(format!("unknown flag: {arg}"));
        } else if model.is_some() {
            return Err(format!("unexpected argument: {arg}"));
        } else {
            model = Some(arg);
            i += 1;
        }
    }
    if moonraker.is_some() && klipper_ssh.is_some() {
        return Err("cannot use both --moonraker and --klipper-ssh".to_string());
    }
    if moonraker_api_key.is_some() && moonraker.is_none() {
        return Err("--moonraker-api-key requires --moonraker".to_string());
    }
    match model {
        Some(m) => Ok(SliceArgs {
            model: m,
            profile,
            output,
            layer_height,
            orient,
            scale,
            plate,
            moonraker,
            moonraker_api_key,
            klipper_ssh,
        }),
        None => Err("missing <MODEL>".to_string()),
    }
}

fn parse_info_args(args: &[String]) -> Result<InfoArgs, String> {
    let mut model: Option<String> = None;
    let mut plate: Option<usize> = None;
    let mut i = 0usize;
    while i < args.len() {
        let arg = match args.get(i) {
            Some(a) => a.clone(),
            None => break,
        };
        if arg == "--plate" {
            let raw = flag_value(args, i, "--plate")?;
            plate = Some(parse_plate(&raw)?);
            i += 2;
        } else if arg.starts_with('-') && arg != "-" {
            return Err(format!("unknown flag: {arg}"));
        } else if model.is_some() {
            return Err(format!("unexpected argument: {arg}"));
        } else {
            model = Some(arg);
            i += 1;
        }
    }
    match model {
        Some(m) => Ok(InfoArgs { model: m, plate }),
        None => Err("missing <MODEL>".to_string()),
    }
}

fn load_mesh_for_info(model: &str, plate: Option<usize>) -> Result<mesh::Mesh, SlicerError> {
    if let Some(n) = plate {
        if n < 1 {
            return Err(SlicerError::Geometry("plate index is 1-based".into()));
        }
        let path = Path::new(model);
        let ext = path
            .extension()
            .and_then(|e| e.to_str())
            .unwrap_or("")
            .to_ascii_lowercase();
        if ext != "3mf" {
            return Err(SlicerError::Unsupported(
                "--plate only applies to .3mf files".into(),
            ));
        }
        let data = std::fs::read(path)?;
        let name = path
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or("model")
            .to_string();
        threemf::load_3mf_plate(&data, name, Some(n))
    } else {
        mesh::load_file(Path::new(model))
    }
}

fn run_slice(args: SliceArgs) -> u8 {
    let mut profile = match &args.profile {
        None => Profile::default(),
        Some(path) => {
            let text = match std::fs::read_to_string(path) {
                Ok(t) => t,
                Err(e) => return runtime_error(&SlicerError::Io(e)),
            };
            match Profile::from_json_text(&text) {
                Ok(p) => p,
                Err(e) => return runtime_error(&e),
            }
        }
    };
    if let Some(layer_height) = args.layer_height {
        profile.layer_height = layer_height;
        if !layer_height.is_finite() {
            return runtime_error(&SlicerError::Profile(format!(
                "layer_height {layer_height} outside (0, nozzle {}]",
                profile.nozzle_diameter
            )));
        }
        if let Err(e) = profile.validate() {
            return runtime_error(&e);
        }
    }
    let fetched_limits = if let Some(url) = &args.moonraker {
        let env_key = std::env::var("MOONRAKER_API_KEY").ok();
        let api_key = args.moonraker_api_key.as_deref().or(env_key.as_deref());
        match klipper::fetch_via_moonraker(url, api_key) {
            Ok(limits) => Some(limits),
            Err(e) => return runtime_error(&e),
        }
    } else if let Some(target) = &args.klipper_ssh {
        match klipper::fetch_via_ssh(target) {
            Ok(limits) => Some(limits),
            Err(e) => return runtime_error(&e),
        }
    } else {
        None
    };
    if let Some(limits) = &fetched_limits {
        let clamped = klipper::clamp_profile_speeds(&mut profile, limits.max_velocity);
        if clamped.is_empty() {
            eprintln!(
                "klipper: max_velocity={:.1} mm/s (no speeds clamped)",
                limits.max_velocity
            );
        } else {
            let names: Vec<&str> = clamped.iter().map(|(name, _, _)| *name).collect();
            eprintln!(
                "klipper: max_velocity={:.1} mm/s (clamped {})",
                limits.max_velocity,
                names.join(", ")
            );
        }
    }
    let opts = SliceOptions {
        orient: args.orient,
        scale: args.scale,
        plate: args.plate,
    };
    let output = match slice_file(Path::new(&args.model), &profile, &opts) {
        Ok(o) => o,
        Err(e) => return runtime_error(&e),
    };
    let output_path = match &args.output {
        Some(o) => o.clone(),
        None => {
            let stem = Path::new(&args.model)
                .file_stem()
                .and_then(|s| s.to_str())
                .filter(|s| !s.is_empty())
                .unwrap_or("model");
            format!("{stem}.gcode")
        }
    };
    if let Err(e) = std::fs::write(Path::new(&output_path), output.gcode.as_bytes()) {
        return runtime_error(&SlicerError::Io(e));
    }
    println!(
        "wrote {} layers={} filament_mm={:.1} filament_g={:.2} time_secs={:.0}",
        output_path,
        output.stats.layer_count,
        output.stats.filament_mm,
        output.stats.filament_g,
        output.stats.print_time_secs
    );
    0
}

fn run_info(args: InfoArgs) -> u8 {
    let loaded = match load_mesh_for_info(&args.model, args.plate) {
        Ok(m) => m,
        Err(e) => return runtime_error(&e),
    };
    if loaded.is_empty() {
        return runtime_error(&SlicerError::Geometry(
            "empty model: no triangles".into(),
        ));
    }
    let bbox = loaded.bbox();
    let size = bbox.size();
    println!("file: {}", args.model);
    println!("triangles: {}", loaded.triangles.len());
    println!("size_mm: {:.3} x {:.3} x {:.3}", size.x, size.y, size.z);
    println!("min: {:.3}, {:.3}, {:.3}", bbox.min.x, bbox.min.y, bbox.min.z);
    println!("max: {:.3}, {:.3}, {:.3}", bbox.max.x, bbox.max.y, bbox.max.z);
    0
}

fn run() -> u8 {
    let argv: Vec<String> = std::env::args_os()
        .map(|arg| arg.to_string_lossy().into_owned())
        .collect();
    let args: Vec<String> = argv.into_iter().skip(1).collect();
    if args.is_empty() {
        return usage_error("missing subcommand");
    }
    let first = match args.first() {
        Some(f) => f.clone(),
        None => return usage_error("missing subcommand"),
    };
    if first == "--help" || first == "-h" {
        print!("{}", USAGE);
        return 0;
    }
    if first == "--version" || first == "-V" {
        println!("just-slicer 0.1.0");
        return 0;
    }
    let rest: &[String] = match args.get(1..) {
        Some(s) => s,
        None => &[],
    };
    if first == "slice" {
        if rest.iter().any(|a| a.as_str() == "--help" || a.as_str() == "-h") {
            print!("{}", USAGE);
            return 0;
        }
        match parse_slice_args(rest) {
            Ok(parsed) => run_slice(parsed),
            Err(msg) => usage_error(&msg),
        }
    } else if first == "info" {
        if rest.iter().any(|a| a.as_str() == "--help" || a.as_str() == "-h") {
            print!("{}", USAGE);
            return 0;
        }
        match parse_info_args(rest) {
            Ok(parsed) => run_info(parsed),
            Err(msg) => usage_error(&msg),
        }
    } else if first.starts_with('-') {
        usage_error(&format!("unknown flag: {first}"))
    } else {
        usage_error(&format!("unknown subcommand: {first}"))
    }
}

fn main() -> ExitCode {
    ExitCode::from(run())
}
