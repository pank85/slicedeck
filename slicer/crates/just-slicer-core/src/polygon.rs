use crate::math::Vec2;

#[derive(Debug, Clone)]
pub struct Poly {
    pub pts: Vec<Vec2>,
}

#[derive(Debug, Clone)]
pub struct Region {
    pub outer: Poly,
    pub holes: Vec<Poly>,
}

impl Poly {
    pub fn signed_area(&self) -> f64 {
        let mut a = 0.0;
        let n = self.pts.len();
        for i in 0..n {
            let p = self.pts[i];
            let q = self.pts[(i + 1) % n];
            a += p.x * q.y - q.x * p.y;
        }
        a / 2.0
    }
    pub fn area(&self) -> f64 {
        self.signed_area().abs()
    }
    pub fn is_ccw(&self) -> bool {
        self.signed_area() > 0.0
    }
    pub fn reversed(&self) -> Poly {
        Poly { pts: self.pts.iter().rev().copied().collect() }
    }
    pub fn ensure_ccw(&self) -> Poly {
        if self.is_ccw() {
            self.clone()
        } else {
            self.reversed()
        }
    }
    pub fn ensure_cw(&self) -> Poly {
        if self.is_ccw() {
            self.reversed()
        } else {
            self.clone()
        }
    }
    pub fn contains(&self, p: Vec2) -> bool {
        // ray casting to +X
        let mut inside = false;
        let n = self.pts.len();
        if n < 3 {
            return false;
        }
        let mut j = n - 1;
        for i in 0..n {
            let a = self.pts[i];
            let b = self.pts[j];
            if (a.y > p.y) != (b.y > p.y) {
                let x = (b.x - a.x) * (p.y - a.y) / (b.y - a.y) + a.x;
                if p.x < x {
                    inside = !inside;
                }
            }
            j = i;
        }
        inside
    }
    pub fn bbox(&self) -> (Vec2, Vec2) {
        let mut min = Vec2::new(f64::INFINITY, f64::INFINITY);
        let mut max = Vec2::new(f64::NEG_INFINITY, f64::NEG_INFINITY);
        for p in &self.pts {
            min.x = min.x.min(p.x);
            min.y = min.y.min(p.y);
            max.x = max.x.max(p.x);
            max.y = max.y.max(p.y);
        }
        (min, max)
    }
    pub fn perimeter(&self) -> f64 {
        let n = self.pts.len();
        let mut s = 0.0;
        for i in 0..n {
            s += self.pts[i].dist(self.pts[(i + 1) % n]);
        }
        s
    }
}

impl Region {
    pub fn area(&self) -> f64 {
        let mut a = self.outer.area();
        for h in &self.holes {
            a -= h.area();
        }
        a.max(0.0)
    }
    pub fn contains(&self, p: Vec2) -> bool {
        if !self.outer.contains(p) {
            return false;
        }
        !self.holes.iter().any(|h| h.contains(p))
    }
}

fn point_segment_dist(p: Vec2, a: Vec2, b: Vec2) -> f64 {
    let ab = b - a;
    let len2 = ab.dot(ab);
    if len2 < 1e-18 {
        return p.dist(a);
    }
    let t = ((p - a).dot(ab) / len2).clamp(0.0, 1.0);
    p.dist(a + ab * t)
}

/// Remove near-duplicate and near-collinear points (deviation < `eps` mm).
/// Dense mesh contours carry a vertex per triangle edge; without this the
/// toolpaths keep every micro-segment and G-code size explodes.
pub fn simplify(poly: &Poly, eps: f64) -> Poly {
    let mut pts: Vec<Vec2> = Vec::with_capacity(poly.pts.len());
    for p in &poly.pts {
        if pts.last().map(|q: &Vec2| q.dist(*p) > eps * 0.5).unwrap_or(true) {
            pts.push(*p);
        }
    }
    if pts.len() > 1 && pts.first().unwrap().dist(*pts.last().unwrap()) <= eps * 0.5 {
        pts.pop();
    }
    // iterative collinear removal (closed polygon)
    let mut changed = true;
    while changed && pts.len() > 3 {
        changed = false;
        let n = pts.len();
        let mut keep: Vec<Vec2> = Vec::with_capacity(n);
        for i in 0..n {
            let prev = pts[(i + n - 1) % n];
            let cur = pts[i];
            let next = pts[(i + 1) % n];
            if point_segment_dist(cur, prev, next) < eps {
                changed = true; // drop cur
            } else {
                keep.push(cur);
            }
        }
        if keep.len() >= 3 {
            pts = keep;
        } else {
            break;
        }
    }
    Poly { pts }
}

/// Group flat polygons into regions by containment depth (even = outer, odd = hole).
/// Polygons under 0.05 mm^2 are sub-nozzle slivers (mesh noise, floating crumbs);
/// Orca discards them too, so they never become regions.
pub fn classify(polys: Vec<Poly>) -> Vec<Region> {
    let mut items: Vec<(Poly, usize, f64)> = polys
        .into_iter()
        .filter(|p| p.pts.len() >= 3 && p.area() > 0.05)
        .map(|p| {
            let probe = p.pts[0];
            (p, 0usize, probe.x)
        })
        .collect();
    // depth = number of other polygons containing this polygon's first vertex
    let snapshot: Vec<Poly> = items.iter().map(|(p, _, _)| p.clone()).collect();
    for i in 0..items.len() {
        let probe = snapshot[i].pts[0];
        let mut depth = 0;
        for (j, other) in snapshot.iter().enumerate() {
            if i != j && other.contains(probe) {
                depth += 1;
            }
        }
        items[i].1 = depth;
        items[i].2 = snapshot[i].area();
    }
    let mut regions: Vec<Region> = Vec::new();
    let mut outers: Vec<(usize, Poly)> = Vec::new();
    for (i, (p, depth, _)) in items.iter().enumerate() {
        if depth % 2 == 0 {
            outers.push((i, p.ensure_ccw()));
        }
    }
    for (_, outer) in &outers {
        regions.push(Region { outer: outer.clone(), holes: Vec::new() });
    }
    for (i, (p, depth, _)) in items.iter().enumerate() {
        if depth % 2 == 1 {
            // hole belongs to the smallest outer containing it
            let probe = p.pts[0];
            let mut best: Option<usize> = None;
            let mut best_area = f64::INFINITY;
            for (ri, r) in regions.iter().enumerate() {
                if r.outer.contains(probe) && r.outer.area() < best_area {
                    best = Some(ri);
                    best_area = r.outer.area();
                }
            }
            if let Some(ri) = best {
                regions[ri].holes.push(p.ensure_cw());
            }
        }
    }
    regions
}

/// Offset a polygon by `dist` (positive = expand, negative = shrink), miter joins
/// clamped to 3x the offset. Returns None when the offset collapses.
pub fn offset_poly(poly: &Poly, dist: f64) -> Option<Poly> {
    let pts = &poly.pts;
    let n = pts.len();
    if n < 3 || dist.abs() < 1e-12 {
        return Some(poly.clone());
    }
    let ccw = poly.is_ccw();
    // For CCW, interior is left of travel; expanding moves right (-left normal).
    let sign = if ccw { -1.0 } else { 1.0 };
    let d = dist * sign;
    let mut out: Vec<Vec2> = Vec::with_capacity(n);
    for i in 0..n {
        let prev = pts[(i + n - 1) % n];
        let cur = pts[i];
        let next = pts[(i + 1) % n];
        let e1 = (cur - prev).norm();
        let e2 = (next - cur).norm();
        // left normals
        let n1 = Vec2::new(-e1.y, e1.x);
        let n2 = Vec2::new(-e2.y, e2.x);
        let a1 = prev + n1 * d;
        let b1 = cur + n1 * d;
        let a2 = cur + n2 * d;
        let b2 = next + n2 * d;
        let p = line_intersect(a1, b1, a2, b2).unwrap_or(a2);
        // miter clamp: keep the point near the vertex
        let max_off = dist.abs() * 3.0 + 1e-9;
        let p = if p.dist(cur) > max_off + dist.abs() {
            cur + (n1 + n2).norm() * d * 1.41421356
        } else {
            p
        };
        out.push(p);
    }
    // drop near-duplicate points
    let mut clean: Vec<Vec2> = Vec::new();
    for p in out {
        if clean.last().map(|q: &Vec2| q.dist(p) > 1e-6).unwrap_or(true) {
            clean.push(p);
        }
    }
    if clean.len() > 1 && clean.first().unwrap().dist(*clean.last().unwrap()) < 1e-6 {
        clean.pop();
    }
    if clean.len() < 3 {
        return None;
    }
    let result = Poly { pts: clean };
    if result.area() < 1e-9 {
        return None;
    }
    // a shrink that grew (or flipped) means we collapsed through the shape
    if dist < 0.0 && result.area() > poly.area() * 1.05 {
        return None;
    }
    if (dist < 0.0) == ccw && result.is_ccw() != ccw && result.area() > 1e-6 {
        // winding flipped only on collapse of tiny features; keep geometry anyway
    }
    Some(result)
}

fn line_intersect(a: Vec2, b: Vec2, c: Vec2, d: Vec2) -> Option<Vec2> {
    let r = b - a;
    let s = d - c;
    let denom = r.cross(s);
    if denom.abs() < 1e-14 {
        return None;
    }
    let t = (c - a).cross(s) / denom;
    Some(a + r * t)
}

/// Intersect an infinite line (origin + t*dir) with every region edge; returns
/// sorted inside intervals as segment endpoint pairs (even-odd across outers+holes).
pub fn clip_line(regions: &[Region], origin: Vec2, dir: Vec2) -> Vec<(Vec2, Vec2)> {
    let mut ts: Vec<f64> = Vec::new();
    let ndir = dir.norm();
    let mut each_edge = |a: Vec2, b: Vec2| {
        let e = b - a;
        let denom = ndir.cross(e);
        if denom.abs() < 1e-14 {
            return;
        }
        // origin + t*ndir = a + u*e  =>  t = (a-origin) x e / (ndir x e)
        let t = (a - origin).cross(e) / denom;
        let u = (a - origin).cross(ndir) / denom;
        if (0.0..=1.0).contains(&u) {
            ts.push(t);
        }
    };
    for r in regions {
        let n = r.outer.pts.len();
        for i in 0..n {
            each_edge(r.outer.pts[i], r.outer.pts[(i + 1) % n]);
        }
        for h in &r.holes {
            let n = h.pts.len();
            for i in 0..n {
                each_edge(h.pts[i], h.pts[(i + 1) % n]);
            }
        }
    }
    ts.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    ts.dedup_by(|a, b| (*a - *b).abs() < 1e-9);
    let mut segs = Vec::new();
    for pair in ts.chunks_exact(2) {
        let a = origin + ndir * pair[0];
        let b = origin + ndir * pair[1];
        if a.dist(b) > 1e-7 {
            segs.push((a, b));
        }
    }
    segs
}

pub fn point_in_regions(regions: &[Region], p: Vec2) -> bool {
    regions.iter().any(|r| r.contains(p))
}

/// Distance from `p` to the nearest region boundary (0 when inside a region).
pub fn distance_to_regions(regions: &[Region], p: Vec2) -> f64 {
    if point_in_regions(regions, p) {
        return 0.0;
    }
    let mut best = f64::INFINITY;
    for r in regions {
        for poly in std::iter::once(&r.outer).chain(r.holes.iter()) {
            let n = poly.pts.len();
            for i in 0..n {
                let d = point_segment_dist(p, poly.pts[i], poly.pts[(i + 1) % n]);
                if d < best {
                    best = d;
                }
            }
        }
    }
    best
}

/// True when the open segment `(a, b)` properly crosses or collinearly overlaps
/// segment `(c, d)` in the interior of `(a, b)` (ignoring endpoint touches at `a` or `b`).
pub fn segments_intersect_interior(a: Vec2, b: Vec2, c: Vec2, d: Vec2) -> bool {
    let min_ax = a.x.min(b.x);
    let max_ax = a.x.max(b.x);
    let min_cx = c.x.min(d.x);
    let max_cx = c.x.max(d.x);
    if max_ax < min_cx - 1e-3 || max_cx < min_ax - 1e-3 {
        return false;
    }
    let min_ay = a.y.min(b.y);
    let max_ay = a.y.max(b.y);
    let min_cy = c.y.min(d.y);
    let max_cy = c.y.max(d.y);
    if max_ay < min_cy - 1e-3 || max_cy < min_ay - 1e-3 {
        return false;
    }
    let r = b - a;
    let s = d - c;
    let r_len = r.len();
    let s_len = s.len();
    if r_len < 1e-9 || s_len < 1e-9 {
        return false;
    }
    let denom = r.cross(s);
    if denom.abs() <= 1e-12 * r_len * s_len {
        // Collinear / parallel: check perpendicular distance and 1D projection overlap.
        let dir = r / r_len;
        let perp_c = (c - a).cross(dir).abs();
        let perp_d = (d - a).cross(dir).abs();
        if perp_c > 1e-3 || perp_d > 1e-3 {
            return false;
        }
        let pc = (c - a).dot(dir);
        let pd = (d - a).dot(dir);
        let t0 = pc.min(pd);
        let t1 = pc.max(pd);
        let overlap_lo = t0.max(0.0);
        let overlap_hi = t1.min(r_len);
        return overlap_hi - overlap_lo > 1e-4;
    }
    let ca = c - a;
    let t = ca.cross(s) / denom;
    let u = ca.cross(r) / denom;
    t > 1e-4 && t < 1.0 - 1e-4 && u >= -1e-6 && u <= 1.0 + 1e-6
}

fn poly_edges_crossed(poly: &Poly, a: Vec2, b: Vec2) -> bool {
    let n = poly.pts.len();
    if n < 2 {
        return false;
    }
    let (min, max) = poly.bbox();
    if a.x.max(b.x) < min.x - 1e-6
        || a.x.min(b.x) > max.x + 1e-6
        || a.y.max(b.y) < min.y - 1e-6
        || a.y.min(b.y) > max.y + 1e-6
    {
        return false;
    }
    for i in 0..n {
        if segments_intersect_interior(a, b, poly.pts[i], poly.pts[(i + 1) % n]) {
            return true;
        }
    }
    false
}

/// True when the straight travel segment from `a` to `b` stays entirely inside
/// a single island region without crossing its outer perimeter or any hole.
pub fn segment_stays_inside_same_region(regions: &[Region], a: Vec2, b: Vec2) -> bool {
    let mid = (a + b) * 0.5;
    for r in regions {
        let (min, max) = r.outer.bbox();
        if a.x < min.x - 1e-3
            || a.x > max.x + 1e-3
            || a.y < min.y - 1e-3
            || a.y > max.y + 1e-3
            || b.x < min.x - 1e-3
            || b.x > max.x + 1e-3
            || b.y < min.y - 1e-3
            || b.y > max.y + 1e-3
        {
            continue;
        }
        if !r.contains(mid) || !r.contains(a) || !r.contains(b) {
            continue;
        }
        if poly_edges_crossed(&r.outer, a, b) {
            continue;
        }
        if r.holes.iter().any(|h| poly_edges_crossed(h, a, b)) {
            continue;
        }
        return true;
    }
    false
}

/// Rotate points by angle (radians).
pub fn rotate(p: Vec2, cos: f64, sin: f64) -> Vec2 {
    Vec2::new(p.x * cos - p.y * sin, p.x * sin + p.y * cos)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn segments_intersect_interior_collinear_off_center_overlap() {
        // Travel (0,0)->(10,0) over extruded (1,0)->(4,0): midpoint (5,0) is outside [1,4],
        // must still be detected as a collinear interior overlap.
        assert!(segments_intersect_interior(
            Vec2::new(0.0, 0.0),
            Vec2::new(10.0, 0.0),
            Vec2::new(1.0, 0.0),
            Vec2::new(4.0, 0.0),
        ));
        // Diagonal collinear off-center overlap.
        assert!(segments_intersect_interior(
            Vec2::new(0.0, 0.0),
            Vec2::new(10.0, 10.0),
            Vec2::new(1.0, 1.0),
            Vec2::new(3.0, 3.0),
        ));
        // Reversed segment direction and small perpendicular tolerance (<1e-3).
        assert!(segments_intersect_interior(
            Vec2::new(0.0, 0.0),
            Vec2::new(10.0, 0.0),
            Vec2::new(4.0, 0.0004),
            Vec2::new(1.0, 0.0004),
        ));
        // Travel starting along an extruded segment.
        assert!(segments_intersect_interior(
            Vec2::new(0.0, 0.0),
            Vec2::new(10.0, 0.0),
            Vec2::new(0.0, 0.0),
            Vec2::new(2.0, 0.0),
        ));
    }

    #[test]
    fn segments_intersect_interior_collinear_non_overlapping_and_parallel() {
        // Endpoint touch only at b=(5,0): must NOT count as interior overlap.
        assert!(!segments_intersect_interior(
            Vec2::new(0.0, 0.0),
            Vec2::new(5.0, 0.0),
            Vec2::new(5.0, 0.0),
            Vec2::new(10.0, 0.0),
        ));
        // Disjoint collinear segments.
        assert!(!segments_intersect_interior(
            Vec2::new(0.0, 0.0),
            Vec2::new(3.0, 0.0),
            Vec2::new(5.0, 0.0),
            Vec2::new(8.0, 0.0),
        ));
        // Parallel but separated beyond perpendicular tolerance (>1e-3).
        assert!(!segments_intersect_interior(
            Vec2::new(0.0, 0.0),
            Vec2::new(10.0, 0.0),
            Vec2::new(1.0, 0.01),
            Vec2::new(4.0, 0.01),
        ));
    }
}
