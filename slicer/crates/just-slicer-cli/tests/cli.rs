// Integration tests for the just-slicer CLI binary.
// Runs the built binary via CARGO_BIN_EXE_just-slicer; each test that
// writes files uses its own unique temp subdir and cleans it up.

use std::path::{Path, PathBuf};
use std::process::{Command, Output};

fn fixture_path() -> &'static str {
    concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../just-slicer-core/tests/fixtures/cube.stl"
    )
}

struct TestDir(PathBuf);

impl TestDir {
    fn new(tag: &str) -> Self {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let dir = std::env::temp_dir().join(format!(
            "just-slicer-cli-{tag}-{}-{nanos}",
            std::process::id()
        ));
        std::fs::create_dir_all(&dir).expect("create temp subdir");
        Self(dir)
    }

    fn path(&self) -> &Path {
        &self.0
    }
}

impl Drop for TestDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn run_bin(args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_just-slicer"))
        .args(args)
        .output()
        .expect("run just-slicer binary")
}

fn stdout_of(output: &Output) -> String {
    String::from_utf8_lossy(&output.stdout).into_owned()
}

fn stderr_of(output: &Output) -> String {
    String::from_utf8_lossy(&output.stderr).into_owned()
}

fn parse_layers(stdout: &str) -> usize {
    let marker = "layers=";
    let start = stdout.find(marker).expect("stdout contains layers=") + marker.len();
    let digits: String = stdout[start..]
        .chars()
        .take_while(|c| c.is_ascii_digit())
        .collect();
    digits.parse().expect("layers value parses as usize")
}

#[test]
fn slice_cube_writes_gcode_and_reports_100_layers() {
    let dir = TestDir::new("a-slice");
    let out_path = dir.path().join("cube.gcode");
    let out_str = out_path.to_string_lossy().into_owned();
    let output = run_bin(&["slice", fixture_path(), "--output", out_str.as_str()]);
    let stdout = stdout_of(&output);
    let stderr = stderr_of(&output);
    assert_eq!(
        output.status.code(),
        Some(0),
        "slice must exit 0; stdout: {stdout}; stderr: {stderr}"
    );
    assert!(stderr.is_empty(), "slice success must keep stderr empty: {stderr}");
    assert!(out_path.exists(), "output G-code file must exist");
    let gcode = std::fs::read_to_string(&out_path).expect("output G-code readable");
    assert!(gcode.contains(";LAYER_CHANGE"), "G-code must contain layer markers");
    assert!(stdout.starts_with("wrote "), "stdout must start with wrote: {stdout}");
    assert!(stdout.contains("layers=100"), "stdout must report 100 layers: {stdout}");
}

#[test]
fn slice_with_layer_height_changes_layer_count() {
    let dir = TestDir::new("b-layer-height");
    let default_out = dir.path().join("default.gcode");
    let default_str = default_out.to_string_lossy().into_owned();
    let default_run = run_bin(&["slice", fixture_path(), "--output", default_str.as_str()]);
    let default_stdout = stdout_of(&default_run);
    let default_stderr = stderr_of(&default_run);
    assert_eq!(
        default_run.status.code(),
        Some(0),
        "default slice must exit 0; stderr: {default_stderr}"
    );
    let custom_out = dir.path().join("custom.gcode");
    let custom_str = custom_out.to_string_lossy().into_owned();
    let custom_run = run_bin(&[
        "slice",
        fixture_path(),
        "--output",
        custom_str.as_str(),
        "--layer-height",
        "0.3",
    ]);
    let custom_stdout = stdout_of(&custom_run);
    let custom_stderr = stderr_of(&custom_run);
    assert_eq!(
        custom_run.status.code(),
        Some(0),
        "layer-height slice must exit 0; stderr: {custom_stderr}"
    );
    let default_layers = parse_layers(&default_stdout);
    let custom_layers = parse_layers(&custom_stdout);
    assert_ne!(
        custom_layers, default_layers,
        "layer-height 0.3 must change the layer count ({default_layers} vs {custom_layers})"
    );
}

#[test]
fn slice_nonexistent_model_exits_1_with_error_prefix() {
    let dir = TestDir::new("c-missing");
    let missing = dir.path().join("does-not-exist.stl");
    let missing_str = missing.to_string_lossy().into_owned();
    let out_path = dir.path().join("out.gcode");
    let out_str = out_path.to_string_lossy().into_owned();
    let output = run_bin(&["slice", missing_str.as_str(), "--output", out_str.as_str()]);
    let stdout = stdout_of(&output);
    let stderr = stderr_of(&output);
    assert_eq!(
        output.status.code(),
        Some(1),
        "missing model must exit 1; stdout: {stdout}; stderr: {stderr}"
    );
    assert!(
        stderr.starts_with("error:"),
        "stderr must start with error:: {stderr}"
    );
    assert!(stdout.is_empty(), "runtime failure must keep stdout empty: {stdout}");
}

#[test]
fn slice_unknown_flag_exits_2() {
    let output = run_bin(&["slice", fixture_path(), "--bogus"]);
    let stdout = stdout_of(&output);
    let stderr = stderr_of(&output);
    assert_eq!(
        output.status.code(),
        Some(2),
        "unknown flag must exit 2; stdout: {stdout}; stderr: {stderr}"
    );
    assert!(
        stderr.starts_with("error:"),
        "usage error stderr must start with error:: {stderr}"
    );
}

#[test]
fn info_cube_reports_12_triangles() {
    let output = run_bin(&["info", fixture_path()]);
    let stdout = stdout_of(&output);
    let stderr = stderr_of(&output);
    assert_eq!(
        output.status.code(),
        Some(0),
        "info must exit 0; stdout: {stdout}; stderr: {stderr}"
    );
    assert!(
        stdout.contains("triangles: 12"),
        "info must report 12 triangles: {stdout}"
    );
    assert!(stdout.contains("file: "), "info must print the file line: {stdout}");
    assert!(stdout.contains("size_mm: "), "info must print the size line: {stdout}");
    assert!(stdout.contains("min: "), "info must print the min line: {stdout}");
    assert!(stdout.contains("max: "), "info must print the max line: {stdout}");
}

#[test]
fn help_flag_exits_0() {
    let output = run_bin(&["--help"]);
    let stdout = stdout_of(&output);
    let stderr = stderr_of(&output);
    assert_eq!(
        output.status.code(),
        Some(0),
        "help must exit 0; stdout: {stdout}; stderr: {stderr}"
    );
    assert!(stdout.contains("slice"), "help must cover slice: {stdout}");
    assert!(stdout.contains("info"), "help must cover info: {stdout}");
    assert!(stdout.contains("--profile"), "help must cover --profile: {stdout}");
    assert!(stdout.contains("--plate"), "help must cover --plate: {stdout}");
}


