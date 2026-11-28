"""32-bit float linear dual-exposure RAW fusion for 14+ stop film scanning.

Combines a normal-exposure negative capture (clean film base & shadows) with an
overexposed capture (+2 to +4 EV, clean high-density highlights) in linear sensor
transmittance space BEFORE taking -log10(T), dramatically lowering noise in the
densest film highlights and enabling true high-headroom Ultra HDR output.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import tempfile
import numpy as np
import tifffile

import decast


def _estimate_shift(base_lin, over_lin, max_shift=8):
    """Estimate small integer (dy, dx) micro-shift between two bracketed scans."""
    h, w = base_lin.shape[:2]
    step = max(1, int(np.ceil(max(h, w) / 768)))
    b = base_lin[::step, ::step] @ decast.LUMA_W
    o = over_lin[::step, ::step] @ decast.LUMA_W
    # Focus on mutually unsaturated mid-range pixels using gradient magnitude
    valid = (b > 0.03) & (b < 0.70) & (o > 0.03) & (o < 0.85)
    if float(valid.mean()) < 0.05:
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


def fuse_linear_brackets(img_a, img_b, align=True):
    """Fuse two linear float32 [0,1] captures of the same negative into one high-SNR linear frame.

    Automatically identifies which input is the normal (darker) capture and which is
    the overexposed (brighter) capture, measures the true linear exposure ratio k,
    optionally aligns small shutter vibrations, and smoothly blends over/k in dense
    film regions with base in bright film-base regions.

    Returns (merged_float32, stats_dict).
    """
    a = np.ascontiguousarray(img_a, dtype=np.float32)
    b = np.ascontiguousarray(img_b, dtype=np.float32)
    if a.shape != b.shape or a.ndim != 3 or a.shape[2] != 3:
        raise ValueError(f"两张照片尺寸不一致，无法双曝光融合：{a.shape} vs {b.shape}")

    med_a = float(np.median(decast.stats_view(a, 512)))
    med_b = float(np.median(decast.stats_view(b, 512)))
    if med_a <= med_b:
        base, over, swapped = a, b, False
    else:
        base, over, swapped = b, a, True

    dy, dx = (0, 0)
    if align:
        dy, dx = _estimate_shift(base, over)
        if dy != 0 or dx != 0:
            over = _shift_image(over, dy, dx)

    # Measure exact linear exposure ratio k = median(over / base) in safe overlap zone
    sb = decast.stats_view(base, 640).reshape(-1, 3)
    so = decast.stats_view(over, 640).reshape(-1, 3)
    mask = (sb > 0.025) & (sb < 0.45) & (so > 0.04) & (so < 0.82)
    ratios = []
    for c in range(3):
        mc = mask[:, c]
        if int(mc.sum()) >= 64:
            ratios.append(float(np.median(so[mc, c] / sb[mc, c])))
    if ratios:
        k = float(np.median(ratios))
    else:
        k = max(med_b, med_a) / max(min(med_a, med_b), 1e-4)
    k = float(np.clip(k, 1.05, 64.0))
    ev_delta = float(np.log2(k))

    # Smooth linear variance-weighted fusion (processed in strips to limit RAM)
    lo_clip = np.float32(0.72)
    hi_clip = np.float32(0.90)
    inv_span = np.float32(1.0 / (0.90 - 0.72))
    inv_k = np.float32(1.0 / k)
    zero, one = np.float32(0.0), np.float32(1.0)
    three, two = np.float32(3.0), np.float32(2.0)

    merged = np.empty_like(base)
    h = base.shape[0]
    strip = 256 if base.size > 1_500_000 else h
    over_used_px = 0
    total_px = h * base.shape[1]
    for start in range(0, h, strip):
        stop = min(start + strip, h)
        tb = base[start:stop]
        to = over[start:stop]
        mx = np.maximum(np.maximum(to[..., 0], to[..., 1]), to[..., 2])
        t = np.clip((mx - lo_clip) * inv_span, zero, one)
        # w = 1 when over is clean (dense negative highlights), 0 when over approaches saturation
        w = one - t * t * (three - two * t)
        over_used_px += int((w > np.float32(0.5)).sum())
        w3 = w[..., None]
        merged[start:stop] = w3 * (to * inv_k) + (one - w3) * tb

    np.clip(merged, np.float32(1e-6), one, out=merged)
    stats = dict(
        exposure_ratio=round(k, 4),
        measured_ev=round(ev_delta, 2),
        swapped_order=swapped,
        align_shift=[int(dy), int(dx)],
        over_coverage=round(over_used_px / max(total_px, 1), 3),
    )
    return merged, stats


def merge_dual_exposure_files(path_a, path_b, out_path, align=True,
                              raw_denoise=False, no_camera_wb=False, no_autorotate=False,
                              input_gamma="srgb", write_sidecar=True):
    """Load two bracketed RAW/image files, fuse in linear space, write 32-bit float TIFF."""
    opts = argparse.Namespace(
        raw_denoise=bool(raw_denoise),
        no_camera_wb=bool(no_camera_wb),
        no_autorotate=bool(no_autorotate),
        input_gamma=input_gamma,
    )
    lin_a, _ = decast.load_image(str(path_a), opts)
    lin_b, _ = decast.load_image(str(path_b), opts)
    merged, stats = fuse_linear_brackets(lin_a, lin_b, align=align)
    del lin_a, lin_b

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".nm-hdr-merge-", suffix=out.suffix or ".tif", dir=out.parent)
    os.close(fd)
    try:
        tifffile.imwrite(
            tmp_name,
            np.ascontiguousarray(merged, dtype=np.float32),
            photometric="rgb",
            compression="zlib",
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
            data = dict(P=p, curFmt="free", orient="land", geometrySource="manual")
            sc = Path(gui.sidecar_path(str(out)))
            tmp_sc = sc.with_suffix(".tmp")
            tmp_sc.write_text(gui._data_to_xml(data, str(out)), encoding="utf-8")
            tmp_sc.replace(sc)
        except Exception:
            pass

    stats["out"] = str(out)
    stats["width"] = int(merged.shape[1])
    stats["height"] = int(merged.shape[0])
    return stats
