use std::fmt;

#[derive(Debug)]
pub enum SlicerError {
    Io(std::io::Error),
    Parse(String),
    Geometry(String),
    Profile(String),
    Unsupported(String),
}

impl fmt::Display for SlicerError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            SlicerError::Io(e) => write!(f, "io: {e}"),
            SlicerError::Parse(m) => write!(f, "parse: {m}"),
            SlicerError::Geometry(m) => write!(f, "geometry: {m}"),
            SlicerError::Profile(m) => write!(f, "profile: {m}"),
            SlicerError::Unsupported(m) => write!(f, "unsupported: {m}"),
        }
    }
}

impl std::error::Error for SlicerError {}

impl From<std::io::Error> for SlicerError {
    fn from(e: std::io::Error) -> Self {
        SlicerError::Io(e)
    }
}

pub type Result<T> = std::result::Result<T, SlicerError>;
