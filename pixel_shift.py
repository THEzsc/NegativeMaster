"""Sony 4-Frame Pixel Shift synthesis via local JSR v9.8 (neural SR + GreenFiLM RArm)
or fast direct CFA integer-shift merge.

Default JSR v9.8 installation path (auto-detected, customizable):
  /Users/apple/Documents/Codex/2026-11-25/https-y-g-jiang-github-io/work
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import numpy as np
import rawpy
import tifffile


DEFAULT_JSR_WORK_DIR = Path(
    os.environ.get(
        "NM_JSR_WORK_DIR",
        "/Users/apple/Documents/Codex/2026-11-25/https-y-g-jiang-github-io/work",
    )
)

# Sony ILCE-7RM3A 4-frame integer pixel-shift offsets (dy, dx) relative to shot 1
SONY_PS4_SHIFTS = ((0, 0), (-1, 0), (-1, 1), (0, 1))


def jsr_status(work_dir: str | Path | None = None) -> dict:
    """Inspect local JSR v9.8 Wine + MoltenVK backend availability."""
    root = Path(work_dir).expanduser() if work_dir else DEFAULT_JSR_WORK_DIR
    wine_bin = root / "win-runtime" / "Wine Stable.app" / "Contents" / "Resources" / "wine" / "bin" / "wine"
    backend_exe = root / "JSR_V9_8_embedded_backend.exe"
    win_prefix = root / "win-prefix"
    available = wine_bin.is_file() and backend_exe.is_file() and win_prefix.is_dir()
    return dict(
        available=available,
        work_dir=str(root),
        wine_path=str(wine_bin) if wine_bin.is_file() else None,
        backend_path=str(backend_exe) if backend_exe.is_file() else None,
        prefix_path=str(win_prefix) if win_prefix.is_dir() else None,
        model_name="JSR v9.8 (wgpu-v81-fast · K4 GreenFiLM RArm)",
    )


def _write_linear_sidecar(out: Path) -> None:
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


def merge_pixel_shift_jsr(
    raw_paths: list[str | Path],
    out_path: str | Path,
    work_dir: str | Path | None = None,
    resource_mode: str = "balanced",
    timeout: int = 900,
    write_sidecar: bool = True,
) -> dict:
    """Run local JSR v9.8 embedded backend on 4 RAW frames -> 16-bit linear RGB DNG."""
    if len(raw_paths) != 4:
        raise ValueError(f"JSR 四帧多重像素转换需要 4 张 RAW，当前收到 {len(raw_paths)} 张。")
    st = jsr_status(work_dir)
    if not st["available"]:
        raise RuntimeError(
            f"未找到本地 JSR v9.8 推理环境（检查目录：{st['work_dir']}）。"
            "请确认 Wine Stable.app、JSR_V9_8_embedded_backend.exe 与 win-prefix 完整存在。"
        )
    paths = [Path(p).expanduser().resolve() for p in raw_paths]
    for p in paths:
        if not p.is_file():
            raise FileNotFoundError(f"找不到输入 RAW 文件：{p}")

    out = Path(out_path).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env["WINEPREFIX"] = st["prefix_path"]
    env["WINEDLLOVERRIDES"] = "mscoree,mshtml="
    env["WINEDEBUG"] = "-all"
    env["MVK_CONFIG_LOG_LEVEL"] = "0"
    env["WGPU_BACKEND_TYPE"] = "Vulkan"

    with tempfile.TemporaryDirectory(prefix=".nm-jsr-", dir=out.parent) as td:
        run_dir = Path(td)
        out_dir = run_dir / "jsr_out"
        out_dir.mkdir(parents=True, exist_ok=True)
        # Stage inputs via symlinks inside run_dir so Wine sees short ASCII relative names
        rel_inputs = []
        for idx, src in enumerate(paths):
            link = run_dir / f"frame_{idx}{src.suffix.lower() or '.arw'}"
            os.symlink(src, link)
            rel_inputs.append(link.name)

        cmd = [
            st["wine_path"],
            st["backend_path"],
            "--raw-frame", rel_inputs[0],
            "--raw-frame", rel_inputs[1],
            "--raw-frame", rel_inputs[2],
            "--raw-frame", rel_inputs[3],
            "--output-dir", "jsr_out",
            "--out-prefix", "JSR_K04",
            "--ref-frame", "0",
            "--resource-mode", str(resource_mode or "balanced"),
            "--low-memory",
            "--tile-rows", "64",
            "--out-chunk-rows", "128",
            "--out-dng", "on",
            "--out-tiff", "off",
            "--out-png", "off",
            "--dng-compression", "none",
        ]
        proc = subprocess.run(
            cmd,
            cwd=str(run_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        if proc.returncode != 0:
            tail = "\n".join(combined.strip().splitlines()[-12:])
            raise RuntimeError(f"JSR v9.8 推理失败（exit {proc.returncode}）：{tail}")

        dngs = sorted(out_dir.glob("*.dng"), key=lambda p: p.stat().st_size, reverse=True)
        if not dngs:
            tail = "\n".join(combined.strip().splitlines()[-10:])
            raise RuntimeError(f"JSR v9.8 未生成 DNG 输出文件：{tail}")

        produced = dngs[0]
        tmp_dst = out.parent / f".nm-jsr-final-{os.getpid()}.dng"
        shutil.move(str(produced), str(tmp_dst))
        os.replace(tmp_dst, out)

    if write_sidecar:
        _write_linear_sidecar(out)

    engine_tag = "JSR v9.8"
    for line in combined.splitlines():
        if line.startswith("SRHQ_EFFECTIVE_ENGINE|"):
            engine_tag = line.replace("SRHQ_EFFECTIVE_ENGINE|", "JSR v9.8 · ").strip()
            break

    with rawpy.imread(str(out)) as dng:
        w, h = int(dng.sizes.width), int(dng.sizes.height)
    return dict(
        ok=True,
        out=str(out),
        engine="jsr",
        engine_label=engine_tag,
        width=w,
        height=h,
        input_count=4,
    )


def merge_pixel_shift_fast(
    raw_paths: list[str | Path],
    out_path: str | Path,
    write_sidecar: bool = True,
) -> dict:
    """Direct Sony 4-frame integer Pixel Shift CFA synthesis (demosaic-free true RGB DNG)."""
    if len(raw_paths) != 4:
        raise ValueError(f"四帧像素位移直合需要 4 张 RAW，当前收到 {len(raw_paths)} 张。")
    paths = [Path(p).expanduser().resolve() for p in raw_paths]
    for p in paths:
        if not p.is_file():
            raise FileNotFoundError(f"找不到输入 RAW 文件：{p}")

    with rawpy.imread(str(paths[0])) as r0:
        vis_h, vis_w = r0.raw_image_visible.shape
        margin = 8
        height = (vis_h - 2 * margin) & ~1
        width = (vis_w - 2 * margin) & ~1
        top, left = margin, margin
        pattern0 = r0.raw_pattern.copy()
        matrix = r0.rgb_xyz_matrix[:3].copy()
        wb = np.array(r0.camera_whitebalance[:3], dtype=np.float64)
        wb = wb[1] / np.maximum(wb, 1e-6)

    result = np.zeros((height, width, 3), dtype=np.uint16)
    green_samples = np.zeros((2, height, width), dtype=np.uint16)
    coverage = np.zeros((2, 2, 4), dtype=np.uint8)

    for path, (dy, dx) in zip(paths, SONY_PS4_SHIFTS):
        with rawpy.imread(str(path)) as raw:
            pattern = raw.raw_pattern.copy()
            if not np.array_equal(pattern, pattern0):
                raise ValueError("四张 RAW 的 CFA 排列不一致，无法执行像素位移直合。")
            blacks = np.array(raw.black_level_per_channel, dtype=np.float32)
            white = float(raw.white_level)
            aligned = raw.raw_image_visible[top + dy:top + dy + height, left + dx:left + dx + width]
            for y in range(2):
                for x in range(2):
                    color = int(pattern[(y + top + dy) % 2, (x + left + dx) % 2])
                    coverage[y, x, color] += 1
                    blk = float(blacks[color])
                    sensor = aligned[y::2, x::2].astype(np.float32)
                    scaled = np.rint(np.clip((sensor - blk) / max(white - blk, 1.0), 0.0, 1.0) * 65535.0).astype(np.uint16)
                    if color in (1, 3):
                        green_samples[int(color == 3), y::2, x::2] = scaled
                    else:
                        result[y::2, x::2, color] = scaled

    if not np.all(coverage == 1):
        raise ValueError("四帧像素位移采样未完整覆盖 RGGB，请确认机身已开启 4 帧像素转换多重拍摄。")

    result[:, :, 1] = ((green_samples[0].astype(np.uint32) + green_samples[1] + 1) // 2).astype(np.uint16)

    out = Path(out_path).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    denom = 10000
    matrix_rat = tuple((int(round(float(v) * denom)), denom) for v in matrix.ravel())
    neutral = tuple((int(round(float(v) * denom)), denom) for v in wb)
    tags = [
        (271, "s", 0, "SONY", False),
        (272, "s", 0, "ILCE-7RM3A", False),
        (274, "H", 1, 1, False),
        (50706, "B", 4, (1, 4, 0, 0), False),
        (50707, "B", 4, (1, 1, 0, 0), False),
        (50708, "s", 0, "Sony Pixel Shift", False),
        (50714, "H", 1, 0, False),
        (50717, "I", 1, 65535, False),
        (50719, "I", 2, (0, 0), False),
        (50720, "I", 2, (width, height), False),
        (50721, "2i", 9, tuple(v for pair in matrix_rat for v in pair), False),
        (50728, "2I", 3, tuple(v for pair in neutral for v in pair), False),
        (50778, "H", 1, 21, False),
        (50829, "I", 4, (0, 0, height, width), False),
    ]
    fd, tmp_name = tempfile.mkstemp(prefix=".nm-ps-fast-", suffix=".dng", dir=out.parent)
    os.close(fd)
    try:
        tifffile.imwrite(
            tmp_name,
            result,
            photometric="LINEAR_RAW",
            planarconfig="CONTIG",
            rowsperstrip=128,
            metadata=None,
            extratags=tags,
            software="NegativeMaster Pixel Shift RAW Merge",
        )
        os.replace(tmp_name, out)
    finally:
        Path(tmp_name).unlink(missing_ok=True)

    if write_sidecar:
        _write_linear_sidecar(out)

    return dict(
        ok=True,
        out=str(out),
        engine="fast",
        engine_label="四帧整数像素位移直合（真 RGB 无猜色）",
        width=width,
        height=height,
        input_count=4,
    )


def merge_pixel_shift(
    raw_paths: list[str | Path],
    out_path: str | Path,
    engine: str = "jsr",
    work_dir: str | Path | None = None,
    write_sidecar: bool = True,
) -> dict:
    """Unified Pixel Shift merger: 'jsr' (local JSR v9.8 neural model) or 'fast' (direct CFA)."""
    eng = str(engine or "jsr").strip().lower()
    if eng == "fast":
        return merge_pixel_shift_fast(raw_paths, out_path, write_sidecar=write_sidecar)
    return merge_pixel_shift_jsr(raw_paths, out_path, work_dir=work_dir, write_sidecar=write_sidecar)
