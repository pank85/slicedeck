//! Minimal read-only ZIP reader (stored + deflate) for 3MF packages. Std-only.

use crate::error::{Result, SlicerError};

pub fn read_entry(data: &[u8], want: &str) -> Result<Vec<u8>> {
    let entries = list_entries(data)?;
    for (name, method, csize, usize_, off) in entries {
        if name == want {
            let raw = data
                .get(off..off + csize)
                .ok_or_else(|| SlicerError::Parse("zip entry out of bounds".into()))?;
            return match method {
                0 => Ok(raw.to_vec()),
                8 => inflate(raw, usize_),
                _ => Err(SlicerError::Unsupported(format!(
                    "zip compression method {method}"
                ))),
            };
        }
    }
    Err(SlicerError::Parse(format!("'{want}' not found in archive")))
}

pub fn list_names(data: &[u8]) -> Result<Vec<String>> {
    Ok(list_entries(data)?.into_iter().map(|e| e.0).collect())
}

/// (name, method, compressed size, uncompressed size, data offset)
/// Reads the ZIP Central Directory first (handles bit-3 streaming zips written by
/// Bambu / Orca / MakerWorld where local headers have csize=0), falling back to
/// walking local `PK\x03\x04` headers for minimal zips without an EOCD record.
fn list_entries(data: &[u8]) -> Result<Vec<(String, u16, usize, usize, usize)>> {
    if let Some(entries) = list_entries_central_dir(data) {
        if !entries.is_empty() {
            return Ok(entries);
        }
    }
    let mut out = Vec::new();
    let mut i = 0usize;
    while i + 30 <= data.len() {
        if &data[i..i + 4] != b"PK\x03\x04" {
            break;
        }
        let method = u16::from_le_bytes([data[i + 8], data[i + 9]]);
        let csize = u32::from_le_bytes([data[i + 18], data[i + 19], data[i + 20], data[i + 21]]) as usize;
        let usize_ = u32::from_le_bytes([data[i + 22], data[i + 23], data[i + 24], data[i + 25]]) as usize;
        let nlen = u16::from_le_bytes([data[i + 26], data[i + 27]]) as usize;
        let elen = u16::from_le_bytes([data[i + 28], data[i + 29]]) as usize;
        let name = String::from_utf8_lossy(&data[i + 30..i + 30 + nlen]).to_string();
        let off = i + 30 + nlen + elen;
        out.push((name, method, csize, usize_, off));
        i = off + csize;
        if i + 4 <= data.len() && &data[i..i + 4] == b"PK\x07\x08" {
            i += 16;
        }
    }
    if out.is_empty() {
        return Err(SlicerError::Parse("not a zip archive".into()));
    }
    Ok(out)
}

fn list_entries_central_dir(data: &[u8]) -> Option<Vec<(String, u16, usize, usize, usize)>> {
    if data.len() < 22 {
        return None;
    }
    // Search backwards for End of Central Directory (PK\x05\x06) within max comment range.
    let min_pos = data.len().saturating_sub(22 + 65535);
    let mut eocd = None;
    let mut p = data.len() - 22;
    loop {
        if &data[p..p + 4] == b"PK\x05\x06" {
            eocd = Some(p);
            break;
        }
        if p == min_pos {
            break;
        }
        p -= 1;
    }
    let eocd = eocd?;
    let total = u16::from_le_bytes([data[eocd + 10], data[eocd + 11]]) as usize;
    let cd_size = u32::from_le_bytes([
        data[eocd + 12],
        data[eocd + 13],
        data[eocd + 14],
        data[eocd + 15],
    ]) as usize;
    let cd_off = u32::from_le_bytes([
        data[eocd + 16],
        data[eocd + 17],
        data[eocd + 18],
        data[eocd + 19],
    ]) as usize;
    let cd_end = cd_off.checked_add(cd_size)?;
    if cd_end > data.len() {
        return None;
    }
    let mut out = Vec::with_capacity(total);
    let mut i = cd_off;
    while i + 46 <= cd_end && &data[i..i + 4] == b"PK\x01\x02" {
        let method = u16::from_le_bytes([data[i + 10], data[i + 11]]);
        let csize = u32::from_le_bytes([
            data[i + 20],
            data[i + 21],
            data[i + 22],
            data[i + 23],
        ]) as usize;
        let usize_ = u32::from_le_bytes([
            data[i + 24],
            data[i + 25],
            data[i + 26],
            data[i + 27],
        ]) as usize;
        let nlen = u16::from_le_bytes([data[i + 28], data[i + 29]]) as usize;
        let elen = u16::from_le_bytes([data[i + 30], data[i + 31]]) as usize;
        let clen = u16::from_le_bytes([data[i + 32], data[i + 33]]) as usize;
        let lho = u32::from_le_bytes([
            data[i + 42],
            data[i + 43],
            data[i + 44],
            data[i + 45],
        ]) as usize;
        let name_end = i + 46 + nlen;
        if name_end > cd_end || lho + 30 > data.len() || &data[lho..lho + 4] != b"PK\x03\x04" {
            return None;
        }
        let name = String::from_utf8_lossy(&data[i + 46..name_end]).to_string();
        let l_nlen = u16::from_le_bytes([data[lho + 26], data[lho + 27]]) as usize;
        let l_elen = u16::from_le_bytes([data[lho + 28], data[lho + 29]]) as usize;
        let data_off = lho + 30 + l_nlen + l_elen;
        if data_off.checked_add(csize).map_or(true, |end| end > data.len()) {
            return None;
        }
        out.push((name, method, csize, usize_, data_off));
        i = name_end + elen + clen;
    }
    Some(out)
}

// ---- DEFLATE (RFC 1951) ----

struct Bits<'a> {
    data: &'a [u8],
    pos: usize,
    bitbuf: u32,
    bitcnt: u32,
}

impl<'a> Bits<'a> {
    fn new(data: &'a [u8]) -> Self {
        Self { data, pos: 0, bitbuf: 0, bitcnt: 0 }
    }
    fn bits(&mut self, n: u32) -> Result<u32> {
        while self.bitcnt < n {
            let byte = *self
                .data
                .get(self.pos)
                .ok_or_else(|| SlicerError::Parse("deflate stream truncated".into()))?;
            self.pos += 1;
            self.bitbuf |= (byte as u32) << self.bitcnt;
            self.bitcnt += 8;
        }
        let v = self.bitbuf & ((1u32 << n) - 1);
        self.bitbuf >>= n;
        self.bitcnt -= n;
        Ok(v)
    }
}

#[derive(Clone)]
struct Huffman {
    // canonical codes: counts per length, then symbols sorted
    counts: [u16; 16],
    symbols: Vec<u16>,
}

impl Huffman {
    fn from_lengths(lengths: &[u8]) -> Huffman {
        let mut counts = [0u16; 16];
        for &l in lengths {
            counts[l as usize] += 1;
        }
        counts[0] = 0;
        let mut offs = [0u16; 16];
        for i in 1..16 {
            offs[i] = offs[i - 1] + counts[i - 1];
        }
        let mut symbols = vec![0u16; lengths.iter().filter(|&&l| l > 0).count()];
        for (sym, &l) in lengths.iter().enumerate() {
            if l > 0 {
                symbols[offs[l as usize] as usize] = sym as u16;
                offs[l as usize] += 1;
            }
        }
        Huffman { counts, symbols }
    }
    fn decode(&self, bits: &mut Bits) -> Result<u16> {
        let mut code: i32 = 0;
        let mut first: i32 = 0;
        let mut index: i32 = 0;
        for len in 1..16 {
            code |= bits.bits(1)? as i32;
            let count = self.counts[len] as i32;
            if code - count < first {
                return Ok(self.symbols[(index + (code - first)) as usize]);
            }
            index += count;
            first = (first + count) << 1;
            code <<= 1;
        }
        Err(SlicerError::Parse("bad huffman code".into()))
    }
}

fn inflate(data: &[u8], expected: usize) -> Result<Vec<u8>> {
    let mut bits = Bits::new(data);
    let mut out: Vec<u8> = Vec::with_capacity(expected);
    loop {
        let bfinal = bits.bits(1)?;
        let btype = bits.bits(2)?;
        match btype {
            0 => {
                bits.bitcnt = 0;
                bits.bitbuf = 0;
                if bits.pos + 4 > data.len() {
                    return Err(SlicerError::Parse("bad stored block".into()));
                }
                let len = u16::from_le_bytes([data[bits.pos], data[bits.pos + 1]]) as usize;
                bits.pos += 4;
                out.extend_from_slice(
                    data.get(bits.pos..bits.pos + len)
                        .ok_or_else(|| SlicerError::Parse("stored block truncated".into()))?,
                );
                bits.pos += len;
            }
            1 => inflate_block(&mut bits, &mut out, &fixed_lit(), &fixed_dist())?,
            2 => {
                let (lit, dist) = read_dynamic(&mut bits)?;
                inflate_block(&mut bits, &mut out, &lit, &dist)?;
            }
            _ => return Err(SlicerError::Parse("bad deflate block type".into())),
        }
        if bfinal == 1 {
            break;
        }
    }
    Ok(out)
}

fn fixed_lit() -> Huffman {
    let mut lengths = [0u8; 288];
    for (i, l) in lengths.iter_mut().enumerate() {
        *l = match i {
            0..=143 => 8,
            144..=255 => 9,
            256..=279 => 7,
            _ => 8,
        };
    }
    Huffman::from_lengths(&lengths)
}

fn fixed_dist() -> Huffman {
    Huffman::from_lengths(&[5u8; 30])
}

const CLEN_ORDER: [usize; 19] = [16, 17, 18, 0, 8, 7, 9, 6, 10, 5, 11, 4, 12, 3, 13, 2, 14, 1, 15];

fn read_dynamic(bits: &mut Bits) -> Result<(Huffman, Huffman)> {
    let hlit = bits.bits(5)? as usize + 257;
    let hdist = bits.bits(5)? as usize + 1;
    let hclen = bits.bits(4)? as usize + 4;
    let mut clen = [0u8; 19];
    for k in 0..hclen {
        clen[CLEN_ORDER[k]] = bits.bits(3)? as u8;
    }
    let ch = Huffman::from_lengths(&clen);
    let total = hlit + hdist;
    let mut lengths = vec![0u8; total];
    let mut i = 0;
    while i < total {
        let sym = ch.decode(bits)?;
        match sym {
            0..=15 => {
                lengths[i] = sym as u8;
                i += 1;
            }
            16 => {
                if i == 0 {
                    return Err(SlicerError::Parse("repeat with no previous length".into()));
                }
                let prev = lengths[i - 1];
                let rep = 3 + bits.bits(2)? as usize;
                for _ in 0..rep {
                    if i < total {
                        lengths[i] = prev;
                        i += 1;
                    }
                }
            }
            17 => {
                let rep = 3 + bits.bits(3)? as usize;
                i += rep;
            }
            18 => {
                let rep = 11 + bits.bits(7)? as usize;
                i += rep;
            }
            _ => return Err(SlicerError::Parse("bad length symbol".into())),
        }
    }
    if i > total {
        return Err(SlicerError::Parse("code lengths overrun".into()));
    }
    let lit = Huffman::from_lengths(&lengths[..hlit]);
    let dist = Huffman::from_lengths(&lengths[hlit..]);
    Ok((lit, dist))
}

const LENGTH_BASE: [usize; 29] = [
    3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 15, 17, 19, 23, 27, 31, 35, 43, 51, 59, 67, 83, 99, 115, 131,
    163, 195, 227, 258,
];
const LENGTH_EXTRA: [u32; 29] = [
    0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 4, 5, 5, 5, 5, 0,
];
const DIST_BASE: [usize; 30] = [
    1, 2, 3, 4, 5, 7, 9, 13, 17, 25, 33, 49, 65, 97, 129, 193, 257, 385, 513, 769, 1025, 1537,
    2049, 3073, 4097, 6145, 8193, 12289, 16385, 24577,
];
const DIST_EXTRA: [u32; 30] = [
    0, 0, 0, 0, 1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6, 7, 7, 8, 8, 9, 9, 10, 10, 11, 11, 12, 12, 13,
    13,
];

fn inflate_block(bits: &mut Bits, out: &mut Vec<u8>, lit: &Huffman, dist: &Huffman) -> Result<()> {
    loop {
        let sym = lit.decode(bits)?;
        match sym {
            0..=255 => out.push(sym as u8),
            256 => return Ok(()),
            257..=285 => {
                let li = (sym - 257) as usize;
                if li >= LENGTH_BASE.len() {
                    return Err(SlicerError::Parse("bad length symbol".into()));
                }
                let len = LENGTH_BASE[li] + bits.bits(LENGTH_EXTRA[li])? as usize;
                let dsym = dist.decode(bits)? as usize;
                if dsym >= DIST_BASE.len() {
                    return Err(SlicerError::Parse("bad distance symbol".into()));
                }
                let d = DIST_BASE[dsym] + bits.bits(DIST_EXTRA[dsym])? as usize;
                if d > out.len() {
                    return Err(SlicerError::Parse("distance too far back".into()));
                }
                let start = out.len() - d;
                for k in 0..len {
                    let byte = out[start + k];
                    out.push(byte);
                }
            }
            _ => return Err(SlicerError::Parse("bad literal/length symbol".into())),
        }
    }
}
