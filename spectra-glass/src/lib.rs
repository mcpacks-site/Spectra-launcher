//! Spectra Glass: a tiny, dependency-free renderer for the launcher's "liquid glass" look.
//!
//! The Python launcher owns the UI. It calls three C functions through ctypes:
//!   * `sg_scene`  draws the sunset backdrop (sky, stars, sun, skyline) into an RGBA buffer,
//!   * `sg_blur`   makes blurred copies of that backdrop (a soft one and a frosted one),
//!   * `sg_panel`  renders one rounded glass panel: the backdrop seen through it, blurred, bent
//!                 near the edges (with a little colour fringing), tinted, with edge light.
//!
//! Everything is plain RGBA8 (straight alpha). Every function checks its buffer sizes and returns
//! a negative code instead of panicking, so a bad call can never take the launcher down.

pub const ABI: u32 = 1;

const MAX_DIM: i32 = 8192;

// ---------------------------------------------------------------------------------------------
// small helpers
// ---------------------------------------------------------------------------------------------
#[inline]
fn clamp(v: f32, lo: f32, hi: f32) -> f32 {
    if v < lo {
        lo
    } else if v > hi {
        hi
    } else {
        v
    }
}

#[inline]
fn mix(a: f32, b: f32, t: f32) -> f32 {
    a + (b - a) * t
}

#[inline]
fn smooth(t: f32) -> f32 {
    let t = clamp(t, 0.0, 1.0);
    t * t * (3.0 - 2.0 * t)
}

#[inline]
fn to_u8(v: f32) -> u8 {
    clamp(v + 0.5, 0.0, 255.0) as u8
}

fn dims_ok(w: i32, h: i32) -> bool {
    w > 0 && h > 0 && w <= MAX_DIM && h <= MAX_DIM
}

/// xorshift32: a tiny deterministic generator, so the same skyline is drawn every time.
struct Rng(u32);
impl Rng {
    fn new(seed: u32) -> Self {
        Rng(if seed == 0 { 0x9e37_79b9 } else { seed })
    }
    fn next(&mut self) -> u32 {
        let mut x = self.0;
        x ^= x << 13;
        x ^= x >> 17;
        x ^= x << 5;
        self.0 = x;
        x
    }
    fn unit(&mut self) -> f32 {
        (self.next() >> 8) as f32 / 16_777_216.0
    }
    fn range(&mut self, lo: i32, hi: i32) -> i32 {
        lo + (self.next() % ((hi - lo + 1) as u32)) as i32
    }
}

// ---------------------------------------------------------------------------------------------
// scene
// ---------------------------------------------------------------------------------------------
#[repr(C)]
#[derive(Clone, Copy)]
pub struct SceneParams {
    pub abi: u32,
    pub w: i32,
    pub h: i32,
    pub nav_h: i32,
    pub hero_h: i32,
    pub seed: u32,
    pub n_stops: i32,
    pub stars: i32,
    /// up to 5 sky stops: position 0..1, then r, g, b (0..255)
    pub stops: [f32; 20],
    /// 4 sun halo colours then the sun core colour (r, g, b each)
    pub sun_cols: [f32; 15],
    pub mid_col: [f32; 3],
    pub front_col: [f32; 3],
    pub win_col: [f32; 3],
}

fn sky_at(p: &SceneParams, y: f32) -> [f32; 3] {
    let total = (p.nav_h + p.hero_h).max(1) as f32;
    let f = clamp(y / total, 0.0, 1.0);
    let n = p.n_stops.clamp(1, 5) as usize;
    let stop = |i: usize| (p.stops[i * 4], [p.stops[i * 4 + 1], p.stops[i * 4 + 2], p.stops[i * 4 + 3]]);
    for i in 0..n.saturating_sub(1) {
        let (a, ca) = stop(i);
        let (b, cb) = stop(i + 1);
        if f <= b {
            let t = if b > a { (f - a) / (b - a) } else { 0.0 };
            return [mix(ca[0], cb[0], t), mix(ca[1], cb[1], t), mix(ca[2], cb[2], t)];
        }
    }
    stop(n - 1).1
}

fn put(buf: &mut [u8], w: i32, h: i32, x: i32, y: i32, c: [f32; 3], a: f32) {
    if x < 0 || y < 0 || x >= w || y >= h || a <= 0.0 {
        return;
    }
    let i = ((y * w + x) * 4) as usize;
    let a = clamp(a, 0.0, 1.0);
    for k in 0..3 {
        buf[i + k] = to_u8(mix(buf[i + k] as f32, c[k], a));
    }
    buf[i + 3] = 255;
}

fn fill_rect(buf: &mut [u8], w: i32, h: i32, x0: i32, y0: i32, x1: i32, y1: i32, c: [f32; 3]) {
    for y in y0.max(0)..y1.min(h) {
        for x in x0.max(0)..x1.min(w) {
            put(buf, w, h, x, y, c, 1.0);
        }
    }
}

fn fill_circle(buf: &mut [u8], w: i32, h: i32, cx: f32, cy: f32, r: f32, c: [f32; 3]) {
    let (x0, x1) = ((cx - r - 1.0).floor() as i32, (cx + r + 1.0).ceil() as i32);
    let (y0, y1) = ((cy - r - 1.0).floor() as i32, (cy + r + 1.0).ceil() as i32);
    for y in y0.max(0)..=y1.min(h - 1) {
        for x in x0.max(0)..=x1.min(w - 1) {
            let d = ((x as f32 + 0.5 - cx).powi(2) + (y as f32 + 0.5 - cy).powi(2)).sqrt();
            put(buf, w, h, x, y, c, clamp(r - d + 0.5, 0.0, 1.0));
        }
    }
}

/// Draws the whole backdrop. `out` must hold exactly `w * h * 4` bytes.
pub fn render_scene(p: &SceneParams, out: &mut [u8]) {
    let (w, h) = (p.w, p.h);
    for y in 0..h {
        let c = sky_at(p, y as f32 + 0.5);
        for x in 0..w {
            let i = ((y * w + x) * 4) as usize;
            out[i] = to_u8(c[0]);
            out[i + 1] = to_u8(c[1]);
            out[i + 2] = to_u8(c[2]);
            out[i + 3] = 255;
        }
    }
    let total = (p.nav_h + p.hero_h) as f32;
    let mut rng = Rng::new(p.seed ^ 11);
    if p.stars != 0 {
        for _ in 0..90 {
            let (sx, sy, br) = (rng.unit(), rng.unit() * 0.7 * total, rng.unit());
            let s = if br < 0.7 { 1 } else { 2 };
            let sky = sky_at(p, sy);
            let k = 0.35 + 0.55 * br * (1.0 - sy / total);
            let c = [mix(sky[0], 255.0, k), mix(sky[1], 255.0, k), mix(sky[2], 255.0, k)];
            let x = (sx * w as f32) as i32;
            fill_rect(out, w, h, x, sy as i32, x + s, sy as i32 + s, c);
        }
    }
    // sun
    let (cx, cy) = (w as f32 * 0.74, total - 70.0);
    for (i, r) in [150.0f32, 120.0, 96.0, 78.0].iter().enumerate() {
        let c = [p.sun_cols[i * 3], p.sun_cols[i * 3 + 1], p.sun_cols[i * 3 + 2]];
        fill_circle(out, w, h, cx, cy, *r, c);
    }
    // skyline: a far layer and a near layer with lit windows
    let mut rng = Rng::new(p.seed ^ 5);
    let base = total as i32; // hero bottom in scene coordinates
    for (layer, (col, max_h, front)) in [(p.mid_col, 78, false), (p.front_col, 52, true)].iter().enumerate() {
        let _ = layer;
        let mut x = -rng.range(0, 30);
        while x < w {
            let bw = rng.range(22, 58);
            let bh = rng.range(14, *max_h);
            fill_rect(out, w, h, x, base - bh, x + bw, base + 2, *col);
            if *front && bh > 26 {
                let mut wy = base - bh + 8;
                while wy < base - 8 {
                    let mut wx = x + 6;
                    while wx < x + bw - 6 {
                        if rng.unit() < 0.22 {
                            fill_rect(out, w, h, wx, wy, wx + 3, wy + 4, p.win_col);
                        }
                        wx += 10;
                    }
                    wy += 12;
                }
            }
            x += bw + rng.range(0, 6);
        }
    }
}

// ---------------------------------------------------------------------------------------------
// blur
// ---------------------------------------------------------------------------------------------
/// One box-blur pass along rows. Edges are replicated.
fn box_h(src: &[f32], dst: &mut [f32], w: usize, h: usize, r: usize) {
    let win = (2 * r + 1) as f32;
    let last = w as isize - 1;
    for y in 0..h {
        let row = &src[y * w * 4..(y + 1) * w * 4];
        let out = &mut dst[y * w * 4..(y + 1) * w * 4];
        let px = |i: isize| -> usize { (i.clamp(0, last) as usize) * 4 };
        let mut sum = [0.0f32; 4];
        for k in -(r as isize)..=(r as isize) {
            let i = px(k);
            for c in 0..4 {
                sum[c] += row[i + c];
            }
        }
        for x in 0..w {
            for c in 0..4 {
                out[x * 4 + c] = sum[c] / win;
            }
            let (add, sub) = (px(x as isize + r as isize + 1), px(x as isize - r as isize));
            for c in 0..4 {
                sum[c] += row[add + c] - row[sub + c];
            }
        }
    }
}

/// One box-blur pass down columns, handled a whole row at a time so memory is read in order.
fn box_v(src: &[f32], dst: &mut [f32], w: usize, h: usize, r: usize) {
    let win = (2 * r + 1) as f32;
    let stride = w * 4;
    let last = h as isize - 1;
    let row = |y: isize| -> &[f32] {
        let y = y.clamp(0, last) as usize;
        &src[y * stride..(y + 1) * stride]
    };
    let mut sum = vec![0.0f32; stride];
    for k in -(r as isize)..=(r as isize) {
        for (s, v) in sum.iter_mut().zip(row(k)) {
            *s += *v;
        }
    }
    for y in 0..h {
        for (o, s) in dst[y * stride..(y + 1) * stride].iter_mut().zip(sum.iter()) {
            *o = *s / win;
        }
        let (add, sub) = (row(y as isize + r as isize + 1), row(y as isize - r as isize));
        for i in 0..stride {
            sum[i] += add[i] - sub[i];
        }
    }
}

/// Approximate gaussian blur: three box passes in each direction. Edges are replicated.
pub fn blur(src: &[u8], w: usize, h: usize, radius: usize, out: &mut [u8]) {
    let mut a: Vec<f32> = src.iter().map(|&v| v as f32).collect();
    if radius > 0 {
        let mut b = vec![0.0f32; a.len()];
        for _ in 0..3 {
            box_h(&a, &mut b, w, h, radius);
            box_v(&b, &mut a, w, h, radius);
        }
    }
    for (o, v) in out.iter_mut().zip(a.iter()) {
        *o = to_u8(*v);
    }
}

// ---------------------------------------------------------------------------------------------
// glass panel
// ---------------------------------------------------------------------------------------------
#[repr(C)]
#[derive(Clone, Copy)]
pub struct PanelParams {
    pub abi: u32,
    /// panel rectangle in scene coordinates
    pub x: i32,
    pub y: i32,
    pub w: i32,
    pub h: i32,
    pub radius: f32,
    /// how wide the bent edge band is, in pixels
    pub bezel: f32,
    /// how far the edge bends the view (pixels at the rim; negative bends inward)
    pub refract: f32,
    /// colour fringing at the rim, 0 .. 0.2
    pub chroma: f32,
    pub tint: [f32; 3],
    pub tint_a: f32,
    /// strength of the edge light, 0 .. 1.5
    pub rim: f32,
    /// soft sheen across the top, 0 .. 0.4
    pub gloss: f32,
    /// how much of the frosted (heavily blurred) copy is mixed in, 0 .. 1
    pub frost: f32,
}

struct Img<'a> {
    px: &'a [u8],
    w: i32,
    h: i32,
}

impl Img<'_> {
    fn at(&self, x: i32, y: i32) -> [f32; 3] {
        let x = x.clamp(0, self.w - 1);
        let y = y.clamp(0, self.h - 1);
        let i = ((y * self.w + x) * 4) as usize;
        [self.px[i] as f32, self.px[i + 1] as f32, self.px[i + 2] as f32]
    }

    /// Bilinear sample at a pixel-centre coordinate.
    fn sample(&self, x: f32, y: f32) -> [f32; 3] {
        let (fx, fy) = (x - 0.5, y - 0.5);
        let (x0, y0) = (fx.floor(), fy.floor());
        let (tx, ty) = (fx - x0, fy - y0);
        let (x0, y0) = (x0 as i32, y0 as i32);
        let (a, b, c, d) = (self.at(x0, y0), self.at(x0 + 1, y0), self.at(x0, y0 + 1), self.at(x0 + 1, y0 + 1));
        let mut o = [0.0; 3];
        for k in 0..3 {
            o[k] = mix(mix(a[k], b[k], tx), mix(c[k], d[k], tx), ty);
        }
        o
    }
}

/// Signed distance to a rounded rectangle centred on the origin (negative inside) and the outward normal.
fn rrect_sdf(px: f32, py: f32, hx: f32, hy: f32, r: f32) -> (f32, [f32; 2]) {
    let qx = px.abs() - (hx - r);
    let qy = py.abs() - (hy - r);
    let (ox, oy) = (qx.max(0.0), qy.max(0.0));
    let d = (ox * ox + oy * oy).sqrt() + qx.max(qy).min(0.0) - r;
    let (sx, sy) = (if px < 0.0 { -1.0 } else { 1.0 }, if py < 0.0 { -1.0 } else { 1.0 });
    let n = if ox > 0.0 || oy > 0.0 {
        let l = (ox * ox + oy * oy).sqrt().max(1e-6);
        [sx * ox / l, sy * oy / l]
    } else if qx > qy {
        [sx, 0.0]
    } else {
        [0.0, sy]
    };
    (d, n)
}

/// Renders one glass panel into `out` (`w * h * 4` bytes, straight alpha).
fn render_panel(p: &PanelParams, soft: &Img, frost: &Img, out: &mut [u8]) {
    let (w, h) = (p.w, p.h);
    let (hx, hy) = (w as f32 / 2.0, h as f32 / 2.0);
    let r = clamp(p.radius, 0.0, hx.min(hy));
    let bezel = p.bezel.max(1.0);
    let light = {
        let (lx, ly) = (-0.55f32, -0.83f32); // light from the top left
        let l = (lx * lx + ly * ly).sqrt();
        [lx / l, ly / l]
    };
    for py in 0..h {
        for px in 0..w {
            let (cx, cy) = (px as f32 + 0.5 - hx, py as f32 + 0.5 - hy);
            let (d, n) = rrect_sdf(cx, cy, hx, hy, r);
            let cover = clamp(0.5 - d, 0.0, 1.0);
            let i = ((py * w + px) * 4) as usize;
            if cover <= 0.0 {
                out[i..i + 4].copy_from_slice(&[0, 0, 0, 0]);
                continue;
            }
            let depth = -d;
            let t = clamp(depth / bezel, 0.0, 1.0);
            let edge = 1.0 - t;
            // where this pixel looks: bent outward near the rim, with a little fringing per channel
            let bend = p.refract * edge * edge;
            let (sx, sy) = ((p.x as f32) + px as f32 + 0.5, (p.y as f32) + py as f32 + 0.5);
            let frost_mix = clamp(p.frost * (0.35 + 0.65 * t), 0.0, 1.0);
            let mut col = [0.0f32; 3];
            for (k, scale) in [1.0 - p.chroma, 1.0, 1.0 + p.chroma].iter().enumerate() {
                let (qx, qy) = (sx + n[0] * bend * scale, sy + n[1] * bend * scale);
                let a = soft.sample(qx, qy)[k];
                let b = frost.sample(qx, qy)[k];
                col[k] = mix(a, b, frost_mix);
            }
            // tint
            for k in 0..3 {
                col[k] = mix(col[k], p.tint[k], clamp(p.tint_a, 0.0, 1.0));
            }
            // sheen across the top half
            let v = py as f32 / h.max(1) as f32;
            let sheen = p.gloss * (1.0 - v).powi(2) * smooth(t * 3.0 + 0.3);
            // edge light: strongest on the side facing the light, a weaker echo on the far side
            let facing = (n[0] * light[0] + n[1] * light[1]).max(0.0);
            let echo = (-(n[0] * light[0] + n[1] * light[1])).max(0.0) * 0.45;
            let band = edge.powi(4) * (facing + echo);
            let line = smooth(1.0 - (depth - 0.8).abs() / 1.2) * (0.30 + 0.9 * facing + 0.5 * echo);
            let light_k = clamp(p.rim * (0.55 * band + 0.45 * line) + sheen, 0.0, 1.0);
            for k in 0..3 {
                col[k] = mix(col[k], 255.0, light_k);
            }
            out[i] = to_u8(col[0]);
            out[i + 1] = to_u8(col[1]);
            out[i + 2] = to_u8(col[2]);
            out[i + 3] = to_u8(cover * 255.0);
        }
    }
}

// ---------------------------------------------------------------------------------------------
// C ABI
// ---------------------------------------------------------------------------------------------
/// Runs `f`, turning a panic into an error code so it can never unwind into the caller.
fn guarded<F: FnOnce()>(f: F) -> i32 {
    match std::panic::catch_unwind(std::panic::AssertUnwindSafe(f)) {
        Ok(()) => 0,
        Err(_) => -9,
    }
}

#[no_mangle]
pub extern "C" fn sg_abi() -> u32 {
    ABI
}

/// Draws the backdrop. Returns 0 on success, a negative code otherwise.
///
/// # Safety
/// `p` must point to a valid `SceneParams` and `out` to `out_len` writable bytes.
#[no_mangle]
pub unsafe extern "C" fn sg_scene(p: *const SceneParams, out: *mut u8, out_len: usize) -> i32 {
    if p.is_null() || out.is_null() {
        return -1;
    }
    let p = &*p;
    if p.abi != ABI {
        return -2;
    }
    if !dims_ok(p.w, p.h) || p.nav_h < 0 || p.hero_h < 0 || p.nav_h + p.hero_h > MAX_DIM {
        return -3;
    }
    if out_len != (p.w as usize) * (p.h as usize) * 4 {
        return -4;
    }
    guarded(|| render_scene(p, std::slice::from_raw_parts_mut(out, out_len)))
}

/// Blurs an RGBA image. Returns 0 on success.
///
/// # Safety
/// `src` and `out` must each point to `w * h * 4` bytes; `out` must be writable and not overlap `src`.
#[no_mangle]
pub unsafe extern "C" fn sg_blur(src: *const u8, w: i32, h: i32, radius: i32, out: *mut u8, out_len: usize) -> i32 {
    if src.is_null() || out.is_null() {
        return -1;
    }
    if !dims_ok(w, h) || !(0..=200).contains(&radius) {
        return -3;
    }
    let n = (w as usize) * (h as usize) * 4;
    if out_len != n {
        return -4;
    }
    guarded(|| blur(std::slice::from_raw_parts(src, n), w as usize, h as usize, radius as usize, std::slice::from_raw_parts_mut(out, n)))
}

/// Renders a glass panel. `soft` and `frost` are blurred copies of the backdrop (`sw` x `sh`).
/// Returns 0 on success.
///
/// # Safety
/// `p` must be valid, `soft`/`frost` must hold `sw * sh * 4` bytes and `out` must hold `p.w * p.h * 4` bytes.
#[no_mangle]
pub unsafe extern "C" fn sg_panel(
    p: *const PanelParams,
    soft: *const u8,
    frost: *const u8,
    sw: i32,
    sh: i32,
    out: *mut u8,
    out_len: usize,
) -> i32 {
    if p.is_null() || soft.is_null() || frost.is_null() || out.is_null() {
        return -1;
    }
    let p = &*p;
    if p.abi != ABI {
        return -2;
    }
    if !dims_ok(sw, sh) || !dims_ok(p.w, p.h) {
        return -3;
    }
    if out_len != (p.w as usize) * (p.h as usize) * 4 {
        return -4;
    }
    let n = (sw as usize) * (sh as usize) * 4;
    let soft = Img { px: std::slice::from_raw_parts(soft, n), w: sw, h: sh };
    let frost = Img { px: std::slice::from_raw_parts(frost, n), w: sw, h: sh };
    guarded(|| render_panel(p, &soft, &frost, std::slice::from_raw_parts_mut(out, out_len)))
}

// ---------------------------------------------------------------------------------------------
// tests
// ---------------------------------------------------------------------------------------------
#[cfg(test)]
mod tests {
    use super::*;

    fn scene_params(w: i32) -> SceneParams {
        let mut stops = [0.0f32; 20];
        let s: [(f32, [f32; 3]); 5] = [
            (0.0, [13.0, 8.0, 36.0]),
            (0.4, [36.0, 17.0, 80.0]),
            (0.7, [106.0, 42.0, 120.0]),
            (0.88, [212.0, 86.0, 111.0]),
            (1.0, [255.0, 155.0, 94.0]),
        ];
        for (i, (pos, c)) in s.iter().enumerate() {
            stops[i * 4] = *pos;
            stops[i * 4 + 1..i * 4 + 4].copy_from_slice(c);
        }
        let mut sun = [0.0f32; 15];
        for i in 0..4 {
            sun[i * 3..i * 3 + 3].copy_from_slice(&[200.0, 100.0 + i as f32 * 10.0, 90.0]);
        }
        sun[12..15].copy_from_slice(&[255.0, 190.0, 115.0]);
        SceneParams {
            abi: ABI,
            w,
            h: 364,
            nav_h: 64,
            hero_h: 300,
            seed: 0,
            n_stops: 5,
            stars: 1,
            stops,
            sun_cols: sun,
            mid_col: [60.0, 30.0, 70.0],
            front_col: [16.0, 10.0, 31.0],
            win_col: [255.0, 191.0, 107.0],
        }
    }

    fn panel(x: i32, y: i32, w: i32, h: i32) -> PanelParams {
        PanelParams {
            abi: ABI, x, y, w, h, radius: 20.0, bezel: 14.0, refract: 8.0, chroma: 0.06,
            tint: [20.0, 12.0, 40.0], tint_a: 0.3, rim: 1.0, gloss: 0.12, frost: 0.8,
        }
    }

    #[test]
    fn scene_is_opaque_and_deterministic() {
        let p = scene_params(400);
        let mut a = vec![0u8; 400 * 364 * 4];
        let mut b = vec![0u8; 400 * 364 * 4];
        assert_eq!(unsafe { sg_scene(&p, a.as_mut_ptr(), a.len()) }, 0);
        assert_eq!(unsafe { sg_scene(&p, b.as_mut_ptr(), b.len()) }, 0);
        assert_eq!(a, b);
        assert!(a.chunks(4).all(|px| px[3] == 255));
        // the top is the dark sky colour, the bottom is not
        assert!(a[0] < 40 && a[(364 * 400 - 1) * 4] != a[0]);
    }

    #[test]
    fn scene_rejects_bad_input() {
        let mut p = scene_params(100);
        let mut out = vec![0u8; 100 * 364 * 4];
        assert_eq!(unsafe { sg_scene(&p, out.as_mut_ptr(), out.len() - 1) }, -4);
        assert_eq!(unsafe { sg_scene(std::ptr::null(), out.as_mut_ptr(), out.len()) }, -1);
        p.abi = 99;
        assert_eq!(unsafe { sg_scene(&p, out.as_mut_ptr(), out.len()) }, -2);
        p.abi = ABI;
        p.w = 0;
        assert_eq!(unsafe { sg_scene(&p, out.as_mut_ptr(), out.len()) }, -3);
    }

    #[test]
    fn blur_keeps_a_flat_image_flat_and_smooths_an_edge() {
        let (w, h) = (32usize, 8usize);
        let flat = vec![120u8; w * h * 4];
        let mut out = vec![0u8; flat.len()];
        blur(&flat, w, h, 5, &mut out);
        assert!(out.iter().all(|&v| v == 120));
        let mut edge = vec![0u8; w * h * 4];
        for y in 0..h {
            for x in 0..w {
                let v = if x < 16 { 0 } else { 255 };
                edge[(y * w + x) * 4..(y * w + x) * 4 + 4].copy_from_slice(&[v, v, v, 255]);
            }
        }
        blur(&edge, w, h, 3, &mut out);
        let at = |x: usize| out[(4 * w + x) * 4];
        assert!(at(14) > 0 && at(14) < at(17) && at(17) < 255, "{} {}", at(14), at(17));
    }

    #[test]
    fn panel_has_clear_corners_and_opaque_middle() {
        let sp = scene_params(400);
        let mut scene = vec![0u8; 400 * 364 * 4];
        render_scene(&sp, &mut scene);
        let (mut soft, mut frost) = (vec![0u8; scene.len()], vec![0u8; scene.len()]);
        blur(&scene, 400, 364, 3, &mut soft);
        blur(&scene, 400, 364, 14, &mut frost);
        let pp = panel(50, 12, 200, 40);
        let mut out = vec![0u8; 200 * 40 * 4];
        let (s, f) = (Img { px: &soft, w: 400, h: 364 }, Img { px: &frost, w: 400, h: 364 });
        render_panel(&pp, &s, &f, &mut out);
        assert_eq!(out[3], 0, "the corner pixel must be see-through");
        let mid = ((20 * 200 + 100) * 4) as usize;
        assert_eq!(out[mid + 3], 255);
        let top = ((1 * 200 + 100) * 4) as usize;
        assert!(out[top] > out[mid], "the lit top edge is brighter than the middle");
    }

    #[test]
    fn panel_near_the_scene_border_does_not_read_out_of_bounds() {
        let sp = scene_params(120);
        let mut scene = vec![0u8; 120 * 364 * 4];
        render_scene(&sp, &mut scene);
        let mut pp = panel(-10, 340, 140, 40); // hangs off every side of the backdrop
        pp.refract = 30.0;
        let mut out = vec![0u8; 140 * 40 * 4];
        let (s, f) = (Img { px: &scene, w: 120, h: 364 }, Img { px: &scene, w: 120, h: 364 });
        render_panel(&pp, &s, &f, &mut out);
        assert!(out.chunks(4).any(|px| px[3] == 255));
    }

    #[test]
    fn c_api_checks_sizes() {
        let sp = scene_params(100);
        let mut scene = vec![0u8; 100 * 364 * 4];
        assert_eq!(unsafe { sg_scene(&sp, scene.as_mut_ptr(), scene.len()) }, 0);
        let mut soft = vec![0u8; scene.len()];
        assert_eq!(unsafe { sg_blur(scene.as_ptr(), 100, 364, 4, soft.as_mut_ptr(), soft.len()) }, 0);
        assert_eq!(unsafe { sg_blur(scene.as_ptr(), 100, 364, 400, soft.as_mut_ptr(), soft.len()) }, -3);
        let pp = panel(10, 10, 60, 30);
        let mut out = vec![0u8; 60 * 30 * 4];
        assert_eq!(unsafe { sg_panel(&pp, soft.as_ptr(), soft.as_ptr(), 100, 364, out.as_mut_ptr(), out.len()) }, 0);
        assert_eq!(unsafe { sg_panel(&pp, soft.as_ptr(), soft.as_ptr(), 100, 364, out.as_mut_ptr(), 5) }, -4);
        assert_eq!(sg_abi(), ABI);
    }
}
