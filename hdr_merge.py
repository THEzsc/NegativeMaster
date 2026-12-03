"""32-bit float linear dual-exposure RAW fusion for 14+ stop film scanning.

Combines a normal-exposure negative capture (clean film base & shadows) with an
overexposed capture (+2 to +4 EV, clean high-density highlights) in linear sensor
transmittance space BEFORE taking -log10(T), dramatically lowering noise in the
densest film highlights and enabling true high-headroom Ultra HDR output.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
import numpy as np
import tifffile

import decast


def _brightness_sort_key(img):
    """Monotonic exposure proxy robust even when >50% of pixels clip to 1.0."""
    sv = decast.stats_view(img, 512)
    return float(np.mean(np.log(np.maximum(sv, np.float32(1e-6)))))


def _erode_mask_2px(m):
    """Fast 3x3 binary erosion (keeps interior pixels away from saturation clip edges)."""
    out = m.copy()
    out[1:, :] &= m[:-1, :]
    out[:-1, :] &= m[1:, :]
    out[:, 1:] &= m[:, :-1]
    out[:, :-1] &= m[:, 1:]
    return out


def _estimate_shift_coarse(base_lin, over_lin, max_shift=8):
    """Stage-1 coarse integer (dy, dx) shift on downsampled ~768px view (catches large bumps up to ~80px)."""
    h, w = base_lin.shape[:2]
    step = max(1, int(np.ceil(max(h, w) / 768)))
    b = base_lin[::step, ::step] @ decast.LUMA_W
    o = over_lin[::step, ::step] @ decast.LUMA_W
    vb = _erode_mask_2px((b > 0.008) & (b < 0.84))
    vo = _erode_mask_2px((o > 0.008) & (o < 0.84))
    if float((vb & vo).mean()) < 0.02:
        return 0, 0
    lb = np.log(np.maximum(b, np.float32(1e-4)))
    lo = np.log(np.maximum(o, np.float32(1e-4)))
    gb = (np.abs(np.diff(lb, axis=1, prepend=lb[:, :1])) + np.abs(np.diff(lb, axis=0, prepend=lb[:1, :]))) * vb
    go = (np.abs(np.diff(lo, axis=1, prepend=lo[:, :1])) + np.abs(np.diff(lo, axis=0, prepend=lo[:1, :]))) * vo
    gb -= gb.mean()
    go -= go.mean()
    if float(gb.std()) < 1e-5 or float(go.std()) < 1e-5:
        return 0, 0
    F1 = np.fft.rfft2(gb.astype(np.float32))
    F2 = np.fft.rfft2(go.astype(np.float32))
    cross = F1 * np.conj(F2)
    corr = np.fft.irfft2(cross / np.maximum(np.abs(cross), 1e-6), s=gb.shape)
    sh, sw = corr.shape
    r = max(1, min(max_shift, sh // 8, sw // 8))
    best_val = -1.0
    best_dy, best_dx = 0, 0
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            v = float(corr[dy % sh, dx % sw])
            if v > best_val:
                best_val = v
                best_dy, best_dx = dy, dx
    if best_val < 0.08:
        return 0, 0
    return int(best_dy * step), int(best_dx * step)


def _verify_shift_improves_l1(base_lin, over_lin, dy, dx):
    """Safety guard: accept a candidate (dy, dx) shift ONLY if it strictly reduces normalized L1 error vs (0,0)."""
    if abs(dy) < 0.05 and abs(dx) < 0.05:
        return 0.0, 0.0
    h, w = base_lin.shape[:2]
    # Fast strided full-frame check (step=4 -> ~2.6M pixels on 42MP, ~8ms)
    step = max(1, int(np.ceil(max(h, w) / 1600)))
    b = base_lin[::step, ::step] @ decast.LUMA_W
    o = over_lin[::step, ::step] @ decast.LUMA_W
    sdy = int(round(dy / step))
    sdx = int(round(dx / step))
    # For small sub-step shifts (< step), check at full resolution on an interior crop!
    if sdy == 0 and sdx == 0:
        cy, cx = h // 2, w // 2
        ph, pw = min(1024, h - 24), min(1024, w - 24)
        b = base_lin[cy - ph // 2 : cy + ph // 2, cx - pw // 2 : cx + pw // 2] @ decast.LUMA_W
        o = over_lin[cy - ph // 2 : cy + ph // 2, cx - pw // 2 : cx + pw // 2] @ decast.LUMA_W
        sdy = int(round(dy))
        sdx = int(round(dx))
        if sdy == 0 and sdx == 0:
            return round(float(dy), 2), round(float(dx), 2)

    sh, sw = b.shape
    pad = max(abs(sdy), abs(sdx)) + 2
    if sh <= 2 * pad + 16 or sw <= 2 * pad + 16:
        return 0.0, 0.0
    b_in = b[pad : sh - pad, pad : sw - pad]
    o_0 = o[pad : sh - pad, pad : sw - pad]
    o_s = o[pad - sdy : sh - pad - sdy, pad - sdx : sw - pad - sdx]
    m0 = (b_in > 0.008) & (b_in < 0.82) & (o_0 > 0.008) & (o_0 < 0.85)
    ms = (b_in > 0.008) & (b_in < 0.82) & (o_s > 0.008) & (o_s < 0.85)
    if int(m0.sum()) < 256 or int(ms.sum()) < 256:
        return 0.0, 0.0
    k = float(np.median(o_s[ms] / np.maximum(b_in[ms], np.float32(1e-5))))
    if not np.isfinite(k) or k <= 0:
        return 0.0, 0.0
    inv_k = np.float32(1.0 / k)
    err0 = float(np.mean(np.abs(o_0[m0] * inv_k - b_in[m0])))
    errs = float(np.mean(np.abs(o_s[ms] * inv_k - b_in[ms])))
    if errs < err0 * 0.97:
        return round(float(dy), 2), round(float(dx), 2)
    return 0.0, 0.0


def _estimate_shift(base_lin, over_lin, max_shift=8):
    """Coarse-to-fine sub-pixel (dy, dx) micro-shift estimator (0.1px accuracy on 42MP+ RAWs).

    Stage 1: coarse FFT on ~768px view (catches large film-holder shifts up to ~80px).
    Stage 2: full-resolution (step=1) independently-masked log-gradient FFT phase correlation
             on a 1024x1024 interior patch (resolves 1-10px shutter vibrations without zero-bias).
    Stage 3: direct ±2px normalized L1 refinement + parabolic sub-pixel peak fit.
    Stage 4: strict L1 residual verification vs (0,0) so noisy dark scenes never apply false shifts.
    """
    h, w = base_lin.shape[:2]
    cdy, cdx = _estimate_shift_coarse(base_lin, over_lin, max_shift=max_shift)
    # Reject false coarse shifts immediately before Stage 2
    if cdy != 0 or cdx != 0:
        vdy, vdx = _verify_shift_improves_l1(base_lin, over_lin, float(cdy), float(cdx))
        cdy, cdx = int(round(vdy)), int(round(vdx))

    # Stage 2: full-resolution center patch (step=1)
    margin = max(abs(cdy), abs(cdx)) + 28
    ph = min(1024, h - 2 * margin)
    pw = min(1024, w - 2 * margin)
    if ph < 96 or pw < 96:
        return _verify_shift_improves_l1(base_lin, over_lin, float(cdy), float(cdx))

    cy, cx = h // 2, w // 2
    y0, y1 = cy - ph // 2, cy + ph // 2
    x0, x1 = cx - pw // 2, cx + pw // 2
    b = base_lin[y0:y1, x0:x1] @ decast.LUMA_W
    o = over_lin[y0 - cdy : y1 - cdy, x0 - cdx : x1 - cdx] @ decast.LUMA_W

    vb = _erode_mask_2px((b > 0.008) & (b < 0.84))
    vo = _erode_mask_2px((o > 0.008) & (o < 0.84))
    valid_both = vb & vo
    if float(valid_both.mean()) < 0.02:
        return _verify_shift_improves_l1(base_lin, over_lin, float(cdy), float(cdx))

    lb = np.log(np.maximum(b, np.float32(1e-4)))
    lo = np.log(np.maximum(o, np.float32(1e-4)))
    gb = (np.abs(np.diff(lb, axis=1, prepend=lb[:, :1])) + np.abs(np.diff(lb, axis=0, prepend=lb[:1, :]))) * vb
    go = (np.abs(np.diff(lo, axis=1, prepend=lo[:, :1])) + np.abs(np.diff(lo, axis=0, prepend=lo[:1, :]))) * vo
    if float(gb.std()) < 1e-5 or float(go.std()) < 1e-5:
        return _verify_shift_improves_l1(base_lin, over_lin, float(cdy), float(cdx))

    wy = np.hanning(gb.shape[0]).astype(np.float32)[:, None]
    wx = np.hanning(gb.shape[1]).astype(np.float32)[None, :]
    gb = (gb - gb.mean()) * wy * wx
    go = (go - go.mean()) * wy * wx
    F1 = np.fft.rfft2(gb.astype(np.float32))
    F2 = np.fft.rfft2(go.astype(np.float32))
    cross = F1 * np.conj(F2)
    corr = np.fft.irfft2(cross / np.maximum(np.abs(cross), np.float32(1e-6)), s=gb.shape)
    sh, sw = corr.shape
    r = max(2, min(24, sh // 6, sw // 6))
    win = np.roll(np.roll(corr, r, axis=0), r, axis=1)[: 2 * r + 1, : 2 * r + 1]
    iy, ix = np.unravel_index(int(np.argmax(win)), win.shape)
    peak = float(win[iy, ix])
    if peak < 0.025:
        return _verify_shift_improves_l1(base_lin, over_lin, float(cdy), float(cdx))

    fdy = int(iy - r)
    fdx = int(ix - r)

    # Stage 3: direct ±2px normalized L1 verification & parabolic sub-pixel refinement
    est_k = float(np.median(o[valid_both] / np.maximum(b[valid_both], np.float32(1e-5))))
    if not np.isfinite(est_k) or est_k <= 0:
        est_k = 1.0
    o_norm = o / np.float32(est_k)
    sr = 2
    pad = max(abs(fdy), abs(fdx)) + sr + 1
    if ph > 2 * pad + 16 and pw > 2 * pad + 16:
        b_in = b[pad : ph - pad, pad : pw - pad]
        m_b = (b_in > 0.01) & (b_in < 0.82)
        grid = np.full((2 * sr + 1, 2 * sr + 1), np.inf, dtype=np.float64)
        for ddy in range(-sr, sr + 1):
            for ddx in range(-sr, sr + 1):
                ty = fdy + ddy
                tx = fdx + ddx
                o_s = o_norm[pad - ty : ph - pad - ty, pad - tx : pw - pad - tx]
                o_raw = o[pad - ty : ph - pad - ty, pad - tx : pw - pad - tx]
                mk = m_b & (o_raw > 0.01) & (o_raw < 0.85)
                if int(mk.sum()) >= 256:
                    grid[ddy + sr, ddx + sr] = float(np.mean(np.abs(o_s[mk] - b_in[mk])))
        if np.isfinite(grid).any():
            by, bx = np.unravel_index(int(np.argmin(grid)), grid.shape)
            best_dy = float(fdy + (by - sr))
            best_dx = float(fdx + (bx - sr))
            if 0 < by < 2 * sr and np.isfinite(grid[by - 1, bx]) and np.isfinite(grid[by + 1, bx]):
                denom = grid[by - 1, bx] - 2.0 * grid[by, bx] + grid[by + 1, bx]
                if denom > 1e-9:
                    best_dy += float(np.clip(0.5 * (grid[by - 1, bx] - grid[by + 1, bx]) / denom, -0.5, 0.5))
            if 0 < bx < 2 * sr and np.isfinite(grid[by, bx - 1]) and np.isfinite(grid[by, bx + 1]):
                denom = grid[by, bx - 1] - 2.0 * grid[by, bx] + grid[by, bx + 1]
                if denom > 1e-9:
                    best_dx += float(np.clip(0.5 * (grid[by, bx - 1] - grid[by, bx + 1]) / denom, -0.5, 0.5))
            return _verify_shift_improves_l1(base_lin, over_lin, float(cdy + best_dy), float(cdx + best_dx))

    return _verify_shift_improves_l1(base_lin, over_lin, float(cdy + fdy), float(cdx + fdx))


def _shift_image_subpixel(img, dy, dx):
    """Fast contiguous-slice bilinear sub-pixel shift (no slow fancy indexing)."""
    if abs(dy) < 0.04 and abs(dx) < 0.04:
        return img
    iy = int(np.floor(dy))
    ix = int(np.floor(dx))
    fy = np.float32(dy - iy)
    fx = np.float32(dx - ix)
    if fy < 0.04 and fx < 0.04:
        return _shift_image(img, iy, ix)
    if fy > 0.96 and fx < 0.04:
        return _shift_image(img, iy + 1, ix)
    if fy < 0.04 and fx > 0.96:
        return _shift_image(img, iy, ix + 1)
    if fy > 0.96 and fx > 0.96:
        return _shift_image(img, iy + 1, ix + 1)

    h, w = img.shape[:2]
    # Shift by (iy, ix) first (contiguous copy), then blend with 1px neighbor slices!
    base = _shift_image(img, iy, ix)
    w00 = (np.float32(1.0) - fy) * (np.float32(1.0) - fx)
    w01 = (np.float32(1.0) - fy) * fx
    w10 = fy * (np.float32(1.0) - fx)
    w11 = fy * fx
    out = np.empty_like(base)
    strip = 256 if base.size > 1_500_000 else h
    for start in range(0, h, strip):
        stop = min(start + strip, h)
        r0 = base[start:stop]
        # r1 is base shifted down by +1 row (dst[y] reads src[y-1])
        r1 = np.empty_like(r0)
        if start == 0:
            r1[0] = base[0]
            if stop > 1:
                r1[1:] = base[0 : stop - 1]
        else:
            r1[:] = base[start - 1 : stop - 1]
        # Horizontal 1px shift via contiguous slices: col c reads c-1
        out[start:stop, 0] = (w00 + w01) * r0[:, 0] + (w10 + w11) * r1[:, 0]
        if w > 1:
            out[start:stop, 1:] = (
                w00 * r0[:, 1:] + w01 * r0[:, :-1] + w10 * r1[:, 1:] + w11 * r1[:, :-1]
            )
    return out


def _shift_image(img, dy, dx):
    """Shift HxWx3 image by integer (dy, dx) with edge padding."""
    if dy == 0 and dx == 0:
        return img
    h, w = img.shape[:2]
    out = np.empty_like(img)
    y_src_start = max(0, -dy)
    y_src_end = min(h, h - dy)
    y_dst_start = max(0, dy)
    y_dst_end = min(h, h + dy)
    x_src_start = max(0, -dx)
    x_src_end = min(w, w - dx)
    x_dst_start = max(0, dx)
    x_dst_end = min(w, w + dx)
    out[:] = img[0, 0]
    out[y_dst_start:y_dst_end, x_dst_start:x_dst_end] = img[y_src_start:y_src_end, x_src_start:x_src_end]
    # Edge replicate borders
    if y_dst_start > 0:
        out[:y_dst_start] = out[y_dst_start:y_dst_start + 1]
    if y_dst_end < h:
        out[y_dst_end:] = out[y_dst_end - 1:y_dst_end]
    if x_dst_start > 0:
        out[:, :x_dst_start] = out[:, x_dst_start:x_dst_start + 1]
    if x_dst_end < w:
        out[:, x_dst_end:] = out[:, x_dst_end - 1:x_dst_end]
    return out


def fuse_linear_stack(images, align=True):
    """Fuse 2, 3, or more linear float32 [0,1] exposures of the same negative in transmittance space.

    Sorts exposures robustly from darkest to brightest (even if >50% of pixels clip at 1.0),
    aligns optional micro-shifts to the middle/reference frame, chains exact adjacent exposure
    ratios k_i relative to the darkest frame, and performs strip-based SNR-optimal variance
    weighted fusion (supporting both wide -3/0/+3 EV brackets and equal-exposure noise averaging).

    Returns (merged_float32, stats_dict).
    """
    n = len(images)
    if n < 2:
        raise ValueError("多曝光 HDR 融合至少需要 2 张照片。")

    arrs = [np.ascontiguousarray(im, dtype=np.float32) for im in images]
    shape0 = arrs[0].shape
    if arrs[0].ndim != 3 or shape0[2] != 3:
        raise ValueError(f"输入图像必须是 HxWx3 RGB：{shape0}")
    for im in arrs[1:]:
        if im.shape != shape0:
            raise ValueError(f"多曝光照片尺寸不一致，无法融合：{shape0} vs {im.shape}")

    keys = [_brightness_sort_key(im) for im in arrs]
    order = sorted(range(n), key=lambda i: keys[i])
    swapped = order != list(range(n))
    sorted_imgs = [arrs[i] for i in order]
    del arrs

    # Align to reference exposure (darkest for 2-shot, middle for 3+ shots so neighbors are <=3 EV away)
    ref_idx = 0 if n == 2 else (n // 2)
    shifts = [[0.0, 0.0] for _ in range(n)]
    if align:
        ref = sorted_imgs[ref_idx]
        for i in range(n):
            if i == ref_idx:
                continue
            dy, dx = _estimate_shift(ref, sorted_imgs[i])
            shifts[i] = [round(float(dy), 2), round(float(dx), 2)]
            if abs(dy) >= 0.05 or abs(dx) >= 0.05:
                sorted_imgs[i] = _shift_image_subpixel(sorted_imgs[i], dy, dx)

    # Chain exact linear exposure ratios across adjacent pairs (darkest -> ... -> brightest).
    # Prioritize the transition band [0.30, 0.80] of the brighter exposure so the ratio is
    # exact right across the [0.45, 0.82] blend zone (eliminating tonal step seams), with
    # graceful fallback to the full unsaturated overlap for dark/low-key/equal frames.
    ratios = [1.0]
    step_ratios = []
    for i in range(1, n):
        sa = decast.stats_view(sorted_imgs[i - 1], 640).reshape(-1, 3)
        sb = decast.stats_view(sorted_imgs[i], 640).reshape(-1, 3)
        seam_mask = (sa > 0.012) & (sa < 0.72) & (sb >= 0.30) & (sb <= 0.80)
        full_mask = (sa > 0.012) & (sa < 0.72) & (sb > 0.012) & (sb < 0.85)
        ch_ratios = []
        for c in range(3):
            mc = seam_mask[:, c]
            if int(mc.sum()) >= 128:
                ch_ratios.append(float(np.median(sb[mc, c] / sa[mc, c])))
        if not ch_ratios:
            for c in range(3):
                mc = full_mask[:, c]
                if int(mc.sum()) >= 64:
                    ch_ratios.append(float(np.median(sb[mc, c] / sa[mc, c])))
        if ch_ratios:
            step_k = float(np.median(ch_ratios))
        else:
            step_k = float(np.exp(max(0.0, keys[order[i]] - keys[order[i - 1]])))
        step_k = float(np.clip(step_k, 1.0, 64.0))
        step_ratios.append(round(step_k, 4))
        ratios.append(ratios[-1] * step_k)

    total_k = float(ratios[-1])
    ev_delta = float(np.log2(max(total_k, 1.0)))

    # Strip-based hierarchical smooth fusion with veiling-glare consistency guard:
    # - For equal-exposure frames (step ratio < 1.15), accumulate SNR-boosting average.
    # - For exposure brackets (e.g. -3 / 0 / +3 EV), blend darkest -> brightest over a
    #   wide smooth unsaturation window [0.45, 0.82] and suppress pixels where an extreme
    #   overexposure (+3 EV) suffers internal lens veiling glare next to clear film base.
    lo_clip = np.float32(0.45)
    hi_clip = np.float32(0.82)
    inv_span = np.float32(1.0 / (0.82 - 0.45))
    zero, one = np.float32(0.0), np.float32(1.0)
    three, two = np.float32(3.0), np.float32(2.0)
    third = np.float32(1.0 / 3.0)

    inv_ratios = [np.float32(1.0 / r) for r in ratios]

    h, w_img = shape0[0], shape0[1]
    merged = np.empty(shape0, dtype=np.float32)
    strip = 256 if (h * w_img * 3) > 1_500_000 else h
    over_used_px = 0
    total_px = h * w_img

    for start in range(0, h, strip):
        stop = min(start + strip, h)
        acc = sorted_imgs[0][start:stop].copy()
        prev_raw = sorted_imgs[0][start:stop]
        eq_count = 1
        brighter_used = np.zeros((stop - start, w_img), dtype=bool)

        for i in range(1, n):
            ti = sorted_imgs[i][start:stop]
            hi_est = ti * inv_ratios[i]
            if step_ratios[i - 1] < 1.15:
                # Equal-exposure noise-averaging frame
                eq_count += 1
                alpha = np.float32(1.0 / eq_count)
                acc = acc * (one - alpha) + hi_est * alpha
                brighter_used |= True
            else:
                eq_count = 1
                mxi = np.maximum(np.maximum(ti[..., 0], ti[..., 1]), ti[..., 2])
                ui = np.clip((mxi - lo_clip) * inv_span, zero, one)
                vi = one - ui * ui * (three - two * ui)

                # Veiling-glare consistency guard where previous exposure is clean & unclipped.
                # Only engages where all channels of prev_raw are well above readout noise (>=0.02..0.06)
                # so color-negative blue channels and dense film highlights keep 100% of brighter-frame SNR.
                br_min = np.minimum(np.minimum(prev_raw[..., 0], prev_raw[..., 1]), prev_raw[..., 2])
                br_max = np.maximum(np.maximum(prev_raw[..., 0], prev_raw[..., 1]), prev_raw[..., 2])
                base_trust = (
                    np.clip((br_min - np.float32(0.02)) * np.float32(1.0 / 0.04), zero, one)
                    * np.clip((np.float32(0.75) - br_max) * np.float32(1.0 / 0.15), zero, one)
                )
                b_luma = (acc[..., 0] + acc[..., 1] + acc[..., 2]) * third
                h_luma = (hi_est[..., 0] + hi_est[..., 1] + hi_est[..., 2]) * third
                rel_diff = np.abs(h_luma - b_luma) / np.maximum(b_luma, np.float32(1e-4))
                glare_pen = np.clip((rel_diff - np.float32(0.12)) * np.float32(1.0 / 0.18), zero, one) * base_trust

                wi = vi * (one - glare_pen)
                brighter_used |= wi > np.float32(0.5)
                wi3 = wi[..., None]
                acc = wi3 * hi_est + (one - wi3) * acc
            prev_raw = ti

        over_used_px += int(brighter_used.sum())
        merged[start:stop] = acc

    np.clip(merged, np.float32(1e-7), one, out=merged)
    primary_shift = shifts[1] if n == 2 else shifts[0]
    stats = dict(
        exposure_ratio=round(total_k, 4),
        step_ratios=step_ratios,
        measured_ev=round(ev_delta, 2),
        swapped_order=swapped,
        align_shift=primary_shift,
        align_shifts=shifts,
        over_coverage=round(over_used_px / max(total_px, 1), 3),
        input_count=n,
    )
    return merged, stats


def fuse_linear_brackets(img_a, img_b, align=True):
    """Fuse two linear float32 [0,1] captures of the same negative into one high-SNR linear frame.

    Automatically identifies which input is the normal (darker) capture and which is
    the overexposed (brighter) capture, measures the true linear exposure ratio k,
    optionally aligns small shutter vibrations, and smoothly blends over/k in dense
    film regions with base in bright film-base regions.

    Returns (merged_float32, stats_dict).
    """
    return fuse_linear_stack([img_a, img_b], align=align)


def _write_merged_tiff_and_sidecar(merged, out_path, write_sidecar=True, compress=False, mode=None):
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".nm-hdr-merge-", suffix=out.suffix or ".tif", dir=out.parent)
    os.close(fd)
    try:
        tifffile.imwrite(
            tmp_name,
            np.ascontiguousarray(merged, dtype=np.float32),
            photometric="rgb",
            compression=("zlib" if compress else None),
            compressionargs=({"level": 1} if compress else None),
        )
        os.replace(tmp_name, out)
    finally:
        Path(tmp_name).unlink(missing_ok=True)

    if write_sidecar:
        try:
            import gui
            from native_film import fresh_params
            p = fresh_params(gui.DEFAULTS)
            p["input_gamma"] = "linear"
            if mode in ("color", "bw", "positive"):
                p["mode"] = mode
                if mode == "positive":
                    p["wb"] = "none"
            data = dict(P=p, curFmt="free", orient="land", geometrySource="manual")
            sc = Path(gui.sidecar_path(str(out)))
            tmp_sc = sc.with_suffix(".tmp")
            tmp_sc.write_text(gui._data_to_xml(data, str(out)), encoding="utf-8")
            tmp_sc.replace(sc)
        except Exception:
            pass
    return out


def merge_dual_exposure_files(path_a, path_b, out_path, align=True,
                              raw_denoise=False, no_camera_wb=False, no_autorotate=False,
                              input_gamma="srgb", write_sidecar=True, compress=False, mode=None):
    """Load two bracketed RAW/image files in parallel, fuse in linear space, write 32-bit float TIFF."""
    return merge_multi_exposure_files(
        [path_a, path_b], out_path, align=align,
        raw_denoise=raw_denoise, no_camera_wb=no_camera_wb,
        no_autorotate=no_autorotate, input_gamma=input_gamma,
        write_sidecar=write_sidecar, compress=compress, mode=mode,
    )


def merge_multi_exposure_files(paths, out_path, align=True,
                               raw_denoise=False, no_camera_wb=False, no_autorotate=False,
                               input_gamma="srgb", write_sidecar=True, compress=False, mode=None):
    """Load 2, 3, or more bracketed RAW/image files (e.g. Sony BRK C -3/0/+3 EV) in parallel,
    fuse simultaneously via optimal SNR-weighted linear stacking, and write 32-bit float TIFF."""
    if len(paths) < 2:
        raise ValueError("多曝光 HDR 融合至少需要 2 张照片。")

    def _load_one(p):
        opts = argparse.Namespace(
            raw_denoise=bool(raw_denoise),
            no_camera_wb=bool(no_camera_wb),
            no_autorotate=bool(no_autorotate),
            input_gamma=input_gamma,
        )
        return decast.load_image(str(p), opts)[0]

    with ThreadPoolExecutor(max_workers=min(3, len(paths))) as pool:
        loaded = list(pool.map(_load_one, paths))

    merged, stats = fuse_linear_stack(loaded, align=align)
    del loaded

    out = _write_merged_tiff_and_sidecar(
        merged, out_path, write_sidecar=write_sidecar, compress=compress, mode=mode
    )

    stats["out"] = str(out)
    stats["width"] = int(merged.shape[1])
    stats["height"] = int(merged.shape[0])
    return stats
