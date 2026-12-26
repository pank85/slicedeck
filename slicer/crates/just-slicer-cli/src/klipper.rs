//! Fetch Klipper motion limits (`max_velocity`, optional `max_accel`) via
//! Moonraker HTTP API or SSH (`printer.cfg`) and clamp profile speeds to them.
//! Std-only: raw `TcpStream` for HTTP, `ssh` subprocess for SSH.

use just_slicer_core::json;
use just_slicer_core::{Profile, SlicerError};
use std::io::{Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::process::Command;
use std::time::Duration;

const CONNECT_TIMEOUT: Duration = Duration::from_secs(5);
const IO_TIMEOUT: Duration = Duration::from_secs(10);
const DEFAULT_MOONRAKER_PORT: u16 = 7125;
const QUERY_SUFFIX: &str = "/printer/objects/query?toolhead=max_velocity,max_accel&configfile=settings";

#[derive(Debug, Clone, PartialEq)]
pub struct KlipperLimits {
    pub max_velocity: f64,
    pub max_accel: Option<f64>,
}

#[derive(Debug, Clone, PartialEq)]
struct HttpTarget {
    host: String,
    port: u16,
    base_path: String,
}

fn parse_http_url(url: &str) -> Result<HttpTarget, SlicerError> {
    let trimmed = url.trim();
    let rest = if let Some(after) = trimmed.strip_prefix("http://") {
        after
    } else if trimmed.starts_with("https://") {
        return Err(SlicerError::Unsupported(
            "https:// is not supported (std-only build); use http:// or --klipper-ssh".into(),
        ));
    } else if trimmed.contains("://") {
        return Err(SlicerError::Unsupported(format!(
            "unsupported Moonraker URL scheme in '{trimmed}'"
        )));
    } else {
        trimmed
    };

    let (authority, path_part) = match rest.find('/') {
        Some(idx) => (&rest[..idx], &rest[idx..]),
        None => (rest, ""),
    };
    let authority = authority.trim();
    if authority.is_empty() {
        return Err(SlicerError::Profile(format!(
            "missing host in Moonraker URL '{trimmed}'"
        )));
    }

    let (host, port) = if authority.starts_with('[') {
        let close = authority.find(']').ok_or_else(|| {
            SlicerError::Profile(format!("unclosed IPv6 host in Moonraker URL '{trimmed}'"))
        })?;
        let host = authority[1..close].to_string();
        let after = &authority[close + 1..];
        let port = if after.is_empty() {
            DEFAULT_MOONRAKER_PORT
        } else if let Some(p) = after.strip_prefix(':') {
            p.parse::<u16>().map_err(|_| {
                SlicerError::Profile(format!("invalid port '{p}' in Moonraker URL '{trimmed}'"))
            })?
        } else {
            return Err(SlicerError::Profile(format!(
                "invalid authority '{authority}' in Moonraker URL '{trimmed}'"
            )));
        };
        (host, port)
    } else if let Some((h, p)) = authority.rsplit_once(':') {
        let port = p.parse::<u16>().map_err(|_| {
            SlicerError::Profile(format!("invalid port '{p}' in Moonraker URL '{trimmed}'"))
        })?;
        (h.to_string(), port)
    } else {
        (authority.to_string(), DEFAULT_MOONRAKER_PORT)
    };

    if host.is_empty() {
        return Err(SlicerError::Profile(format!(
            "missing host in Moonraker URL '{trimmed}'"
        )));
    }
    let base_path = path_part.trim_end_matches('/').to_string();
    Ok(HttpTarget {
        host,
        port,
        base_path,
    })
}

fn decode_chunked(body: &[u8]) -> Result<Vec<u8>, SlicerError> {
    let mut out = Vec::new();
    let mut pos = 0usize;
    loop {
        let line_end = body[pos..]
            .windows(2)
            .position(|w| w == b"\r\n")
            .ok_or_else(|| SlicerError::Parse("malformed chunked HTTP response".into()))?;
        let size_line = std::str::from_utf8(&body[pos..pos + line_end])
            .map_err(|_| SlicerError::Parse("invalid UTF-8 in chunk size".into()))?;
        let size_hex = size_line.split(';').next().unwrap_or("").trim();
        let size = usize::from_str_radix(size_hex, 16)
            .map_err(|_| SlicerError::Parse(format!("bad chunk size '{size_hex}'")))?;
        pos += line_end + 2;
        if size == 0 {
            break;
        }
        let end = pos
            .checked_add(size)
            .filter(|&e| e <= body.len())
            .ok_or_else(|| SlicerError::Parse("truncated chunked HTTP response".into()))?;
        out.extend_from_slice(&body[pos..end]);
        pos = end;
        if body[pos..].starts_with(b"\r\n") {
            pos += 2;
        }
    }
    Ok(out)
}

fn parse_http_response(raw: &[u8]) -> Result<String, SlicerError> {
    let sep = raw
        .windows(4)
        .position(|w| w == b"\r\n\r\n")
        .ok_or_else(|| SlicerError::Parse("malformed HTTP response (missing header end)".into()))?;
    let headers_str = std::str::from_utf8(&raw[..sep])
        .map_err(|_| SlicerError::Parse("invalid UTF-8 in HTTP headers".into()))?;
    let mut lines = headers_str.split("\r\n");
    let status_line = lines.next().unwrap_or("");
    let status_code = status_line
        .split_whitespace()
        .nth(1)
        .and_then(|s| s.parse::<u16>().ok())
        .ok_or_else(|| SlicerError::Parse(format!("bad HTTP status line '{status_line}'")))?;
    if !(200..300).contains(&status_code) {
        return Err(SlicerError::Io(std::io::Error::new(
            std::io::ErrorKind::Other,
            format!("Moonraker HTTP {status_code}: {status_line}"),
        )));
    }
    let chunked = lines.any(|line| {
        if let Some((k, v)) = line.split_once(':') {
            k.trim().eq_ignore_ascii_case("transfer-encoding")
                && v.to_ascii_lowercase().contains("chunked")
        } else {
            false
        }
    });
    let raw_body = &raw[sep + 4..];
    let body_bytes = if chunked {
        decode_chunked(raw_body)?
    } else {
        raw_body.to_vec()
    };
    String::from_utf8(body_bytes)
        .map_err(|_| SlicerError::Parse("invalid UTF-8 in Moonraker response body".into()))
}

fn validate_velocity(v: f64, source: &str) -> Result<f64, SlicerError> {
    if v.is_finite() && v > 0.0 {
        Ok(v)
    } else {
        Err(SlicerError::Profile(format!(
            "invalid max_velocity {v} from {source}"
        )))
    }
}

pub fn parse_moonraker_json(text: &str) -> Result<KlipperLimits, SlicerError> {
    let root = json::parse(text)?;
    let status = root
        .get("result")
        .and_then(|r| r.get("status"))
        .ok_or_else(|| {
            SlicerError::Parse("Moonraker response missing result.status".into())
        })?;
    let toolhead = status.get("toolhead");
    let printer_cfg = status
        .get("configfile")
        .and_then(|c| c.get("settings"))
        .and_then(|s| s.get("printer"));

    let max_velocity = toolhead
        .and_then(|t| t.get("max_velocity"))
        .and_then(|v| v.as_f64())
        .or_else(|| {
            printer_cfg
                .and_then(|p| p.get("max_velocity"))
                .and_then(|v| v.as_f64())
        })
        .ok_or_else(|| {
            SlicerError::Parse(
                "Moonraker response missing toolhead.max_velocity and configfile.settings.printer.max_velocity".into(),
            )
        })?;
    let max_velocity = validate_velocity(max_velocity, "Moonraker")?;

    let max_accel = toolhead
        .and_then(|t| t.get("max_accel"))
        .and_then(|v| v.as_f64())
        .or_else(|| {
            printer_cfg
                .and_then(|p| p.get("max_accel"))
                .and_then(|v| v.as_f64())
        })
        .filter(|v| v.is_finite() && *v > 0.0);

    Ok(KlipperLimits {
        max_velocity,
        max_accel,
    })
}

pub fn fetch_via_moonraker(url: &str, api_key: Option<&str>) -> Result<KlipperLimits, SlicerError> {
    let target = parse_http_url(url)?;
    let addr_str = if target.host.contains(':') {
        format!("[{}]:{}", target.host, target.port)
    } else {
        format!("{}:{}", target.host, target.port)
    };
    let addrs: Vec<_> = addr_str.to_socket_addrs()?.collect();
    let addr = addrs.first().ok_or_else(|| {
        SlicerError::Io(std::io::Error::new(
            std::io::ErrorKind::NotFound,
            format!("could not resolve Moonraker host '{}'", target.host),
        ))
    })?;
    let mut stream = TcpStream::connect_timeout(addr, CONNECT_TIMEOUT)?;
    stream.set_read_timeout(Some(IO_TIMEOUT))?;
    stream.set_write_timeout(Some(IO_TIMEOUT))?;

    let path = format!("{}{}", target.base_path, QUERY_SUFFIX);
    let host_header = if target.host.contains(':') {
        format!("[{}]:{}", target.host, target.port)
    } else {
        format!("{}:{}", target.host, target.port)
    };
    let api_key_header = match api_key.map(str::trim).filter(|k| !k.is_empty()) {
        Some(key) => {
            if key.contains('\r') || key.contains('\n') {
                return Err(SlicerError::Profile(
                    "invalid Moonraker API key: must not contain newlines".into(),
                ));
            }
            format!("X-Api-Key: {key}\r\n")
        }
        None => String::new(),
    };
    let req = format!(
        "GET {path} HTTP/1.1\r\nHost: {host_header}\r\n{api_key_header}Connection: close\r\nAccept: application/json\r\n\r\n"
    );
    stream.write_all(req.as_bytes())?;
    stream.flush()?;

    let mut raw = Vec::new();
    stream.read_to_end(&mut raw)?;
    let body = parse_http_response(&raw)?;
    parse_moonraker_json(&body)
}

fn strip_inline_comment(s: &str) -> &str {
    s.split(['#', ';']).next().unwrap_or(s).trim()
}

pub fn parse_printer_cfg(text: &str) -> Result<KlipperLimits, SlicerError> {
    let mut in_printer = false;
    let mut max_velocity: Option<f64> = None;
    let mut max_accel: Option<f64> = None;

    for raw_line in text.lines() {
        let line = raw_line.trim();
        if line.is_empty() || line.starts_with('#') || line.starts_with(';') {
            continue;
        }
        if line.starts_with('[') && line.ends_with(']') {
            let section = line[1..line.len() - 1].trim();
            in_printer = section.eq_ignore_ascii_case("printer");
            continue;
        }
        if !in_printer {
            continue;
        }
        let kv = line
            .split_once(':')
            .or_else(|| line.split_once('='));
        if let Some((key, val)) = kv {
            let key = key.trim();
            let val = strip_inline_comment(val);
            if key.eq_ignore_ascii_case("max_velocity") {
                let parsed = val.parse::<f64>().map_err(|_| {
                    SlicerError::Parse(format!("invalid max_velocity '{val}' in printer.cfg"))
                })?;
                max_velocity = Some(parsed);
            } else if key.eq_ignore_ascii_case("max_accel") {
                if let Ok(parsed) = val.parse::<f64>() {
                    if parsed.is_finite() && parsed > 0.0 {
                        max_accel = Some(parsed);
                    }
                }
            }
        }
    }

    let max_velocity = max_velocity.ok_or_else(|| {
        SlicerError::Parse("printer.cfg missing [printer] max_velocity".into())
    })?;
    let max_velocity = validate_velocity(max_velocity, "printer.cfg")?;
    Ok(KlipperLimits {
        max_velocity,
        max_accel,
    })
}

pub fn fetch_via_ssh(target: &str) -> Result<KlipperLimits, SlicerError> {
    let target = target.trim();
    if target.is_empty() {
        return Err(SlicerError::Profile("empty --klipper-ssh target".into()));
    }
    let remote_cmd = concat!(
        "for f in \"$HOME/printer_data/config/printer.cfg\" ",
        "\"$HOME/klipper_config/printer.cfg\" ",
        "\"$HOME/printer.cfg\"; do ",
        "if [ -f \"$f\" ]; then cat \"$f\"; exit 0; fi; ",
        "done; ",
        "echo 'printer.cfg not found' >&2; exit 1"
    );
    let output = Command::new("ssh")
        .args(["-o", "BatchMode=yes", "-o", "ConnectTimeout=5", target, remote_cmd])
        .output()
        .map_err(|e| SlicerError::Io(std::io::Error::new(e.kind(), format!("ssh failed: {e}"))))?;
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        let msg = stderr.trim();
        return Err(SlicerError::Io(std::io::Error::new(
            std::io::ErrorKind::Other,
            if msg.is_empty() {
                format!("ssh exited with {}", output.status)
            } else {
                format!("ssh failed: {msg}")
            },
        )));
    }
    let cfg = String::from_utf8_lossy(&output.stdout);
    parse_printer_cfg(&cfg)
}

/// Cap every profile speed at `max_velocity` (mm/s).
/// Returns `(field_name, old_value, new_value)` for fields that were reduced.
pub fn clamp_profile_speeds(
    profile: &mut Profile,
    max_velocity: f64,
) -> Vec<(&'static str, f64, f64)> {
    let mut clamped = Vec::new();
    let fields: [(&'static str, &mut f64); 9] = [
        ("speed_outer_wall", &mut profile.speed_outer_wall),
        ("speed_inner_wall", &mut profile.speed_inner_wall),
        ("speed_infill", &mut profile.speed_infill),
        ("speed_top", &mut profile.speed_top),
        ("speed_travel", &mut profile.speed_travel),
        ("speed_first_layer", &mut profile.speed_first_layer),
        ("speed_bridge", &mut profile.speed_bridge),
        ("speed_support", &mut profile.speed_support),
        ("speed_ironing", &mut profile.speed_ironing),
    ];
    for (name, field) in fields {
        if *field > max_velocity {
            clamped.push((name, *field, max_velocity));
            *field = max_velocity;
        }
    }
    clamped
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;
    use std::thread;

    #[test]
    fn parse_urls_handles_defaults_ports_and_paths() {
        assert_eq!(
            parse_http_url("http://printer.local").unwrap(),
            HttpTarget {
                host: "printer.local".into(),
                port: 7125,
                base_path: "".into(),
            }
        );
        assert_eq!(
            parse_http_url("http://192.168.1.50:8080/moonraker/").unwrap(),
            HttpTarget {
                host: "192.168.1.50".into(),
                port: 8080,
                base_path: "/moonraker".into(),
            }
        );
        assert_eq!(
            parse_http_url("printer.local").unwrap().port,
            DEFAULT_MOONRAKER_PORT
        );
        assert!(parse_http_url("https://printer.local").is_err());
        assert!(parse_http_url("http://").is_err());
    }

    #[test]
    fn parse_moonraker_toolhead_and_fallback() {
        let direct = r#"{"result":{"status":{"toolhead":{"max_velocity":300.0,"max_accel":4000.0}}}}"#;
        assert_eq!(
            parse_moonraker_json(direct).unwrap(),
            KlipperLimits {
                max_velocity: 300.0,
                max_accel: Some(4000.0),
            }
        );
        let fallback = r#"{"result":{"status":{"configfile":{"settings":{"printer":{"max_velocity":250,"max_accel":3000}}}}}}"#;
        assert_eq!(
            parse_moonraker_json(fallback).unwrap(),
            KlipperLimits {
                max_velocity: 250.0,
                max_accel: Some(3000.0),
            }
        );
        assert!(parse_moonraker_json(r#"{"result":{"status":{}}}"#).is_err());
    }

    #[test]
    fn parse_printer_cfg_reads_only_printer_section() {
        let cfg = "
[stepper_x]
max_velocity: 999

[printer]
kinematics: cartesian
# comment line
max_velocity: 250 # inline comment
max_accel = 3500; semicolon comment

[extruder]
max_velocity: 50
";
        assert_eq!(
            parse_printer_cfg(cfg).unwrap(),
            KlipperLimits {
                max_velocity: 250.0,
                max_accel: Some(3500.0),
            }
        );
        assert!(parse_printer_cfg("[stepper_x]\nstep_pin: PC2\n").is_err());
    }

    #[test]
    fn decode_chunked_http_response() {
        let body = r#"{"result":{"status":{"toolhead":{"max_velocity":200}}}}"#;
        let raw = format!(
            "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n{:x}\r\n{}\r\n0\r\n\r\n",
            body.len(),
            body
        );
        let decoded = parse_http_response(raw.as_bytes()).unwrap();
        assert_eq!(decoded, body);
    }

    #[test]
    fn fetch_via_moonraker_roundtrip_mock_server() {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind mock server");
        let port = listener.local_addr().unwrap().port();
        let handle = thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut buf = [0u8; 1024];
            let n = stream.read(&mut buf).unwrap();
            let req = String::from_utf8_lossy(&buf[..n]);
            assert!(req.starts_with("GET /printer/objects/query?"));
            assert!(
                req.contains("X-Api-Key: test-secret\r\n"),
                "missing X-Api-Key header in request: {req}"
            );
            let body = r#"{"result":{"status":{"toolhead":{"max_velocity":180.0,"max_accel":2500.0}}}}"#;
            let resp = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{}",
                body.len(),
                body
            );
            stream.write_all(resp.as_bytes()).unwrap();
        });
        let limits =
            fetch_via_moonraker(&format!("http://127.0.0.1:{port}"), Some("test-secret")).unwrap();
        handle.join().unwrap();
        assert_eq!(
            limits,
            KlipperLimits {
                max_velocity: 180.0,
                max_accel: Some(2500.0),
            }
        );
    }

    #[test]
    fn clamp_profile_speeds_caps_only_above_limit() {
        let mut p = Profile::default(); // travel=150, infill=80, outer=40
        let clamped = clamp_profile_speeds(&mut p, 70.0);
        assert_eq!(p.speed_travel, 70.0);
        assert_eq!(p.speed_infill, 70.0);
        assert_eq!(p.speed_outer_wall, 40.0);
        assert_eq!(clamped.len(), 2);
        assert_eq!(clamped[0].0, "speed_infill");
        assert_eq!(clamped[1].0, "speed_travel");
    }
}
