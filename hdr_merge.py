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


def _estimate_shift(base_lin, over_lin, max_shift=8):
    """Estimate small integer (dy, dx) micro-shift between two bracketed scans."""
    h, w = base_lin.shape[:2]
    step = max(1, int(np.ceil(max(h, w) / 768)))
    b = base_lin[::step, ::step] @ decast.LUMA_W
    o = over_lin[::step, ::step] @ decast.LUMA_W
    # Focus on mutually unsaturated mid-range pixels using gradient magnitude
    valid = (b > 0.01) & (b < 0.78) & (o > 0.01) & (o < 0.85)
    if float(valid.mean()) < 0.02:
        return 0, 0
    # Compute normalized gradients
    gb = np.abs(np.diff(b, axis=1, prepend=b[:, :1])) + np.abs(np.diff(b, axis=0, prepend=b[:1, :]))
    go = np.abs(np.diff(o, axis=1, prepend=o[:, :1])) + np.abs(np.diff(o, axis=0, prepend=o[:1, :]))
    gb *= valid
    go *= valid
    gb -= gb.mean()
    go -= go.mean()
    if float(gb.std()) < 1e-5 or float(go.std()) < 1e-5:
        return 0, 0
    # Phase correlation via FFT (fast & accurate)
    F1 = np.fft.rfft2(gb.astype(np.float32))
    F2 = np.fft.rfft2(go.astype(np.float32))
    cross = F1 * np.conj(F2)
    mag = np.abs(cross)
    corr = np.fft.irfft2(cross / np.maximum(mag, 1e-6), s=gb.shape)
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
    # Require clear peak over background noise
    if best_val < 0.08:
        return 0, 0
    return int(best_dy * step), int(best_dx * step)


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
    shifts = [[0, 0] for _ in range(n)]
    if align:
        ref = sorted_imgs[ref_idx]
        for i in range(n):
            if i == ref_idx:
                continue
            dy, dx = _estimate_shift(ref, sorted_imgs[i])
            shifts[i] = [int(dy), int(dx)]
            if dy != 0 or dx != 0:
                sorted_imgs[i] = _shift_image(sorted_imgs[i], dy, dx)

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
