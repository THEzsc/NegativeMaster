"""SD-card roll auto-clustering, batch HDR merging, and QC contact sheet generator.

Scans a folder of bracketed RAW captures (e.g. Sony AEB -3/0/+3 EV, 2-shot manual
brackets, equal-exposure noise stacks, pixel-shift bursts, or standalone frames),
uses EXIF shutter/EV + center-60% interior gradient correlation (immune to static
film-holder borders) to cluster scenes cleanly and flag aborted/duplicate bursts
without ever modifying or deleting original files.
"""

from __future__ import annotations

import argparse
import gc
import io
import os
from pathlib import Path
import time
import numpy as np
from PIL import Image, ImageDraw

import decast
import hdr_merge


def _read_raw_meta(path: Path):
    """Extract capture timestamp, shutter seconds, EV bias, ISO, center-60% gradient, and R/B ratio."""
    import piexif
    import rawpy

    jpg_p = path.with_suffix(".JPG")
    if not jpg_p.exists():
        jpg_p = path.with_suffix(".jpg")

    thumb_bytes = None
    has_jpg = jpg_p.exists()
    if has_jpg:
        ex = piexif.load(str(jpg_p))
        im = Image.open(jpg_p).convert("RGB")
    else:
        with rawpy.imread(str(path)) as raw:
            th = raw.extract_thumb()
            thumb_bytes = th.data
        ex = piexif.load(thumb_bytes)
        im = Image.open(io.BytesIO(thumb_bytes)).convert("RGB")

    exif_d = ex.get("Exif") or {}
    dt_s = exif_d.get(piexif.ExifIFD.DateTimeOriginal, b"")
    if isinstance(dt_s, bytes):
        dt_s = dt_s.decode("ascii", "ignore")
    ts = 0.0
    if dt_s:
        try:
            ts = float(time.mktime(time.strptime(dt_s, "%Y:%m:%d %H:%M:%S")))
        except Exception:
            ts = 0.0
    if ts <= 0.0:
        ts = float(path.stat().st_mtime)

    et = exif_d.get(piexif.ExifIFD.ExposureTime, (0, 1))
    shutter = float(et[0]) / float(max(et[1], 1)) if isinstance(et, tuple) and len(et) == 2 else 0.0
    eb = exif_d.get(piexif.ExifIFD.ExposureBiasValue, (0, 1))
    ev_bias = float(eb[0]) / float(max(eb[1], 1)) if isinstance(eb, tuple) and len(eb) == 2 else 0.0
    iso = exif_d.get(piexif.ExifIFD.ISOSpeedRatings, 0)
    if isinstance(iso, (list, tuple)):
        iso = int(iso[0]) if iso else 0
    else:
        iso = int(iso or 0)

    # Center 60% interior gradient fingerprint (avoids identical static film-holder borders)
    small = im.resize((320, 213), Image.Resampling.BILINEAR)
    rgb = np.asarray(small, dtype=np.float32) / 255.0
    h, w = rgb.shape[:2]
    crop_rgb = rgb[int(h * 0.20) : int(h * 0.80), int(w * 0.20) : int(w * 0.80)]
    rb_ratio = float(crop_rgb[..., 0].mean() / max(float(crop_rgb[..., 2].mean()), 1e-4))
    gray = crop_rgb @ decast.LUMA_W
    g = np.abs(np.diff(gray, axis=1, prepend=gray[:, :1])) + np.abs(np.diff(gray, axis=0, prepend=gray[:1, :]))
    g -= g.mean()
    g /= (float(np.linalg.norm(g)) + 1e-8)

    return dict(
        path=str(path),
        name=path.name,
        ts=ts,
        shutter=shutter,
        ev_bias=round(ev_bias, 2),
        iso=iso,
        has_jpg=has_jpg,
        rb_ratio=round(rb_ratio, 3),
        grad=g,
    )


def _shutter_ev_diff(s1: float, s2: float) -> float:
    if s1 <= 0 or s2 <= 0:
        return 0.0
    return abs(float(np.log2(s1 / s2)))


def _grad_corr(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.sum(a * b))


def scan_hdr_groups(directory: str) -> dict:
    """Scan a directory of RAW files and cluster them into HDR merge groups + duplicate flags."""
    root = Path(directory)
    if not root.is_dir():
        raise ValueError(f"目录不存在：{directory}")

    raw_files = sorted(
        p for p in root.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in decast.RAW_EXTS
    )
    if not raw_files:
        return dict(ok=True, directory=str(root), total_raws=0, detected_mode="bw", groups=[])

    items = [_read_raw_meta(p) for p in raw_files]

    # Detect roll film type (orange-masked color negative typically has R/B > 1.25)
    med_rb = float(np.median([it["rb_ratio"] for it in items]))
    detected_mode = "color" if med_rb >= 1.22 else "bw"

    # Step 1: Partition into raw scene/burst clusters
    raw_groups = []
    i = 0
    n = len(items)
    while i < n:
        # Case A: Clean 3-shot camera AEB triplet (0 / -3 / +3 or 3 distinct EV biases within <= 12s)
        if i + 2 < n:
            evs = {items[i]["ev_bias"], items[i + 1]["ev_bias"], items[i + 2]["ev_bias"]}
            dt1 = abs(items[i + 1]["ts"] - items[i]["ts"])
            dt2 = abs(items[i + 2]["ts"] - items[i + 1]["ts"])
            if len(evs) == 3 and dt1 <= 15 and dt2 <= 15:
                raw_groups.append(dict(kind="3shot_aeb", items=items[i : i + 3]))
                i += 3
                continue

        # Case B: 4-shot Pixel Shift Multi Shooting (4 identical exposures, ~1-4s apart, usually no JPG)
        if i + 3 < n:
            seg4 = items[i : i + 4]
            dts = [abs(seg4[k + 1]["ts"] - seg4[k]["ts"]) for k in range(3)]
            ev_diffs = [_shutter_ev_diff(seg4[k]["shutter"], seg4[0]["shutter"]) for k in range(1, 4)]
            corrs = [_grad_corr(seg4[k]["grad"], seg4[0]["grad"]) for k in range(1, 4)]
            if max(dts) <= 6 and max(ev_diffs) < 0.15 and min(corrs) >= 0.90 and not any(x["has_jpg"] for x in seg4):
                raw_groups.append(dict(kind="pixel_shift", items=seg4))
                i += 4
                continue

        # Case C: Group consecutive shots of the SAME scene (same center-60% interior or bracket step)
        cluster = [items[i]]
        j = i + 1
        while j < n and len(cluster) < 4:
            dt = abs(items[j]["ts"] - cluster[-1]["ts"])
            corr = _grad_corr(items[j]["grad"], cluster[0]["grad"])
            ev_d = _shutter_ev_diff(items[j]["shutter"], cluster[0]["shutter"])
            # Stop if next shot starts a brand-new 3-shot AEB triplet!
            if j + 2 < n:
                nxt_evs = {items[j]["ev_bias"], items[j + 1]["ev_bias"], items[j + 2]["ev_bias"]}
                if len(nxt_evs) == 3 and abs(items[j + 1]["ts"] - items[j]["ts"]) <= 15 and abs(items[j + 2]["ts"] - items[j + 1]["ts"]) <= 15:
                    break
            same_scene = (corr >= 0.72 and dt <= 25) or (corr >= 0.62 and ev_d >= 1.5 and dt <= 18)
            if not same_scene:
                break
            cluster.append(items[j])
            j += 1

        if len(cluster) == 1:
            raw_groups.append(dict(kind="single", items=cluster))
        else:
            shutters = [c["shutter"] for c in cluster if c["shutter"] > 0]
            span = float(np.log2(max(shutters) / min(shutters))) if len(shutters) >= 2 and min(shutters) > 0 else 0.0
            if span >= 0.8:
                kind = "3shot_bracket" if len(cluster) >= 3 else "2shot_bracket"
            else:
                kind = "equal_stack"
            raw_groups.append(dict(kind=kind, items=cluster))
        i = j

    # Step 2: Detect duplicate / aborted adjacent bursts of the SAME scene
    # Prefer the group with larger EV span (or more exposures); mark duplicate as included=False
    groups_out = []
    for idx, grp in enumerate(raw_groups):
        its = grp["items"]
        shutters = [c["shutter"] for c in its if c["shutter"] > 0]
        ev_span = round(float(np.log2(max(shutters) / min(shutters))), 2) if len(shutters) >= 2 and min(shutters) > 0 else 0.0
        # Anchor grad = middle exposure (closest to ev_bias==0)
        anchor = min(its, key=lambda x: abs(x["ev_bias"]))
        groups_out.append(dict(
            index=idx + 1,
            kind=grp["kind"],
            files=[x["name"] for x in its],
            paths=[x["path"] for x in its],
            ev_span=ev_span,
            included=(grp["kind"] in ("3shot_aeb", "3shot_bracket", "2shot_bracket", "equal_stack")),
            duplicate_of=None,
            note="",
            _anchor_grad=anchor["grad"],
            _score=(ev_span * 2.0 + len(its)),
        ))

    for idx in range(len(groups_out)):
        g_cur = groups_out[idx]
        # Compare with immediate next group (aborted burst before full AEB, or repeated AEB burst)
        if idx + 1 < len(groups_out):
            g_nxt = groups_out[idx + 1]
            c = _grad_corr(g_cur["_anchor_grad"], g_nxt["_anchor_grad"])
            if c >= 0.82:
                # Keep the stronger group; mark the weaker (or later if tied) as duplicate
                if g_nxt["_score"] > g_cur["_score"] + 0.5:
                    g_cur["included"] = False
                    g_cur["duplicate_of"] = g_nxt["index"]
                    g_cur["note"] = f"与第 {g_nxt['index']} 组同画面（相关性 {c:.2f}），疑似中断试拍，默认跳过"
                else:
                    g_nxt["included"] = False
                    g_nxt["duplicate_of"] = g_cur["index"]
                    g_nxt["note"] = f"与第 {g_cur['index']} 组同画面（相关性 {c:.2f}），疑似重复连拍，默认跳过"

        if g_cur["kind"] == "pixel_shift" and not g_cur["note"]:
            g_cur["note"] = "4 张同曝光像素位移序列，默认跳过 HDR 曝光合并"
        elif g_cur["kind"] == "single" and not g_cur["note"]:
            g_cur["note"] = "独立单拍（非包围），可按需勾选转为线性 TIFF"

    for g in groups_out:
        g.pop("_anchor_grad", None)
        g.pop("_score", None)

    return dict(
        ok=True,
        directory=str(root),
        total_raws=len(raw_files),
        detected_mode=detected_mode,
        median_rb=round(med_rb, 3),
        groups=groups_out,
    )


def merge_hdr_group(paths, out_dir, seq_index: int, mode="bw", align=True, compress=True) -> dict:
    """Merge a single clustered group (1, 2, 3, or N RAW files) into a 32-bit float linear TIFF."""
    in_paths = [Path(p) for p in paths]
    if not in_paths:
        raise ValueError("空分组，无法合成")
    out_root = Path(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    first_stem = in_paths[0].stem
    last_tail = in_paths[-1].stem.replace("TZP", "").replace("Scan_", "")
    if len(in_paths) == 1:
        out_name = f"{seq_index:02d}_{first_stem}_lin.tif"
    else:
        out_name = f"{seq_index:02d}_{first_stem}-{last_tail}_hdr.tif"
    out_path = out_root / out_name

    t0 = time.time()
    if len(in_paths) == 1:
        opts = argparse.Namespace(raw_denoise=False, no_camera_wb=False, no_autorotate=False, input_gamma="srgb")
        lin = decast.load_image(str(in_paths[0]), opts)[0]
        hdr_merge._write_merged_tiff_and_sidecar(
            lin, out_path, write_sidecar=True, compress=compress, mode=mode
        )
        st = dict(
            out=str(out_path),
            width=int(lin.shape[1]),
            height=int(lin.shape[0]),
            input_count=1,
            measured_ev=0.0,
            align_shifts=[[0, 0]],
        )
        del lin
    else:
        st = hdr_merge.merge_multi_exposure_files(
            in_paths, out_path, align=align, write_sidecar=True, compress=compress, mode=mode
        )
    gc.collect()
    st["ok"] = True
    st["elapsed_s"] = round(time.time() - t0, 2)
    st["size_mb"] = round(out_path.stat().st_size / 1e6, 2)
    return st


def write_batch_manifest(out_dir, merged_rows, skipped_rows=None, mode="bw") -> str:
    """Write a human-readable 合成清单.txt inside out_dir."""
    out_root = Path(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    lines = [
        f"输出目录: {out_root}",
        f"输出模式: 32-bit float 线性 TIFF (zlib 无损压缩) + .decast.xml (input_gamma=linear, mode={mode})",
        f"合成张数: {len(merged_rows)} 张",
        "",
        "序号 | 输出文件 | 类型 | 源 RAW 文件 | 实测 EV 跨度 | 像素对齐偏移 | 大小(MB)",
        "-" * 96,
    ]
    for idx, row in enumerate(merged_rows, start=1):
        lines.append(
            f"{idx:02d} | {Path(row['out']).name} | {row.get('kind', 'hdr'):13s} | "
            f"{', '.join(row.get('files', []))} | {float(row.get('measured_ev', 0.0)):4.2f} EV | "
            f"{row.get('align_shifts', [[0, 0]])} | {float(row.get('size_mb', 0.0)):5.1f} MB"
        )
    if skipped_rows:
        lines.append("")
        lines.append("跳过的重复/试拍分组（原始文件均未修改或删除）：")
        for sk in skipped_rows:
            lines.append(f"  - {', '.join(sk.get('files', []))}: {sk.get('note', '已跳过')}")
    manifest_path = out_root / "合成清单.txt"
    manifest_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(manifest_path)


def generate_qc_contact_sheet(paths, out_path, params_loader, cols=4, tile_w=560, tile_h=440) -> dict:
    """Render a labeled visual QC contact sheet for a list of roll frames using their current sidecars."""
    if not paths:
        raise ValueError("没有可生成质检接触印相的照片")
    n = len(paths)
    cols = max(1, min(int(cols), n))
    rows = int(np.ceil(n / cols))
    sheet = Image.new("RGB", (cols * tile_w, rows * tile_h), (22, 22, 22))
    rendered = 0
    for idx, path in enumerate(paths):
        p = dict(params_loader(path))
        opts = argparse.Namespace(**p)
        opts.preview_max_side = 1000
        lin, _ = decast.load_image(str(path), opts)
        pos = decast.convert_negative(lin, opts)
        lum = decast.stats_view(pos, 256) @ decast.LUMA_W
        q = [float(v) for v in np.percentile(lum, [2, 50, 98])]
        im = Image.fromarray((np.clip(pos, 0, 1) * 255).astype(np.uint8))
        im.thumbnail((tile_w - 14, tile_h - 34), Image.Resampling.LANCZOS)
        c, rr = idx % cols, idx // cols
        px = c * tile_w + (tile_w - im.width) // 2
        py = rr * tile_h + 26 + (tile_h - 34 - im.height) // 2
        sheet.paste(im, (px, py))
        name = Path(path).name
        rot = int(p.get("rotate", 0) or 0)
        ang = float(p.get("level_angle", 0.0) or 0.0)
        fl = str(p.get("flip", "none") or "none")
        label = f"#{idx+1:02d} {name[:20]} | {rot}°/{fl} {ang:+.1f}° q=[{q[0]:.2f},{q[1]:.2f},{q[2]:.2f}]"
        ImageDraw.Draw(sheet).text((c * tile_w + 8, rr * tile_h + 6), label, fill=(180, 255, 180))
        rendered += 1
        del lin, pos

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out, format="JPEG", quality=92)
    gc.collect()
    return dict(ok=True, out=str(out), count=rendered, width=sheet.width, height=sheet.height)
