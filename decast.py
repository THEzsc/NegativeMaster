#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
decast.py —— 胶片翻拍负片「去色罩 + 反转」工具

把翻拍（数码相机拍摄）彩色负片得到的文件，自动去掉橙色色罩（orange mask）、
反转为正片，并做白平衡 / 色阶 / 影调处理。

支持输入：
  - 相机 RAW：.ARW .ARQ .CR2 .CR3 .NEF .RAF .DNG .RW2 等（需 rawpy）
  - 普通图像：.tif .tiff .png .jpg .jpeg

核心原理（按通道在「密度/对数」空间做反转与归一化）：
  1. 读入并转成线性 RGB（透过率），值域 (0,1]。
  2. 转成密度 D = -log10(透过率)。负片越亮(透光多)→密度越小；场景越亮→负片越密→D越大。
  3. 橙色色罩在密度空间里相当于「每个通道一个固定加性偏移」。
     对每个通道各自减去黑点(对应片基/色罩)、除以白黑点差，
     就能同时完成：去色罩 + 反转 + 通道白平衡 + 拉对比。
  4. 黑点白点用百分位自动估计；也可以用 --base-rect 指定片基区域来精确锚定色罩。
  5. 最后做可选的灰世界白平衡、gamma、对比度 S 曲线，输出 8/16bit。

用法示例：
  # 单张 RAW
  ./run.sh -i "../2026-07-01 3252 翻拍/TZP06733.ARW" -o out.tif

  # 批量处理一个文件夹里的所有 tif，输出到 positives/
  ./run.sh -i "../某文件夹" -o positives --recursive

  # 用片基矩形精确去色罩（x,y,w,h，像素坐标，取一块没有影像的橙色片基）
  ./run.sh -i neg.tif -o pos.tif --base-rect 50,50,200,200
"""

import argparse
import json
import os
import sys
import numpy as np
from PIL import Image

Image.MAX_IMAGE_PIXELS = None  # 翻拍文件像素很大，关掉解压炸弹保护上限

RAW_EXTS = {".arw", ".arq", ".cr2", ".cr3", ".nef", ".raf", ".dng", ".rw2",
            ".orf", ".pef", ".srw", ".raw", ".3fr", ".iiq"}
IMG_EXTS = {".tif", ".tiff", ".png", ".jpg", ".jpeg", ".bmp", ".webp"}

try:
    import rawpy
    HAVE_RAWPY = True
except Exception:
    HAVE_RAWPY = False

try:
    import decast_accel
except Exception:
    decast_accel = None

# 亮度权重（BT.601，与本文件其余部分保持一致）
LUMA_W = np.array([0.299, 0.587, 0.114], dtype=np.float32)


# --------------------------------------------------------------------------- #
# 预设：把常用色调参数存成 JSON，CLI 与 gui.py 共用
# --------------------------------------------------------------------------- #
PRESET_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "presets")
# 预设里保存的键（只存「色调相关」参数，不存输入输出路径等）
PRESET_KEYS = ("black_pct", "white_pct", "wb", "gamma", "contrast",
               "saturation", "temp", "tint", "sharpen", "sharpen_radius",
               "denoise", "luma_denoise", "mode",
               # 高级物理去色罩与电影感影调
               "dye_unmix", "auto_crossover", "filmic_rolloff",
               # LR 风格精调（曝光/高光阴影/白黑场、曲线、HSL、鲜艳度、晕影）
               "exposure", "highlights", "shadows", "whites", "blacks",
               "curve", "curve_r", "curve_g", "curve_b",
               "hsl", "vibrance", "vignette")


def list_presets():
    """列出 presets/ 目录下所有预设名（不含扩展名），按名字排序。"""
    if not os.path.isdir(PRESET_DIR):
        return []
    return sorted(os.path.splitext(n)[0] for n in os.listdir(PRESET_DIR)
                  if n.lower().endswith(".json"))


def load_preset(name):
    """读取一个预设，返回参数字典（只含 PRESET_KEYS 里认识的键）。"""
    path = os.path.join(PRESET_DIR, name + ".json")
    with open(path, "r", encoding="utf-8") as f:
        d = json.load(f)
    return {k: v for k, v in d.items() if k in PRESET_KEYS}


def save_preset(name, d):
    """把参数字典存成预设 JSON，返回文件路径。多余的键会被过滤掉。"""
    os.makedirs(PRESET_DIR, exist_ok=True)
    path = os.path.join(PRESET_DIR, name + ".json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({k: d[k] for k in PRESET_KEYS if k in d}, f,
                  ensure_ascii=False, indent=2)
    return path


# --------------------------------------------------------------------------- #
# 读取
# --------------------------------------------------------------------------- #
def srgb_to_linear(x):
    """sRGB EOTF：编码值 -> 线性光。x 为 [0,1] float。"""
    a = 0.055
    return np.where(x <= 0.04045, x / 12.92,
                    (np.maximum(x + a, 0) / (1 + a)) ** 2.4)


def load_image(path, args):
    """返回 (linear_rgb float32 [0,1] HxWx3, was_raw bool)。"""
    ext = os.path.splitext(path)[1].lower()

    if ext in RAW_EXTS:
        if not HAVE_RAWPY:
            raise RuntimeError(
                f"需要 rawpy 才能读取 RAW 文件 {path}。请先安装：pip install rawpy")
        with rawpy.imread(path) as raw:
            # 线性输出（gamma=1）、不自动提亮、16bit。
            # 用相机白平衡只是给一个相对正常的起点；后面按通道归一化会再校正。
            pp = dict(
                gamma=(1, 1),
                no_auto_bright=True,
                output_bps=16,
                use_camera_wb=not args.no_camera_wb,
                use_auto_wb=False,
                output_color=rawpy.ColorSpace.sRGB,
                user_flip=0 if args.no_autorotate else -1,
            )
            if args.raw_denoise:
                # RAW 阶段的 FBDD 降噪，反转前就先压一遍传感器噪声
                pp["fbdd_noise_reduction"] = rawpy.FBDDNoiseReductionMode.Full
            preview_side = getattr(args, 'preview_max_side', 0)
            if preview_side > 0:
                pp['half_size'] = True
                args._preview_original_side = max(raw.sizes.height, raw.sizes.width)
            rgb16 = raw.postprocess(**pp)
        lin = rgb16.astype(np.float32) / 65535.0
        if preview_side > 0:
            lin = _resize_long_edge(lin, preview_side)
        return lin, True

    if ext in IMG_EXTS:
        # Pillow converts RGB 16-bit TIFF to RGB 8-bit on read. Preserve the
        # original samples: small transmittance errors grow after -log10().
        if ext in (".tif", ".tiff"):
            import tifffile
            with tifffile.TiffFile(path) as tif:
                series = tif.series[0]
                page = tif.pages[0]
                if page.photometric.name in ("RGB", "MINISBLACK", "MINISWHITE"):
                    arr = series.asarray()
                    if arr.ndim == 3 and "S" in series.axes:
                        arr = np.moveaxis(arr, series.axes.index("S"), -1)
                    if page.photometric.name == "MINISWHITE":
                        peak = np.iinfo(arr.dtype).max if arr.dtype.kind == "u" else 1.0
                        arr = peak - arr
                else:
                    with Image.open(path) as im:
                        arr = np.asarray(im.convert("RGB"))
        else:
            with Image.open(path) as im:
                if im.mode not in ("RGB", "RGBA", "L", "LA", "I", "I;16", "F"):
                    im = im.convert("RGB")
                arr = np.asarray(im)
        if arr.ndim == 2:  # 灰度 -> 复制成三通道
            arr = np.stack([arr] * 3, axis=-1)
        if arr.ndim != 3 or arr.shape[-1] not in (2, 3, 4):
            raise ValueError("需要单幅灰度或 RGB 图像，不支持多页/多维图像")
        if arr.shape[-1] == 2:  # 灰度 + alpha
            arr = np.repeat(arr[..., :1], 3, axis=-1)
        if arr.shape[-1] == 4:  # 去 alpha
            arr = arr[..., :3]
        if arr.dtype.kind == "u":
            maxv = float(np.iinfo(arr.dtype).max)
        elif arr.dtype.kind == "f":
            maxv = 1.0  # floating TIFF values are normalized transmittance
        elif arr.dtype.kind == "i" and arr.min() >= 0 and arr.max() <= 65535:
            maxv = 65535.0  # Pillow may expose 16-bit PNG as mode I
        else:
            raise ValueError("图像必须使用无符号整数或归一化浮点 RGB 数据")
        enc = arr.astype(np.float32) / maxv
        if not np.isfinite(enc).all():
            raise ValueError("图像包含 NaN 或无穷值，无法计算胶片密度")
        enc = np.clip(enc, 0.0, 1.0)
        # 普通图像默认按 sRGB 反伽马回到线性，使密度运算正确
        if args.input_gamma == "srgb":
            lin = srgb_to_linear(enc)
        elif args.input_gamma == "linear":
            lin = enc
        else:
            input_gamma = float(args.input_gamma)
            if not np.isfinite(input_gamma) or input_gamma <= 0:
                raise ValueError("输入 gamma 必须是正有限数、srgb 或 linear")
            lin = np.power(enc, input_gamma)
        preview_side = getattr(args, 'preview_max_side', 0)
        if preview_side > 0:
            args._preview_original_side = max(lin.shape[:2])
            lin = _resize_long_edge(lin, preview_side)
        return lin.astype(np.float32), False

    raise RuntimeError(f"不支持的文件类型：{ext}")


# --------------------------------------------------------------------------- #
# 明度与色度降噪
# --------------------------------------------------------------------------- #
def _box1d(x, r, axis):
    k = 2 * r + 1
    pad = [(r, r) if a == axis else (0, 0) for a in range(x.ndim)]
    xp = np.pad(x, pad, mode="edge")
    n = x.shape[axis]
    # Fast direct sliding sum for small radii (avoids float64 cumsum + concat).
    if r == 1:
        s0 = [slice(None)] * x.ndim
        s1 = [slice(None)] * x.ndim
        s2 = [slice(None)] * x.ndim
        s0[axis] = slice(0, n)
        s1[axis] = slice(1, n + 1)
        s2[axis] = slice(2, n + 2)
        out = xp[tuple(s0)] + xp[tuple(s1)]
        out += xp[tuple(s2)]
        out *= np.asarray(1.0 / 3.0, dtype=out.dtype)
        return out
    if r == 2:
        slices = []
        for offset in range(5):
            sl = [slice(None)] * x.ndim
            sl[axis] = slice(offset, offset + n)
            slices.append(tuple(sl))
        out = xp[slices[0]] + xp[slices[1]]
        out += xp[slices[2]]
        out += xp[slices[3]]
        out += xp[slices[4]]
        out *= np.asarray(0.2, dtype=out.dtype)
        return out
    cs = np.cumsum(xp, axis=axis, dtype=np.float64)
    out = np.empty(x.shape, dtype=np.float64)
    hi = [slice(None)] * x.ndim
    lo = [slice(None)] * x.ndim
    dst = [slice(None)] * x.ndim
    hi[axis] = k - 1
    dst[axis] = 0
    out[tuple(dst)] = cs[tuple(hi)]
    if n > 1:
        hi[axis] = slice(k, k + n - 1)
        lo[axis] = slice(0, n - 1)
        dst[axis] = slice(1, n)
        np.subtract(cs[tuple(hi)], cs[tuple(lo)], out=out[tuple(dst)])
    out *= (1.0 / k)
    return out.astype(x.dtype, copy=False)


def box_blur(x, r):
    if r < 1:
        return x
    return _box1d(_box1d(x, r, 0), r, 1)


def build_ref_cdf(ref, nbins=512):
    """由参照图（[0,1] HxWx3）建立每通道 CDF，供直方图匹配用。"""
    edges = np.linspace(0, 1, nbins + 1)
    centers = (edges[:-1] + edges[1:]) / 2
    cdfs = []
    for c in range(3):
        hist, _ = np.histogram(ref[..., c].ravel(), edges)
        cdf = np.cumsum(hist).astype(np.float64)
        cdf /= max(cdf[-1], 1.0)
        cdfs.append(cdf)
    return centers, cdfs


def hist_match(P, centers, ref_cdfs, nbins=512):
    """把 P 每个通道的分布映射到参照 CDF（转移参照的色调与色彩）。"""
    edges = np.linspace(0, 1, nbins + 1)
    src_centers = (edges[:-1] + edges[1:]) / 2
    view = stats_view(P)  # 下采样求源 CDF，够用且快
    out = np.empty_like(P)
    for c in range(3):
        hist, _ = np.histogram(view[..., c].ravel(), edges)
        scdf = np.cumsum(hist).astype(np.float64)
        scdf /= max(scdf[-1], 1.0)
        s_at = np.interp(P[..., c], src_centers, scdf)
        out[..., c] = np.interp(s_at, ref_cdfs[c], centers)
    return np.clip(out, 0.0, 1.0)


def saturation_adjust(P, s):
    """在亮度轴上缩放色度调整饱和度（s<1 降饱和，s>1 增）。"""
    if abs(s - 1.0) < 1e-3:
        return P
    sf = np.float32(s)
    Y = (P @ LUMA_W.astype(P.dtype))[..., None]
    out = P - Y
    out *= sf
    out += Y
    np.clip(out, np.float32(0.0), np.float32(1.0), out=out)
    return out


def chroma_denoise(P, radius):
    """在亮度/色度空间给色度做模糊，去掉彩色颗粒，亮度细节原样保留。"""
    radius = int(radius)
    if radius < 1:
        return P
    if decast_accel is not None and decast_accel.AVAILABLE:
        fast = decast_accel.chroma_denoise(P, radius)
        if fast is not None:
            return fast
    height = P.shape[0]
    w0, w1, w2 = np.float32(0.299), np.float32(0.587), np.float32(0.114)
    inv_w1 = np.float32(1.0 / 0.587)
    R, G, B = P[..., 0], P[..., 1], P[..., 2]
    Y = w0 * R + w1 * G + w2 * B
    Pr = box_blur(R - Y, radius)
    Pb = box_blur(B - Y, radius)
    R2 = Y + Pr
    B2 = Y + Pb
    G2 = (Y - w0 * R2 - w2 * B2) * inv_w1
    return np.clip(np.stack([R2, G2, B2], axis=-1), np.float32(0.0), np.float32(1.0))


def luminance_denoise(P, amount, scale=1.0):
    """按局部亮度方差抑制颗粒，减少轮廓处的模糊。amount 范围为 0–100。"""
    amount = float(amount or 0)
    if not np.isfinite(amount) or amount <= 0:
        return P
    support = 2.0 * float(np.clip(scale, 0.0, 1.0))
    if support <= 0:
        return P
    radius = max(1, int(np.floor(support + 0.5)))
    strength_f = min(amount, 100.0) / 100.0 * min(support, 1.0)
    if decast_accel is not None and decast_accel.AVAILABLE:
        fast = decast_accel.luma_denoise(P, radius, strength_f)
        if fast is not None:
            return fast
    strength = np.float32(strength_f)
    noise_variance = np.float32(0.05 ** 2)
    luma_w = LUMA_W.astype(P.dtype)
    result = np.empty_like(P)

    # Process strips with overlapping neighborhoods to bound full-resolution RAM.
    height = P.shape[0]
    for start in range(0, height, 256):
        stop = min(start + 256, height)
        halo_start = max(start - radius, 0)
        halo_stop = min(stop + radius, height)
        interior = slice(start - halo_start, stop - halo_start)
        tile = P[halo_start:halo_stop]
        luma = tile @ luma_w
        mean = box_blur(luma, radius)[interior]
        mean_square = box_blur(luma * luma, radius)[interior]
        variance = mean_square - mean * mean
        np.maximum(variance, np.float32(0.0), out=variance)
        # weight = strength * noise_variance / (variance + noise_variance)
        variance += noise_variance
        delta = mean - luma[interior]
        delta *= (strength * noise_variance)
        delta /= variance
        center = tile[interior]
        # A common RGB offset keeps color differences constant, even near saturation.
        cmin = np.minimum(np.minimum(center[..., 0], center[..., 1]), center[..., 2])
        cmax = np.maximum(np.maximum(center[..., 0], center[..., 1]), center[..., 2])
        np.clip(delta, -cmin, np.float32(1.0) - cmax, out=delta)
        np.add(center, delta[..., None], out=result[start:stop])

    return result


def apply_temp_tint(P, temp, tint):
    """色温/色调微调（在反转后的线性正片上做通道乘法）。

    temp: -100~100。>0 偏暖（R 增、B 减），<0 偏冷（R 减、B 增）。
    tint: -100~100。>0 偏品红（G 减），<0 偏绿（G 增）。
    三个通道增益按均值归一，避免整体曝光漂移。
    注意：--match（直方图匹配）模式下该调整会被跳过，因为匹配会
    直接把色调映射到参照图，再叠 temp/tint 没有意义。
    """
    if abs(temp) < 1e-3 and abs(tint) < 1e-3:
        return P
    t = float(np.clip(temp, -100.0, 100.0)) / 100.0
    ti = float(np.clip(tint, -100.0, 100.0)) / 100.0
    k = 0.3  # 满档时通道最大偏移 30%
    gains = np.array([1.0 + k * t, 1.0 - k * ti, 1.0 - k * t], dtype=np.float32)
    gains /= gains.mean()  # 均值归一，保持整体曝光
    out = P * gains
    np.clip(out, np.float32(0.0), np.float32(1.0), out=out)
    return out


def unsharp_luma(P, amount, radius):
    """只对亮度 Y 做 USM 锐化，色度不动（不会放大彩色颗粒/彩边）。

    amount: 锐化量 0~3，0 表示不锐化。radius: 模糊半径（像素）。
    """
    r = int(round(radius))
    if amount <= 1e-3 or r < 1:
        return P
    if decast_accel is not None and decast_accel.AVAILABLE:
        fast = decast_accel.unsharp_luma(P, r, float(amount))
        if fast is not None:
            return fast
    amt = np.float32(amount)
    luma_w = LUMA_W.astype(P.dtype)
    height = P.shape[0]
    result = np.empty_like(P)
    strip = 256 if P.size > 1_500_000 else height
    for start in range(0, height, strip):
        stop = min(start + strip, height)
        halo_start = max(start - r, 0)
        halo_stop = min(stop + r, height)
        interior = slice(start - halo_start, stop - halo_start)
        tile = P[halo_start:halo_stop]
        Y = tile @ luma_w
        delta = Y[interior] - box_blur(Y, r)[interior]
        delta *= amt
        dst = result[start:stop]
        np.add(tile[interior], delta[..., None], out=dst)
        np.clip(dst, np.float32(0.0), np.float32(1.0), out=dst)
    return result


def wb_from_sample(P, rect=None, px=None, py=None, half=5):
    """白点取样白平衡。

    新版 UI 传 rect：取框选范围内每通道平均值，减少单点噪声影响。
    旧参数文件可能只有 px/py：仍按 11x11 邻域取中值以保持兼容。
    """
    hh, ww = P.shape[:2]
    if rect is not None:
        x0, y0, x1, y1 = rect
        x0 = min(max(int(x0), 0), ww - 1)
        x1 = min(max(int(x1), x0 + 1), ww)
        y0 = min(max(int(y0), 0), hh - 1)
        y1 = min(max(int(y1), y0 + 1), hh)
        color = P[y0:y1, x0:x1].reshape(-1, 3).mean(axis=0)
    else:
        px = min(max(int(px), 0), ww - 1)
        py = min(max(int(py), 0), hh - 1)
        x0, x1 = max(0, px - half), min(ww, px + half + 1)
        y0, y1 = max(0, py - half), min(hh, py + half + 1)
        color = np.median(P[y0:y1, x0:x1].reshape(-1, 3), axis=0)
    g = float(color.mean())
    scale = np.clip(g / np.clip(color, 1e-4, None), 0.4, 2.5)
    return np.clip(P * scale.astype(P.dtype), 0.0, 1.0)


def wb_from_point(P, px, py, half=5):
    """兼容旧调用：取点附近 11x11 中值做白平衡。"""
    return wb_from_sample(P, px=px, py=py, half=half)


# --------------------------------------------------------------------------- #
# LR 风格精调：曝光/高光/阴影/白黑场、色调曲线、HSL、鲜艳度、晕影
# --------------------------------------------------------------------------- #
def tone_adjust(P, exposure=0.0, highlights=0.0, shadows=0.0,
                whites=0.0, blacks=0.0):
    """LR 风格影调五件套（作用在显示值 0~1 上）。

    exposure:  曝光 EV（-3~3），2^ev 增益。
    highlights/shadows: -100~100。权重分别集中在高光(Y³(1-Y))与
      阴影(Y(1-Y)³)，纯黑/纯白端点被钉住不动，>0 提亮 <0 压暗。
    whites/blacks: -100~100，移动白场/黑场端点（levels 式重映射，
      blacks>0 是「褪色」抬黑，blacks<0 压黑；whites 同理动白场）。
    曝光与高光/阴影经亮度比值作用到 RGB（保色相），白黑场直接按通道重映射。
    """
    ev = float(np.clip(exposure, -3.0, 3.0))
    h = float(np.clip(highlights, -100, 100)) / 100.0
    s = float(np.clip(shadows, -100, 100)) / 100.0
    w = float(np.clip(whites, -100, 100)) / 100.0
    b = float(np.clip(blacks, -100, 100)) / 100.0
    if (abs(ev) < 1e-4 and abs(h) < 1e-3 and abs(s) < 1e-3
            and abs(w) < 1e-3 and abs(b) < 1e-3):
        return P
    eps = np.float32(1e-6)
    zero, one = np.float32(0.0), np.float32(1.0)
    out = np.clip(P, zero, one)

    if abs(ev) >= 1e-4 or abs(h) >= 1e-3 or abs(s) >= 1e-3:
        Y = out @ LUMA_W.astype(out.dtype)
        np.clip(Y, zero, one, out=Y)
        Y2 = Y * np.float32(2.0 ** ev)
        if abs(s) >= 1e-3 or abs(h) >= 1e-3:
            Yc = np.clip(Y2, zero, one)
            invYc = one - Yc
            if abs(s) >= 1e-3:   # 阴影：权重 Y(1-Y)³，峰值在 Y≈1/4，几乎不碰高光
                Y2 += np.float32(2.2 * s) * Yc * invYc * invYc * invYc
            if abs(h) >= 1e-3:   # 高光：权重 Y³(1-Y)，峰值在 Y≈3/4，几乎不碰阴影
                Y2 += np.float32(2.2 * h) * Yc * Yc * Yc * invYc
        np.maximum(Y2, zero, out=Y2)
        np.maximum(Y, eps, out=Y)
        Y2 /= Y
        out *= Y2[..., None]
        np.clip(out, zero, one, out=out)

    # 白场/黑场：白场按通道 levels 重映射；黑场 >0 做褪色抬黑，
    # 黑场 <0 采用平滑银盐暗部趾部曲线 y = x^(1 + 2.2*|b|*(1-x)^2)，
    # 严格单调递增，压实暗部的同时永不把低亮度黑阶硬截断成死黑 0。
    w0 = 0.30 * w
    if abs(w0) >= 1e-4:
        if w0 > 0:
            out *= np.float32(1.0 / max(1.0 - w0, 0.1))
        else:
            out *= np.float32(1.0 + w0)
        np.clip(out, zero, one, out=out)
    b0 = 0.30 * b
    if abs(b) >= 1e-3:
        if b > 0:
            out *= np.float32(1.0 - b0)
            out += np.float32(b0)
        else:
            alpha = 2.2 * (-b)
            n_lut = 1024
            xs = np.linspace(0.0, 1.0, n_lut + 1, dtype=np.float64)
            ys = np.empty_like(xs)
            ys[0] = 0.0
            xp = xs[1:]
            ys[1:] = np.power(xp, 1.0 + alpha * (1.0 - xp) ** 2)
            lut = ys.astype(np.float32)
            pos = out * np.float32(n_lut)
            idx = pos.astype(np.int32)
            np.minimum(idx, n_lut - 1, out=idx)
            frac = pos - idx.astype(np.float32)
            out = lut[idx] + frac * (lut[idx + 1] - lut[idx])
    np.clip(out, zero, one, out=out)
    return out


def _pchip_lut(points, n=1024):
    """控制点 → 单调 PCHIP 曲线 LUT。

    points: [[x,y], ...]（0~1）。返回 (xs_grid, ys_lut) 供 np.interp 用；
    点不足 / 恒等（只有 (0,0)-(1,1) 两点）时返回 None 表示跳过。
    斜率用 Fritsch-Carlson 限幅，保证不过冲、单调段保单调。
    """
    try:
        pts = sorted((float(x), float(y)) for x, y in points)
    except (TypeError, ValueError):
        return None
    ded = []
    for x, y in pts:  # x 去重（后值覆盖前值）
        if ded and abs(x - ded[-1][0]) < 1e-6:
            ded[-1] = (x, y)
        else:
            ded.append((x, y))
    if len(ded) < 2:
        return None
    xs = np.clip(np.array([p[0] for p in ded], dtype=np.float64), 0, 1)
    ys = np.clip(np.array([p[1] for p in ded], dtype=np.float64), 0, 1)
    if (len(ded) == 2 and abs(xs[0]) < 1e-6 and abs(ys[0]) < 1e-6
            and abs(xs[1] - 1) < 1e-6 and abs(ys[1] - 1) < 1e-6):
        return None  # 恒等曲线
    h = np.diff(xs)
    h[h < 1e-6] = 1e-6
    d = np.diff(ys) / h
    m = np.zeros(len(xs))
    if len(xs) == 2:
        m[:] = d[0]
    else:
        m[0], m[-1] = d[0], d[-1]
        for i in range(1, len(xs) - 1):
            if d[i - 1] * d[i] <= 0:
                m[i] = 0.0
            else:
                w1 = 2 * h[i] + h[i - 1]
                w2 = h[i] + 2 * h[i - 1]
                m[i] = (w1 + w2) / (w1 / d[i - 1] + w2 / d[i])
        for i in range(len(d)):  # Fritsch-Carlson 限幅
            if abs(d[i]) < 1e-12:
                m[i] = m[i + 1] = 0.0
            else:
                a, b = m[i] / d[i], m[i + 1] / d[i]
                q = a * a + b * b
                if q > 9.0:
                    t = 3.0 / np.sqrt(q)
                    m[i] = t * a * d[i]
                    m[i + 1] = t * b * d[i]
    grid = np.linspace(0.0, 1.0, n)
    idx = np.clip(np.searchsorted(xs, grid) - 1, 0, len(xs) - 2)
    t = (grid - xs[idx]) / h[idx]
    lut = (ys[idx] * (2 * t ** 3 - 3 * t ** 2 + 1)
           + m[idx] * h[idx] * (t ** 3 - 2 * t ** 2 + t)
           + ys[idx + 1] * (-2 * t ** 3 + 3 * t ** 2)
           + m[idx + 1] * h[idx] * (t ** 3 - t ** 2))
    lut = np.where(grid <= xs[0], ys[0], lut)   # 定义域外钳到端点值
    lut = np.where(grid >= xs[-1], ys[-1], lut)
    return grid.astype(np.float32), np.clip(lut, 0.0, 1.0).astype(np.float32)


def apply_curves(P, curve=None, curve_r=None, curve_g=None, curve_b=None):
    """色调曲线（单调 PCHIP 过控制点）。

    curve 是 RGB 主曲线，curve_r/g/b 是单通道曲线；每条为 [[x,y],...]。
    应用顺序：先各单通道，再主曲线（与 LR 点曲线习惯一致）。
    None / 恒等曲线自动跳过，全部恒等时原样返回。
    """
    per = [(_pchip_lut(c) if c else None)
           for c in (curve_r, curve_g, curve_b)]
    lut_m = _pchip_lut(curve) if curve else None
    if lut_m is None and all(v is None for v in per):
        return P

    def _lookup(x, lut_y):
        # LUT 网格是均匀的，直接取整索引比 np.interp 的二分查找快一个量级
        n = lut_y.shape[0]
        idx = np.empty(x.shape, dtype=np.int32)
        scaled = x * np.float32(n - 1)
        scaled += np.float32(0.5)
        np.clip(scaled, np.float32(0.0), np.float32(n - 1), out=scaled)
        np.copyto(idx, scaled, casting="unsafe")
        return lut_y[idx]

    out = np.clip(P, np.float32(0.0), np.float32(1.0))
    for i, lut in enumerate(per):
        if lut is not None:
            out[..., i] = _lookup(out[..., i], lut[1])
    if lut_m is not None:
        out = _lookup(out, lut_m[1])
    return out


def _rgb_to_hsv(P):
    """向量化 RGB→HSV（全 float32 避免隐式 float64 升维）。输入 [0,1] HxWx3，返回 (H,S,V)。"""
    r, g, b = P[..., 0], P[..., 1], P[..., 2]
    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    diff = mx - mn
    eps = np.float32(1e-8)
    mask = diff > eps
    inv_diff = np.where(mask, np.float32(1.0) / np.where(mask, diff, np.float32(1.0)), np.float32(0.0))
    H = np.zeros_like(mx)
    rm = mask & (mx == r)
    gm = mask & (mx == g) & ~rm
    bm = mask & ~rm & ~gm
    if rm.any():
        H[rm] = (((g[rm] - b[rm]) * inv_diff[rm]) % np.float32(6.0)) * np.float32(1.0 / 6.0)
    if gm.any():
        H[gm] = ((b[gm] - r[gm]) * inv_diff[gm] + np.float32(2.0)) * np.float32(1.0 / 6.0)
    if bm.any():
        H[bm] = ((r[bm] - g[bm]) * inv_diff[bm] + np.float32(4.0)) * np.float32(1.0 / 6.0)
    S = np.where(mx > eps, diff / np.maximum(mx, eps), np.float32(0.0))
    return H, S, mx


def _hsv_to_rgb(H, S, V):
    """向量化 HSV→RGB（全 float32）。H 为 0~1，返回 HxWx3。"""
    h6 = (H % np.float32(1.0)) * np.float32(6.0)
    fi = np.floor(h6)
    i = fi.astype(np.int8) % np.int8(6)
    f = h6 - fi
    one = np.float32(1.0)
    p = V * (one - S)
    q = V * (one - S * f)
    t = V * (one - S * (one - f))
    out = np.empty(V.shape + (3,), dtype=V.dtype)
    r, g, b = out[..., 0], out[..., 1], out[..., 2]
    sectors = ((V, t, p), (q, V, p), (p, V, t),
               (p, q, V), (t, p, V), (V, p, q))
    for k, (rr, gg, bb) in enumerate(sectors):
        m = i == k
        if m.any():
            r[m] = rr[m]
            g[m] = gg[m]
            b[m] = bb[m]
    return out


# HSL 八色区（与 LR 一致的分区习惯），中心色相角（度）
HSL_BANDS = ("red", "orange", "yellow", "green",
             "aqua", "blue", "purple", "magenta")
_HSL_CENTERS = np.array([0.0, 30.0, 60.0, 120.0,
                         180.0, 240.0, 280.0, 320.0])


def _hsl_luts(hsl, n=1024):
    """预计算 1024 级色相环 LUT，取代百万像素上的三次 np.interp 二分查找。"""
    hv = np.zeros(8, dtype=np.float64)
    sv = np.zeros(8, dtype=np.float64)
    lv = np.zeros(8, dtype=np.float64)
    for i, band in enumerate(HSL_BANDS):
        d = hsl.get(band) or {}
        hv[i] = np.clip(float(d.get("h", 0)), -100, 100) / 100.0 * (30.0 / 360.0)
        sv[i] = np.clip(float(d.get("s", 0)), -100, 100) / 100.0 * 0.6
        lv[i] = np.clip(float(d.get("l", 0)), -100, 100) / 100.0 * 0.6
    cx = np.concatenate([[_HSL_CENTERS[-1] - 360.0], _HSL_CENTERS,
                         [_HSL_CENTERS[0] + 360.0]])
    grid_deg = np.linspace(0.0, 360.0, n, endpoint=False)

    def _lut(vals):
        vy = np.concatenate([[vals[-1]], vals, [vals[0]]])
        return np.interp(grid_deg, cx, vy).astype(np.float32)

    return _lut(hv), _lut(sv), _lut(lv)


def hsl_adjust(P, hsl=None, vibrance=0.0):
    """LR 风格 HSL 八色调整 + 鲜艳度。

    hsl: {色区: {"h":±100, "s":±100, "l":±100}}，色区为 HSL_BANDS 里的名字。
      色相满档 ≈ ±30°，饱和度/明亮度满档 ±60%。八个色区的参数沿色相环做
      分段线性插值，相邻色区平滑过渡；低饱和(接近灰)的像素自动少受影响。
    vibrance: -100~100 鲜艳度。低饱和像素受力大、已经很艳的动得少
      （S' = S + v·(1-S)·S·2），比饱和度更不容易把肤色推爆。
    """
    hsl = hsl or {}
    has_hsl = any(abs(float((v or {}).get(k, 0))) > 1e-3
                  for v in hsl.values() for k in ("h", "s", "l"))
    vib = float(np.clip(vibrance, -100, 100)) / 100.0
    if not has_hsl and abs(vib) < 1e-3:
        return P
    luts = _hsl_luts(hsl, 1024) if has_hsl else None
    zero, one = np.float32(0.0), np.float32(1.0)
    inv_sat = np.float32(1.0 / 0.15)
    vib2 = np.float32(vib * 2.0)

    def _proc(tile):
        H, S, V = _rgb_to_hsv(np.clip(tile, zero, one))
        if luts is not None:
            hlut, slut, llut = luts
            idx = (H * np.float32(1024.0)).astype(np.int32)
            idx &= 1023
            wS = np.clip(S * inv_sat, zero, one)  # 近灰像素不吃 HSL，避免放大彩噪
            H = (H + hlut[idx] * wS) % one
            S = np.clip(S * (one + slut[idx] * wS), zero, one)
            V = np.clip(V * (one + llut[idx] * wS), zero, one)
        if abs(vib) >= 1e-3:
            S = np.clip(S + vib2 * (one - S) * S, zero, one)
        out = _hsv_to_rgb(H, S, V)
        np.clip(out, zero, one, out=out)
        return out

    if P.size <= 1_500_000:
        return _proc(P)
    result = np.empty_like(P)
    for start in range(0, P.shape[0], 256):
        stop = min(start + 256, P.shape[0])
        result[start:stop] = _proc(P[start:stop])
    return result


def apply_vignette(P, amount, rect=None):
    """晕影。amount -100~100：<0 四角压暗（常用），>0 提亮四角。

    rect 给出归一化 [x0,y0,x1,y1] 时以该矩形为「画面」算径向落影——
    预览（整幅显示+裁切框）时传裁切框进来，效果就和导出裁切后完全一致。
    中心 35% 半径内不受影响，向角落平滑(smoothstep)过渡。
    """
    a = float(np.clip(amount, -100, 100)) / 100.0
    if abs(a) < 1e-3:
        return P
    h, w = P.shape[:2]
    if rect:
        xa, ya, xb, yb = _rect_px(rect, w, h)
        cx, cy = (xa + xb - 1) / 2.0, (ya + yb - 1) / 2.0
        rx, ry = max((xb - xa) / 2.0, 1.0), max((yb - ya) / 2.0, 1.0)
    else:
        cx, cy = (w - 1) / 2.0, (h - 1) / 2.0
        rx, ry = max(w / 2.0, 1.0), max(h / 2.0, 1.0)
    if decast_accel is not None and decast_accel.AVAILABLE:
        fast = decast_accel.vignette(P, cx, cy, 1.0 / rx, 1.0 / ry, a * 0.7)
        if fast is not None:
            return fast
    yy = ((np.arange(h, dtype=np.float32) - np.float32(cy)) / np.float32(ry)) ** 2
    xx = ((np.arange(w, dtype=np.float32) - np.float32(cx)) / np.float32(rx)) ** 2
    inv_s2 = np.float32(1.0 / np.sqrt(2.0))
    inv_span = np.float32(1.0 / 0.65)
    a07 = np.float32(a * 0.7)
    zero, one = np.float32(0.0), np.float32(1.0)
    result = np.empty_like(P)
    strip = 256 if P.size > 1_500_000 else h
    for start in range(0, h, strip):
        stop = min(start + strip, h)
        r = np.sqrt(yy[start:stop, None] + xx[None, :])
        r *= inv_s2
        r -= np.float32(0.35)
        r *= inv_span
        np.clip(r, zero, one, out=r)
        fall = r * r * (np.float32(3.0) - np.float32(2.0) * r)
        fall *= a07
        fall += one
        np.multiply(P[start:stop], fall[..., None], out=result[start:stop])
        np.clip(result[start:stop], zero, one, out=result[start:stop])
    return result


def _longest_run(mask):
    """一维布尔数组里最长连续 True 段，返回 (长度, 起点, 终点含)。"""
    best_len, best_s, best_e = 0, -1, -1
    cur, s = 0, 0
    for i, v in enumerate(mask):
        if v:
            if cur == 0:
                s = i
            cur += 1
            if cur > best_len:
                best_len, best_s, best_e = cur, s, i
        else:
            cur = 0
    return best_len, best_s, best_e


def _film_edge_image(lin):
    """Area-average before analysis: narrow borders survive without RAW aliasing."""
    a = np.asarray(lin, dtype=np.float32)
    if a.ndim == 2:
        a = np.repeat(a[..., None], 3, axis=2)
    if a.ndim != 3 or a.shape[2] < 3 or min(a.shape[:2]) < 24:
        raise ValueError("Image is too small for frame detection")
    a = np.nan_to_num(a[..., :3], nan=0.0, posinf=1.0, neginf=0.0)
    h, w = a.shape[:2]
    scale = min(1.0, 1400.0 / max(h, w))
    size = (max(24, round(w * scale)), max(24, round(h * scale)))
    a = np.stack([np.asarray(Image.fromarray(a[..., c]).resize(
        size, Image.Resampling.BOX)) for c in range(3)], axis=-1)
    lo, hi = np.percentile(a, [0.5, 99.5], axis=(0, 1))
    # Normalize channels independently so orange film base does not dominate.
    return np.sqrt(np.clip((a - lo) / np.maximum(hi - lo, 0.02), 0, 1))


def _detect_outer_edge(a, soft=False):
    """Find one border, with inward distance on axis 0.

    A bounded line search votes across 160 scanlines. Candidates need a long
    contrast edge AND a relatively uniform exterior band. This rejects most
    subject edges. Unknown boundaries remain at the image edge.
    Returns d(t)=offset+slope*(t-center), residual, and confidence.
    """
    h, w = a.shape[:2]
    ts = np.linspace(w * 0.08, w * 0.92 - 1, min(160, w - 2)).astype(int)
    center = (w - 1) / 2
    tx = ts - center
    limit = max(4, int(h * (0.05 if soft else 0.36)))
    # A three-pixel step captures narrow bright film base as well as dark holders.
    smooth = (a[:, np.maximum(ts - 1, 0)] + a[:, ts] +
              a[:, np.minimum(ts + 1, w - 1)]) / 3
    if soft:
        # Pool along a physical edge, not through it. Weak narrow borders can be
        # lost beneath RAW grain and stronger scene edges in the broad search.
        radius = max(2, round(w * .011))
        smooth = sum(a[:, np.clip(ts + i, 0, w - 1)] for i in range(-radius, radius + 1)) / (2 * radius + 1)
    grad = np.zeros((h, len(ts)), np.float32)
    grad[1:-1] = np.max(np.abs(smooth[2:] - smooth[:-2]), axis=2) / 2
    noise = np.median(grad[:limit], axis=0)
    threshold = np.maximum(0.003, noise * 2.5)
    if soft:
        noise = np.median(grad[1:max(5, int(h * .012))], axis=0)
        threshold = np.maximum(.0005, noise * 2.0)
    # Search slopes first; all candidates must have support distributed along edge.
    candidates = []
    ds = np.arange(1, limit)
    cols = np.arange(len(ts))[None, :]
    # Fine near-level angles matter for scan alignment; coarse voting previously
    # quantized weak edges to about 0.33 degrees or missed them altogether.
    slopes = np.tan(np.radians(np.unique(np.r_[np.arange(-2., 2.01, .05),
                                               np.arange(-8., 8.01, .25)])))
    voted = decast_accel.vote_edges(grad, limit, tx, threshold, slopes) if (decast_accel is not None and decast_accel.AVAILABLE) else None
    if voted is not None:
        candidates = voted
    else:
        inv_thresh = np.float32(1.0) / threshold.astype(np.float32)
        tx_f = tx.astype(np.float32)
        ds_f = ds.astype(np.float32)
        for slope in slopes:
            yy = np.rint(ds_f[:, None] + np.float32(slope) * tx_f).astype(np.int32)
            valid = (yy >= 1) & (yy < limit)
            strength = grad[np.clip(yy, 1, h - 2), cols]
            supported = (strength > threshold) & valid
            support = supported.mean(axis=1)
            score = np.mean(np.minimum(strength * inv_thresh, np.float32(5.0)) * valid, axis=1)
            score *= support * support
            # Non-maximum suppression keeps weaker inner film-base edges even when
            # the outer holder edge has much higher contrast.
            for _ in range(8):
                j = int(np.argmax(score))
                if score[j] <= 0:
                    break
                if support[j] >= 0.50:
                    candidates.append((float(score[j]), float(ds[j]), float(slope)))
                score[max(0, j - 3):j + 4] = 0
    # Prioritize actual peripheral edges before deep subject lines.
    candidates.sort(key=lambda v: v[0] / (1 + 12 * v[1] / h), reverse=True)
    tested = []
    accepted = []
    for score, offset, slope in candidates:
        if any(abs(offset - d) < 3 and abs((slope - m) * w) < 5 for d, m in tested):
            continue
        tested.append((offset, slope))
        if len(tested) > 64:
            break
        pred = offset + slope * tx
        # Refine the voted line from nearby local maxima, then reject outliers.
        ys = np.rint(pred).astype(int)[None, :] + np.arange(-3, 4)[:, None]
        strengths = grad[np.clip(ys, 1, h - 2), np.arange(len(ts))]
        best = np.argmax(strengths, axis=0)
        points = ys[best, np.arange(len(ts))].astype(float)
        good = (strengths[best, np.arange(len(ts))] > threshold) & (points >= 1)
        for _ in range(3):
            if good.sum() < len(ts) * 0.45:
                break
            slope, offset = np.polyfit(tx[good], points[good], 1)
            residuals = np.abs(points - (offset + slope * tx))
            good &= residuals <= 2.0
        if good.mean() < 0.5 or abs(slope) > np.tan(np.radians(8)):
            continue
        # A local subject edge must not pass by only occupying one end of the frame.
        if min(g.mean() for g in np.array_split(good, 4)) < 0.25:
            continue
        boundary = offset + slope * tx
        if np.percentile(boundary, 10) < 1 or np.max(boundary) > limit:
            continue
        # Sample several depths OUTSIDE the candidate. Across-edge consistency is
        # robust to dust, film markings and occasional sprocket holes (IQR).
        depths = np.linspace(0.08, 0.85, 9)[:, None] * np.maximum(boundary - 2, 0)
        exterior = smooth[np.rint(depths).astype(int), np.arange(len(ts))]
        spread = np.max(np.percentile(exterior, 75, axis=1) -
                        np.percentile(exterior, 25, axis=1), axis=1)
        uniformity = float(np.median(spread))
        if uniformity > (0.04 if soft else 0.12):
            continue
        if soft:
            # A median/IQR alone can hide minority leaves, buildings or a horizon
            # in the outside band. Do not erase that content to chase a weak edge.
            flat = exterior.reshape(-1, exterior.shape[-1])
            if np.max(np.percentile(flat, 90, axis=0) - np.percentile(flat, 10, axis=0)) > .08:
                continue
        # Wide trims require particularly consistent outside regions.
        if offset > h * 0.08:
            # A wide holder is flat through its depth as well as along its edge.
            # Smooth roads/skies with a gradient must not become huge crop bands.
            flat = exterior.reshape(-1, exterior.shape[-1])
            if np.max(np.percentile(flat, 90, axis=0) -
                      np.percentile(flat, 10, axis=0)) > 0.08:
                continue
        # Reject the holder-to-base boundary when the next band is still empty:
        # the crop belongs at base-to-image, even if that transition is weaker.
        inner_y = np.clip(np.rint(boundary[None, :] + np.array([2, 4, 6])[:, None]),
                          0, h - 1).astype(int)
        interior = smooth[inner_y, np.arange(len(ts))]
        inside_spread = np.max(np.percentile(interior, 75, axis=1) -
                               np.percentile(interior, 25, axis=1), axis=1)
        if soft and np.max(inside_spread) < max(.018, uniformity * 1.25):
            continue
        if np.max(inside_spread) < 0.018:
            # Textureless dark sky behind bright film base is still a frame.
            # A uniform bright band behind a dark holder is usually more base.
            if offset > h * 0.06 or np.median(interior) >= np.median(exterior) - 0.03:
                continue
        if soft:
            # A film-base transition has a common polarity across the frame.
            # Texture/noise ridges oscillate in sign and must not become a crop.
            reach = max(3, round(h * .005))
            outer = smooth[np.clip(np.rint(boundary - reach).astype(int), 0, h - 1), np.arange(len(ts))].mean(axis=1)
            inner = smooth[np.clip(np.rint(boundary + reach).astype(int), 0, h - 1), np.arange(len(ts))].mean(axis=1)
            delta = inner - outer
            signed = delta * np.sign(np.median(delta))
            exterior_noise = float(np.median(np.std(exterior, axis=0)))
            if np.mean(signed > 0) < .75 or abs(float(np.median(delta))) < max(.002, 2.5 * exterior_noise):
                continue
        residual = float(np.percentile(np.abs(points[good] - boundary[good]), 95))
        confidence = float(good.mean() * max(0, 1 - uniformity / 0.24))
        if offset > h * .08 and confidence < .92:
            continue
        accepted.append((confidence, offset, slope, residual))
    if not accepted:
        return None
    # Favor the strongest supported boundary; avoid walking deep into the subject
    # when a comparably well-supported exterior boundary already exists.
    best_conf = max(v[0] for v in accepted)
    viable = [v for v in accepted if v[0] >= max(0.45 if soft else 0.50, best_conf * 0.85)]
    if not viable:
        return None
    confidence, offset, slope, residual = min(viable, key=lambda v: v[1])
    return dict(offset=offset, slope=slope, residual=residual,
                confidence=round(min(confidence, .54) if soft else confidence, 3), center=center,
                method='soft-border' if soft else 'contrast-edge')


def _sprocket_row_mask(lum):
    """Identify rows containing periodic 35mm sprocket-hole pulses (bright light-box holes
    alternating horizontally with darker film base or black holder).

    Works regardless of whether the surrounding film base is black (0.04), orange C-41
    (0.40-0.65), or translucent B&W (0.50-0.80).
    """
    rows, n_ts = lum.shape
    if rows < 3 or n_ts < 24:
        return np.zeros(rows, dtype=bool)
    sm = (lum[:, :-2] + lum[:, 1:-1] + lum[:, 2:]) / 3.0
    n_cols = sm.shape[1]
    r15 = np.percentile(sm, 15, axis=1)
    r90 = np.percentile(sm, 90, axis=1)
    # Bare light-box sprocket holes peak near pure white (>= 0.88) even on mid-bright orange/B&W base,
    # or show huge dark-to-bright contrast (>= 0.45) when partially shadowed by a dark holder.
    cand = ((r90 >= 0.88) & ((r90 - r15) >= 0.18)) | ((r90 >= 0.72) & ((r90 - r15) >= 0.45))
    out = np.zeros(rows, dtype=bool)
    max_hole_w = max(8, n_cols // 5)
    min_span = int(n_cols * 0.40)
    for y in np.flatnonzero(cand):
        # Punched 35mm sprocket holes have sharp step walls (p95 |diff| >= 0.11);
        # smooth undulating scene gradients/waves stay below ~0.04.
        if float(np.percentile(np.abs(np.diff(lum[y])), 95)) < 0.075:
            continue
        row = sm[y]
        lo = float(r15[y])
        hi = float(r90[y])
        mask = row > (lo + 0.52 * (hi - lo))
        duty = float(mask.mean())
        if duty < 0.08 or duty > 0.80:
            continue
        diff = np.diff(np.pad(mask.astype(np.int8), (1, 1)))
        starts = np.flatnonzero(diff == 1)
        ends = np.flatnonzero(diff == -1)
        valid_s = []
        valid_e = []
        for s, e in zip(starts, ends):
            w_run = int(e - s)
            if 2 <= w_run <= max_hole_w and float(row[s:e].mean()) >= lo + 0.18:
                valid_s.append(int(s))
                valid_e.append(int(e))
        if len(valid_s) >= 4 and (valid_e[-1] - valid_s[0]) >= min_span:
            out[y] = True
    return out


def _detect_sprocket_band(view):
    """Detect a 35mm sprocket-hole band along the outer edge (even when preceded by a
    10-24px defocused dark-holder shadow or set in mid-bright orange/gray film base)."""
    h, w = view.shape[:2]
    ts = np.linspace(w * 0.05, w * 0.95 - 1, min(200, max(24, w - 2))).astype(int)
    center = (w - 1) / 2.0
    tx = ts - center
    limit = max(12, int(h * 0.20))
    tail_len = max(72, int(h * 0.16))
    sample_h = min(h - 2, limit + tail_len)
    if sample_h <= 16:
        return None
    lum = view[:sample_h, ts].mean(axis=2)
    is_spr = _sprocket_row_mask(lum)

    start_cap = min(limit - 4, max(24, int(h * 0.06)))
    y0 = None
    for y in range(0, max(1, start_cap)):
        if is_spr[y] and int(is_spr[y:min(limit, y + 10)].sum()) >= 3:
            y0 = y
            break
    if y0 is None:
        return None

    # Walk through the sprocket band until periodic pulses stop cleanly
    end_y = None
    y = y0 + 2
    while y < limit:
        if not is_spr[y] and int(is_spr[y:min(sample_h, y + 7)].sum()) <= 1:
            tail = is_spr[min(sample_h, y + 4):min(sample_h, y + 4 + tail_len)]
            if len(tail) >= min(28, tail_len // 2) and float(tail.mean()) < 0.15:
                end_y = y
                break
        y += 1
    if end_y is None or end_y < 3:
        return None

    # Refine line angle using per-column drop out of the bright sprocket holes near end_y
    col_end = np.full(len(ts), float(end_y), dtype=np.float64)
    good = np.zeros(len(ts), dtype=bool)
    y_lo = max(1, end_y - 7)
    y_hi = min(sample_h - 1, end_y + 7)
    for c in range(len(ts)):
        seg = lum[y_lo:y_hi, c]
        if float(seg.max() - seg.min()) > 0.18:
            g = np.abs(np.diff(seg))
            col_end[c] = float(int(np.argmax(g)) + y_lo)
            good[c] = True
    slope, offset, residual = 0.0, float(end_y), 1.5
    if int(good.sum()) >= max(16, len(ts) // 5):
        s_fit, o_fit = np.polyfit(tx[good], col_end[good], 1)
        if abs(s_fit) <= np.tan(np.radians(8.0)):
            res_arr = np.abs(col_end[good] - (o_fit + s_fit * tx[good]))
            inliers = res_arr <= 3.0
            if int(inliers.sum()) >= max(12, len(ts) // 6):
                slope, offset = np.polyfit(tx[good][inliers], col_end[good][inliers], 1)
                offset = max(offset, float(end_y))
                residual = float(np.percentile(np.abs(col_end[good][inliers] - (offset + slope * tx[good][inliers])), 95))
    return dict(offset=float(offset), slope=float(slope), residual=float(residual),
                confidence=0.54, center=center, method="dark-sprocket")


def _classify_scan_border(a):
    """Classify camera-scanned film framing into 'dark_holder', 'bright_base', or 'none'.

    Measures the outermost thin band on all four sides:
    - dark_holder: opaque film holder / black mask (very dark band, defocused dark ramp,
      or a genuine outer 35mm sprocket-hole band that terminates cleanly).
    - bright_base: no black holder; bare high-transmittance film base / rebate
      surrounding the negative frame.
    - none: appears already full-frame / tight-cropped with no clear physical border.
    """
    views = {
        "top": a,
        "bottom": a[::-1],
        "left": a.transpose(1, 0, 2),
        "right": a[:, ::-1].transpose(1, 0, 2),
    }
    dark_sides = []
    bright_sides = []
    side_info = {}
    for name, view in views.items():
        vh, vw = view.shape[:2]
        d_out = max(3, min(14, int(vh * 0.015)))
        s = view[:d_out, vw // 10:9 * vw // 10]
        lum = s.mean(axis=2)
        p15, p40, med, p85, p90 = np.percentile(lum, [15, 40, 50, 85, 90])
        iqr = float(np.max(np.percentile(s, 75, axis=(0, 1)) - np.percentile(s, 25, axis=(0, 1))))
        upper_spread = float(p90 - p40)

        # Quick check for outer sprocket-hole band (including orange/translucent film base)
        is_sprocket = False
        if (p90 >= 0.88 and (p90 - p15) >= 0.18) or (p90 >= 0.72 and (p90 - p15) >= 0.45):
            if _detect_sprocket_band(view) is not None:
                is_sprocket = True

        edge2 = view[:2, vw // 10:9 * vw // 10]
        edge2_lum = edge2.mean(axis=2)
        edge2_med = float(np.median(edge2_lum))
        edge2_p85 = float(np.percentile(edge2_lum, 85))
        edge2_iqr = float(np.max(np.percentile(edge2, 75, axis=(0, 1)) - np.percentile(edge2, 25, axis=(0, 1))))
        in_row = view[min(vh - 1, max(8, d_out * 2)), vw // 10:9 * vw // 10].mean(axis=1)
        is_dark_ramp_start = (
            edge2_med < 0.26
            and edge2_p85 < 0.45
            and edge2_iqr < 0.24
            and float(np.median(in_row)) > edge2_med + 0.10
        )
        is_soft_ramp_start = (
            edge2_med < 0.52
            and edge2_p85 < 0.65
            and edge2_iqr < 0.26
            and float(np.median(in_row)) > edge2_med + 0.24
        )
        is_dark = (med < 0.24 and p85 < 0.45) or is_sprocket or is_dark_ramp_start
        # Allow dark film-edge lettering on bright rebate (upper_spread stays tight even if p15 dips)
        is_bright = (not is_dark) and (med > 0.72 and (iqr < 0.22 or upper_spread < 0.14))
        if is_dark:
            dark_sides.append(name)
        elif is_bright:
            bright_sides.append(name)
        side_info[name] = dict(p15=float(p15), med=float(med), p85=float(p85), iqr=iqr,
                               upper_spread=upper_spread,
                               dark=is_dark, sprocket=is_sprocket, bright=is_bright,
                               ramp_start=is_dark_ramp_start, soft_ramp=is_soft_ramp_start)
    if dark_sides:
        border_type = "dark_holder"
    elif bright_sides:
        border_type = "bright_base"
    else:
        border_type = "none"
    return border_type, side_info


def _detect_sprocket_or_ramp_edge(view, allow_soft_dark_start=False):
    """Detect dark-holder borders that fail standard 2px sharp-edge checks:
    1) Periodic 35mm sprocket-hole bands along the edge (even preceded by dark shadow or
       in translucent orange/gray film base).
    2) Wide dark holders (> 8%) and macro-lens defocused dark-holder shadow ramps
       (adaptive to low-contrast dense negatives crushed by bright sprocket holes).
    """
    spr_edge = _detect_sprocket_band(view)
    if spr_edge is not None:
        return spr_edge

    h, w = view.shape[:2]
    ts = np.linspace(w * 0.08, w * 0.92 - 1, min(160, w - 2)).astype(int)
    center = (w - 1) / 2.0
    tx = ts - center
    limit = max(10, int(h * 0.28))
    band = view[:limit, ts]  # (limit, n_ts, 3)
    # Horizontally smoothed luminance suppresses grain when locating 50% ramp crossing
    rad = max(2, round(w * 0.005))
    sm_band = sum(view[:limit, np.clip(ts + i, 0, w - 1)] for i in range(-rad, rad + 1)) / (2 * rad + 1)
    lum = sm_band.mean(axis=2)
    med = np.percentile(lum, 50, axis=1)
    p85 = np.percentile(lum, 85, axis=1)
    iqr = np.max(np.percentile(band, 75, axis=1) - np.percentile(band, 25, axis=1), axis=1)

    dark_val = float(np.median(med[:min(2, limit)]))
    start_p85 = float(p85[:min(2, limit)].mean())
    max_dark_start = 0.52 if allow_soft_dark_start else 0.26
    max_p85 = 0.66 if allow_soft_dark_start else 0.45
    if dark_val >= max_dark_start or start_p85 >= max_p85:
        return None

    # Measure local peak right behind the outer dark zone (handles both wide holders & ramps)
    peak_val = float(np.max(med[2:limit]))
    total_rise = peak_val - dark_val
    is_soft_start = dark_val >= 0.26
    min_rise = 0.24 if is_soft_start else 0.11
    if total_rise < min_rise or (is_soft_start and peak_val < 0.72):
        return None

    rise_thresh = dark_val + max(0.06, 0.35 * total_rise)
    rise_y = None
    for y in range(2, limit - 4):
        if med[y] >= rise_thresh:
            rise_y = y
            break
    if rise_y is None:
        return None

    plat_hi = min(limit, rise_y + max(16, int(h * 0.05)))
    ref_val = float(np.max(med[rise_y:plat_hi]))
    if ref_val - dark_val < min_rise:
        return None
    target = dark_val + 0.88 * (ref_val - dark_val)
    plateau_y = None
    for y in range(rise_y, plat_hi):
        if med[y] >= target and iqr[y] < 0.26:
            plateau_y = y
            break
    if plateau_y is None or plateau_y < 2:
        return None

    mid_level = dark_val + 0.50 * (ref_val - dark_val)
    pts = np.zeros(len(ts), dtype=np.float64)
    good = np.zeros(len(ts), dtype=bool)
    search_hi = min(limit, plateau_y + 10)
    for c in range(len(ts)):
        col = lum[:search_hi, c]
        if col[0] < mid_level and col[-1] > mid_level:
            idx_cross = int(np.argmax(col >= mid_level))
            if idx_cross > 0:
                pts[c] = float(idx_cross)
                good[c] = True
    if float(good.mean()) < 0.55:
        return None
    s_fit, o_mid = np.polyfit(tx[good], pts[good], 1)
    if abs(s_fit) > np.tan(np.radians(8.0)):
        return None
    res_arr = np.abs(pts[good] - (o_mid + s_fit * tx[good]))
    inliers = res_arr <= 3.2
    if float(inliers.mean()) < 0.65:
        return None
    s_fit, o_mid = np.polyfit(tx[good][inliers], pts[good][inliers], 1)
    ramp_half = max(1.0, float(plateau_y) - float(o_mid))
    offset = float(o_mid + ramp_half)
    residual = float(np.percentile(np.abs(pts[good][inliers] - (o_mid + s_fit * tx[good][inliers])), 95))
    return dict(offset=offset, slope=float(s_fit), residual=residual,
                confidence=0.78, center=center, method="dark-ramp")


def _advance_past_dark_interior(view, edge):
    """If an outer detected edge landed on a plastic holder bezel seam with a SOLID PITCH-BLACK
    holder wall still immediately inside it (e.g. 645 medium-format mask), advance past the
    black wall to the actual film aperture."""
    h, w = view.shape[:2]
    d0 = int(np.floor(edge["offset"]))
    start_d = d0 + 4
    limit = min(h - 6, int(h * 0.36))
    if d0 < 1 or start_d + 20 >= limit:
        return edge
    ts = np.linspace(w * 0.08, w * 0.92 - 1, min(160, w - 2)).astype(int)
    center = edge["center"]
    tx = ts - center
    slope = edge["slope"]
    # Never advance past dark scene content (e.g. night sky / dark ceiling) behind a BRIGHT film base!
    out_y = np.clip(np.rint(np.maximum(0.0, edge["offset"] * 0.5 + slope * tx)).astype(int), 0, h - 1)
    if float(np.median(view[out_y, ts].mean(axis=1))) > 0.55:
        return edge
    depths = np.arange(0, limit - start_d)
    ys = np.clip(np.rint((start_d + depths[:, None]) + slope * tx[None, :]).astype(int), 0, h - 1)
    strip = view[ys, ts[None, :]]
    lum = strip.mean(axis=2)
    med = np.percentile(lum, 50, axis=1)
    p85 = np.percentile(lum, 85, axis=1)
    iqr = np.max(np.percentile(strip, 75, axis=1) - np.percentile(strip, 25, axis=1), axis=1)

    # Immediate interior (12px band) must be flat opaque pitch-black holder wall
    if float(np.median(med[:12])) >= 0.08 or float(np.median(p85[:12])) >= 0.14 or float(np.median(iqr[:12])) >= 0.06:
        return edge
    dark_in = float(np.median(med[:12]))
    rise_j = None
    for j in range(12, len(med) - 4):
        if med[j] >= dark_in + 0.18:
            rise_j = j
            break
    if rise_j is None:
        return edge
    plat_hi = min(len(med), rise_j + max(14, int(h * 0.04)))
    ref_val = float(np.max(med[rise_j:plat_hi]))
    if ref_val - dark_in < 0.24:
        return edge
    target = dark_in + 0.85 * (ref_val - dark_in)
    plat_j = rise_j
    for j in range(rise_j, plat_hi):
        if med[j] >= target:
            plat_j = j
            break
    # Fit slope through per-column 50% crossings across the black-wall exit
    mid_level = dark_in + 0.50 * (ref_val - dark_in)
    pts = np.zeros(len(ts), dtype=np.float64)
    good = np.zeros(len(ts), dtype=bool)
    lo_j = max(0, rise_j - 12)
    hi_j = min(len(med), plat_j + 10)
    for c in range(len(ts)):
        col = lum[lo_j:hi_j, c]
        if col[0] < mid_level and col[-1] > mid_level:
            cross = int(np.argmax(col >= mid_level))
            pts[c] = float(start_d + lo_j + cross) + slope * tx[c]
            good[c] = True
    new_slope, new_offset, new_res = float(slope), float(start_d + plat_j), float(edge.get("residual", 1.2))
    if float(good.mean()) >= 0.55:
        s_fit, o_mid = np.polyfit(tx[good], pts[good], 1)
        if abs(s_fit) <= np.tan(np.radians(8.0)):
            inliers = np.abs(pts[good] - (o_mid + s_fit * tx[good])) <= 3.0
            if float(inliers.mean()) >= 0.65:
                s_fit, o_mid = np.polyfit(tx[good][inliers], pts[good][inliers], 1)
                new_slope = float(s_fit)
                new_offset = float(o_mid + max(1.0, float(start_d + plat_j) - float(o_mid)))
                new_res = float(np.percentile(np.abs(pts[good][inliers] - (o_mid + s_fit * tx[good][inliers])), 95))
    return dict(offset=new_offset, slope=new_slope, residual=new_res,
                confidence=float(edge["confidence"]), center=center, method="dark-ramp")


def _advance_past_sprocket_or_ramp(view, edge):
    """If an outer dark-holder edge stopped BEFORE a sprocket-hole band, in the MIDDLE
    of a defocused macro shadow ramp, or on an outer plastic bezel seam, advance it cleanly."""
    # 0) Check if an outer holder bezel seam left a solid pitch-black wall inside
    edge = _advance_past_dark_interior(view, edge)

    h, w = view.shape[:2]
    d0 = int(np.floor(edge["offset"]))
    search_limit = min(h - 4, max(d0 + 48, int(h * 0.22)))
    tail_len = max(72, int(h * 0.16))
    sample_limit = min(h - 2, search_limit + tail_len)
    if d0 < 1 or d0 + 16 >= search_limit:
        return edge
    ts = np.linspace(w * 0.08, w * 0.92 - 1, min(160, w - 2)).astype(int)
    center = edge["center"]
    tx = ts - center
    slope = edge["slope"]
    depths = np.arange(0, sample_limit - d0)
    ys = np.clip(np.rint((d0 + depths[:, None]) + slope * tx[None, :]).astype(int), 0, h - 1)
    strip = view[ys, ts[None, :]]
    lum = strip.mean(axis=2)
    med = np.percentile(lum, 50, axis=1)
    iqr = np.max(np.percentile(strip, 75, axis=1) - np.percentile(strip, 25, axis=1), axis=1)
    max_j = search_limit - d0

    # 1) Periodic sprocket-hole band immediately inside a thin outer dark rim
    if d0 <= max(24, int(h * 0.05)):
        spr = _sprocket_row_mask(lum)
        if spr[:min(12, max_j)].sum() >= 3:
            for j in range(3, max(4, max_j - 4)):
                if not spr[j] and int(spr[j:min(len(spr), j + 7)].sum()) <= 1:
                    tail = spr[min(len(spr), j + 4):min(len(spr), j + 4 + tail_len)]
                    if len(tail) >= min(28, tail_len // 2) and float(tail.mean()) < 0.15:
                        return dict(offset=float(d0 + j), slope=float(slope),
                                    residual=max(float(edge.get("residual", 1.0)), 1.5),
                                    confidence=0.54, center=center, method="dark-sprocket")

    # 2) Defocused dark shadow ramp still rising gradually past d0 (NOT a sharp 1-2px step)
    start_val = float(med[0])
    if start_val < 0.42 and max_j >= 6:
        check_len = min(max_j, max(24, int(h * 0.055)))
        peak_val = float(np.max(med[:check_len]))
        span = peak_val - start_val
        if span >= 0.20 and float(med[2]) < start_val + 0.72 * span:
            target = start_val + 0.88 * span
            for j in range(4, check_len):
                if med[j] >= target:
                    diffs = np.diff(med[:j + 1])
                    if float(np.mean(diffs >= -0.015)) >= 0.75 and float(np.median(iqr[:j])) < 0.28:
                        return dict(offset=float(d0 + j), slope=float(slope),
                                    residual=float(edge.get("residual", 1.0)),
                                    confidence=float(edge["confidence"]), center=center, method="dark-ramp")
                    break
    return edge


def _refine_inner_bright_rebate(view, outer_edge):
    """After stripping a dark holder or sprocket band at outer_edge, check if a uniform
    unexposed film-base strip lies immediately inside it; if so, advance past the rebate!

    Crucially, this inspects ONLY the band inside outer_edge, preventing the outer
    dark holder / sprocket holes from contaminating exterior uniformity checks.
    """
    h, w = view.shape[:2]
    d0 = int(np.ceil(outer_edge["offset"] + outer_edge.get("residual", 1.0) + 1.0))
    max_rebate = min(h // 6, max(16, int(h * 0.10)))
    if d0 < 1 or d0 + 8 >= h:
        return outer_edge
    ts = np.linspace(w * 0.08, w * 0.92 - 1, min(160, w - 2)).astype(int)
    center = outer_edge["center"]
    tx = ts - center
    slope = outer_edge["slope"]

    is_sprocket_outer = outer_edge.get("method") == "dark-sprocket"
    if not is_sprocket_outer:
        out_y = np.clip(np.rint(np.maximum(0.0, outer_edge["offset"] * 0.5 + slope * tx)).astype(int), 0, h - 1)
        outer_lum = float(np.median(view[out_y, ts].mean(axis=1)))
        if outer_lum > 0.55:
            return outer_edge

    # Sample rows inside outer_edge parallel to its slope
    depths = np.arange(0, min(max_rebate, h - d0 - 4))
    if len(depths) < 6:
        return outer_edge
    ys = np.clip(np.rint((d0 + depths[:, None]) + slope * tx[None, :]).astype(int), 0, h - 1)
    strip = view[ys, ts[None, :]]  # (len(depths), n_ts, 3)
    lum = strip.mean(axis=2)
    row_med = np.median(lum, axis=1)
    row_iqr = np.max(np.percentile(strip, 75, axis=1) - np.percentile(strip, 25, axis=1), axis=1)

    # Check if immediately inside outer_edge there is a uniform film-base plateau.
    # For dark-sprocket edges on C-41, bare light-box holes crush orange base down to ~0.35-0.65.
    peak_window = min(len(depths), max(6, int(h * 0.03)))
    peak_idx = int(np.argmax(row_med[:peak_window]))
    peak_val = float(row_med[peak_idx])
    min_peak = 0.35 if is_sprocket_outer else 0.78
    max_iqr = 0.10 if is_sprocket_outer else 0.14
    if peak_val < min_peak or float(row_iqr[peak_idx]) > max_iqr:
        return outer_edge

    # Look for a consistent bright -> darker transition (negative polarity into exposed image)
    best_y = None
    best_drop = 0.0
    min_drop = 0.12 if is_sprocket_outer else 0.05
    for j in range(peak_idx + 1, len(depths) - 3):
        inner_l = lum[j + 2]
        outer_l = lum[max(peak_idx, j - 2)]
        diff = outer_l - inner_l  # positive means bright base -> darker image
        if float(np.mean(diff > 0.025)) >= 0.74:
            drop = float(np.median(diff))
            if drop > max(min_drop, best_drop):
                best_drop = drop
                best_y = j
                break
    if best_y is None:
        return outer_edge
    if best_y > peak_idx + 1:
        rebate_iqr = float(np.median(row_iqr[peak_idx:best_y]))
        if rebate_iqr > max_iqr:
            return outer_edge
    new_offset = float(d0 + best_y + 1.0)
    return dict(
        offset=new_offset,
        slope=float(slope),
        residual=float(outer_edge["residual"]),
        confidence=float(outer_edge["confidence"]),
        center=center,
        method="dark-holder+base",
    )


def _detect_bright_base_edge(view, expected_angle_slope=None, strict_polarity=False):
    """Specialized detector for scans WITHOUT dark borders (bare bright orange/clear film base).

    Uses the optical law of negatives: unexposed film base is ALWAYS brighter (higher
    transmittance) than exposed film, and after linear detrending across the frame width
    (removing light-box vignetting), the upper-half rebate profile is smooth and uniform
    even when dark film-edge numbers ("34A", "SHD400") appear along part of the rebate.
    """
    h, w = view.shape[:2]
    ts = np.linspace(w * 0.08, w * 0.92 - 1, min(160, w - 2)).astype(int)
    center = (w - 1) / 2.0
    tx = ts - center
    tx_norm = tx / max(w * 0.5, 1.0)
    limit = max(6, int(h * 0.22))

    # Pool along the physical edge direction to suppress film grain
    rad = max(2, round(w * 0.008))
    smooth = sum(view[:, np.clip(ts + i, 0, w - 1)] for i in range(-rad, rad + 1)) / (2 * rad + 1)
    lum = smooth.mean(axis=2)

    # Outer strip must actually be bright film base (not mid-gray sky or dark scene)
    outer_lum = float(np.median(lum[:min(4, limit)]))
    p95_all = float(np.percentile(lum[:min(h, limit * 3)], 95))
    if outer_lum < max(0.70, p95_all * 0.82):
        return None

    # Signed inward gradient: ONLY bright -> darker transitions (outer - inner > 0)
    step = max(2, round(h * 0.004))
    signed_grad = np.zeros((h, len(ts)), dtype=np.float32)
    signed_grad[step:h - step] = np.maximum(0.0, lum[:h - 2 * step] - lum[2 * step:])
    noise = float(np.median(np.abs(np.diff(lum[:min(8, limit)], axis=0))))
    thr = np.full(len(ts), max(0.012, noise * 3.0), dtype=np.float32)

    if expected_angle_slope is not None:
        base_deg = float(np.degrees(np.arctan(expected_angle_slope)))
        angles = np.arange(max(-8.0, base_deg - 1.0), min(8.0, base_deg + 1.0) + 1e-6, 0.08)
    else:
        angles = np.unique(np.r_[np.arange(-2.0, 2.01, 0.1), np.arange(-8.0, 8.01, 0.4)])
    slopes = np.tan(np.radians(angles))

    voted = (decast_accel.vote_edges(signed_grad, limit, tx, thr, slopes)
             if (decast_accel is not None and decast_accel.AVAILABLE) else None)
    if voted is None:
        voted = []
        ds = np.arange(1, limit, dtype=np.float32)
        cols = np.arange(len(ts))[None, :]
        tx_f = tx.astype(np.float32)
        inv_thr = 1.0 / thr
        for slope in slopes:
            yy = np.rint(ds[:, None] + np.float32(slope) * tx_f).astype(np.int32)
            valid = (yy >= 1) & (yy < limit)
            st = signed_grad[np.clip(yy, 1, h - 2), cols]
            sup = ((st > thr) & valid).mean(axis=1)
            sc = np.mean(np.minimum(st * inv_thr, np.float32(5.0)) * valid, axis=1) * sup * sup
            for _ in range(4):
                j = int(np.argmax(sc))
                if sc[j] <= 0:
                    break
                if sup[j] >= 0.55:
                    voted.append((float(sc[j]), float(ds[j]), float(slope)))
                sc[max(0, j - 3):j + 4] = 0

    voted.sort(key=lambda v: v[0] / (1.0 + 10.0 * v[1] / h), reverse=True)
    tested = []
    accepted = []
    for _, offset, slope in voted:
        if any(abs(offset - d) < 3 and abs((slope - m) * w) < 5 for d, m in tested):
            continue
        tested.append((offset, slope))
        if len(tested) > 32:
            break
        pred = offset + slope * tx
        ys = np.rint(pred).astype(int)[None, :] + np.arange(-3, 4)[:, None]
        st = signed_grad[np.clip(ys, 1, h - 2), np.arange(len(ts))]
        best = np.argmax(st, axis=0)
        pts = ys[best, np.arange(len(ts))].astype(float)
        good = (st[best, np.arange(len(ts))] > thr) & (pts >= 1)
        for _ in range(3):
            if int(good.sum()) < len(ts) * 0.50:
                break
            slope, offset = np.polyfit(tx[good], pts[good], 1)
            good &= np.abs(pts - (offset + slope * tx)) <= 2.2
        if float(good.mean()) < 0.55 or abs(slope) > np.tan(np.radians(8.0)):
            continue
        if min(g.mean() for g in np.array_split(good, 4)) < 0.30:
            continue
        boundary = offset + slope * tx
        if np.percentile(boundary, 10) < 1 or np.max(boundary) > limit:
            continue

        # Strict negative polarity across the frame (bright base -> darker exposed image)
        reach = max(3, min(int(np.maximum(3.0, np.percentile(boundary, 25) * 0.75)), round(h * 0.008)))
        y_out = np.clip(np.rint(boundary - reach).astype(int), 0, h - 1)
        y_in = np.clip(np.rint(boundary + reach).astype(int), 0, h - 1)
        delta = lum[y_out, np.arange(len(ts))] - lum[y_in, np.arange(len(ts))]
        med_delta = float(np.median(delta))
        min_med_delta = max(0.030 if strict_polarity else 0.025, 3.2 * noise)
        min_pos_frac = 0.75 if strict_polarity else 0.72
        if float(np.mean(delta > 0.015)) < min_pos_frac or med_delta < min_med_delta:
            continue

        # Exterior must be bright AND smooth after removing linear light-box vignetting.
        # Use robust linear fit on the brighter 75% of columns so dark edge numbers ("34A")
        # printed on a bright rebate do not veto a genuine high-contrast film edge.
        depths = np.linspace(0.10, 0.80, 7)[:, None] * np.maximum(boundary - 2, 0)
        ext = smooth[np.rint(depths).astype(int), np.arange(len(ts))]  # (7, n_ts, 3)
        ext_lum = ext.mean(axis=2)
        if float(np.median(ext_lum)) < max(0.70, p95_all * 0.82):
            continue
        detrend_iqr = []
        upper_spreads = []
        for row in ext_lum:
            keep = row >= np.percentile(row, 25)
            c1, c0 = np.polyfit(tx_norm[keep], row[keep], 1)
            res = row - (c1 * tx_norm + c0)
            detrend_iqr.append(float(np.percentile(res, 75) - np.percentile(res, 25)))
            upper_spreads.append(float(np.percentile(res, 85) - np.percentile(res, 35)))
        uniformity = float(np.median(detrend_iqr))
        upper_u = float(np.median(upper_spreads))
        # High-contrast cliff (e.g. 0.95 -> 0.25 with dark edge lettering on rebate) uses upper_u
        if med_delta >= 0.16:
            if upper_u > 0.065:
                continue
            eff_u = upper_u
        else:
            if uniformity > 0.055:
                continue
            flat_res = (ext_lum - np.median(ext_lum, axis=1, keepdims=True)).ravel()
            if float(np.percentile(flat_res, 92) - np.percentile(flat_res, 8)) > 0.14:
                continue
            eff_u = uniformity

        residual = float(np.percentile(np.abs(pts[good] - boundary[good]), 95))
        conf = float(good.mean() * max(0.0, 1.0 - eff_u / 0.16))
        accepted.append((conf, offset, slope, residual))

    if not accepted:
        return None
    best_conf = max(v[0] for v in accepted)
    viable = [v for v in accepted if v[0] >= max(0.48, best_conf * 0.85)]
    if not viable:
        return None
    conf, offset, slope, residual = min(viable, key=lambda v: v[1])
    return dict(offset=float(offset), slope=float(slope), residual=float(residual),
                confidence=round(min(conf, 0.82), 3), center=center, method="bright-base")


def _apply_aspect_lock_rect(rect, shape, aspect_lock="free"):
    """Center-crop rect inward to match a target aspect ratio (e.g. '1:1', '4:3', '3:2')."""
    if not rect or len(rect) != 4:
        return rect
    ratios = {"1:1": 1.0, "4:3": 4.0 / 3.0, "3:4": 3.0 / 4.0, "3:2": 1.5, "2:3": 2.0 / 3.0, "6:7": 6.0 / 7.0, "7:6": 7.0 / 6.0}
    target = ratios.get(str(aspect_lock or "free").strip())
    if not target:
        return rect
    h, w = int(shape[0]), int(shape[1])
    if h <= 0 or w <= 0:
        return rect
    x0, y0, x1, y1 = [float(v) for v in rect]
    aspect = float(w) / float(h)
    cur_w = (x1 - x0) * aspect
    cur_h = y1 - y0
    if cur_w <= 1e-4 or cur_h <= 1e-4:
        return rect
    if cur_w / cur_h > target:
        new_w = cur_h * target
        dx = (cur_w - new_w) / aspect / 2.0
        x0 += dx
        x1 -= dx
    else:
        new_h = cur_w / target
        dy = (cur_h - new_h) / 2.0
        y0 += dy
        y1 -= dy
    return [round(max(0.0, x0), 5), round(max(0.0, y0), 5), round(min(1.0, x1), 5), round(min(1.0, y1), 5)]


def _detect_positive_slide_aperture(lin_oriented):
    """Detect a bright positive/reversal slide aperture inside a dark copy-stand carrier mask."""
    sv = stats_view(np.clip(lin_oriented, 0.0, 1.0), 800) @ LUMA_W.astype(np.float32)
    h, w = sv.shape
    if h < 32 or w < 32:
        return None
    # Estimate outer dark carrier mask floor from the outermost 6% left/right strips
    outer = np.concatenate([sv[:, : max(4, int(w * 0.06))].ravel(), sv[:, min(w - 4, int(w * 0.94)) :].ravel()])
    mask_lvl = float(np.percentile(outer, 90))
    inner = sv[int(h * 0.25) : int(h * 0.75), int(w * 0.25) : int(w * 0.75)]
    inner_p75 = float(np.percentile(inner, 75))
    if inner_p75 <= max(mask_lvl * 2.2, 0.015):
        return None
    thr = max(mask_lvl * 3.5, mask_lvl + 0.0025, min(inner_p75 * 0.08, 0.02))

    col_p85 = np.percentile(sv[int(h * 0.10) : int(h * 0.90), :], 85, axis=0)
    xs = np.where(col_p85 > thr)[0]
    if len(xs) < w * 0.30:
        return None
    x0, x1 = float(xs[0]) / w, float(xs[-1]) / w

    ix0 = max(0, int((x0 + 0.03) * w))
    ix1 = min(w, int((x1 - 0.03) * w))
    row_p85 = np.percentile(sv[:, ix0:ix1], 85, axis=1)
    ys = np.where(row_p85 > thr)[0]
    if len(ys) < h * 0.30:
        return None
    y0, y1 = float(ys[0]) / h, float(ys[-1]) / h

    # Small 0.6% inward margin so no dark carrier edge leaks into positive stretch
    pad_x, pad_y = 0.006, 0.006
    x0 = min(0.45, max(0.0, x0 + pad_x))
    x1 = max(0.55, min(1.0, x1 - pad_x))
    y0 = min(0.45, max(0.0, y0 + pad_y))
    y1 = max(0.55, min(1.0, y1 - pad_y))
    if (x1 - x0) < 0.25 or (y1 - y0) < 0.25:
        return None
    return [round(x0, 5), round(y0, 5), round(x1, 5), round(y1, 5)]


def _detect_medium_120_inner(lin_oriented):
    """Two-stage 120 medium-format border peeling:
    Stage 1 strips outer bright copy-stand light-table backlight.
    Stage 2 strips uniform unexposed clear-base black border inside the 120 film strip
    (e.g. 645 negatives scanned in a wider 6x6 holder)."""
    sv = stats_view(np.clip(lin_oriented, 0.0, 1.0), 800) @ LUMA_W.astype(np.float32)
    h, w = sv.shape
    if h < 32 or w < 32:
        return None

    # Identify which axis carries the bright light-table surround (top/bottom or left/right)
    top_bot_med = float(np.percentile(np.concatenate([sv[: max(4, int(h * 0.08))].ravel(), sv[min(h - 4, int(h * 0.92)) :].ravel()]), 80))
    left_right_med = float(np.percentile(np.concatenate([sv[:, : max(4, int(w * 0.08))].ravel(), sv[:, min(w - 4, int(w * 0.92)) :].ravel()]), 80))
    center_med = float(np.percentile(sv[int(h * 0.3) : int(h * 0.7), int(w * 0.3) : int(w * 0.7)], 50))
    lt_val = max(top_bot_med, left_right_med)
    if lt_val <= max(center_med * 1.4, 0.12):
        return None
    film_thr = lt_val * 0.65

    col_med = np.median(sv[int(h * 0.30) : int(h * 0.70), :], axis=0)
    row_med = np.median(sv[:, int(w * 0.20) : int(w * 0.80)], axis=1)
    inside_x = np.where(col_med < film_thr)[0]
    inside_y = np.where(row_med < film_thr)[0]
    if len(inside_x) < w * 0.25 or len(inside_y) < h * 0.25:
        return None
    fx0, fx1 = int(inside_x[0]), int(inside_x[-1])
    fy0, fy1 = int(inside_y[0]), int(inside_y[-1])

    # Stage 2: peel uniform unexposed clear-base margin along the narrower film axis
    def _peel_1d(strip_2d):
        # strip_2d has shape (L, W_inner): scan inward from 0 and L-1 up to 18%
        L = strip_2d.shape[0]
        if L < 40:
            return 0, L - 1
        p50 = np.percentile(strip_2d, 50, axis=1)
        std = np.std(strip_2d, axis=1)
        band = max(4, int(L * 0.04))
        border_sample = np.concatenate([p50[2 : min(L, 2 + band)], p50[max(0, L - 2 - band) : L - 2]])
        base_lvl = float(np.median(border_sample))
        if base_lvl < 0.02:
            return 0, L - 1
        limit = int(L * 0.18)
        lo_i = 0
        for ii in range(0, limit):
            if p50[ii] < base_lvl * 0.86 or std[ii] > base_lvl * 0.12:
                lo_i = ii
                break
        hi_i = L - 1
        for ii in range(L - 1, L - 1 - limit, -1):
            if p50[ii] < base_lvl * 0.86 or std[ii] > base_lvl * 0.12:
                hi_i = ii
                break
        return lo_i, hi_i

    inner_sub = sv[fy0 : fy1 + 1, fx0 : fx1 + 1]
    py0, py1 = _peel_1d(inner_sub[:, int(inner_sub.shape[1] * 0.12) : int(inner_sub.shape[1] * 0.88)])
    px0, px1 = _peel_1d(inner_sub[int(inner_sub.shape[0] * 0.12) : int(inner_sub.shape[0] * 0.88), :].T)

    x0 = float(fx0 + px0) / w + 0.006
    x1 = float(fx0 + px1) / w - 0.006
    y0 = float(fy0 + py0) / h + 0.006
    y1 = float(fy0 + py1) / h - 0.006
    if (x1 - x0) < 0.25 or (y1 - y0) < 0.25:
        return None
    return [round(max(0.0, x0), 5), round(max(0.0, y0), 5), round(min(1.0, x1), 5), round(min(1.0, y1), 5)]


def refine_roll_crop_consensus(items, max_edge_deviation=0.035, aspect_lock="free"):
    """Apply Roll Gate Consensus across a roll of per-frame crop alignment results.

    Groups frames by canvas aspect (landscape vs portrait) so mixed rolls never conflict.
    When >= 3 frames in a bucket have reliable borders (detected_edges >= 3), computes
    the median physical film gate and snaps any single-frame outlier edge drifting by
    more than max_edge_deviation (caused by light leaks, night skies, or dark roofs)
    back to the roll's true film gate.
    """
    out = [dict(it) for it in items]
    buckets = {}
    for idx, it in enumerate(out):
        sh = it.get("analysis_shape") or [1, 1]
        bucket = "port" if (len(sh) >= 2 and sh[0] > sh[1]) else "land"
        buckets.setdefault(bucket, []).append(idx)

    for bucket, indices in buckets.items():
        reliable = []
        reliable_angles = []
        for idx in indices:
            it = out[idx]
            r = it.get("rect")
            if (it.get("status") != "uncertain" and int(it.get("detected_edges", 0)) >= 3
                    and isinstance(r, (list, tuple)) and len(r) == 4 and r[2] > r[0] and r[3] > r[1]):
                reliable.append(r)
                if it.get("leveled"):
                    reliable_angles.append(float(it.get("angle", 0.0)))
        if len(reliable) < 3:
            if aspect_lock and aspect_lock != "free":
                for idx in indices:
                    it = out[idx]
                    if it.get("status") != "uncertain" and it.get("rect"):
                        it["rect"] = _apply_aspect_lock_rect(it["rect"], it.get("analysis_shape") or [2, 3], aspect_lock)
            continue

        arr = np.asarray(reliable, dtype=np.float64)
        med = np.median(arr, axis=0)
        med_angle = round(float(np.median(reliable_angles)), 2) if reliable_angles else 0.0

        for idx in indices:
            it = out[idx]
            r = it.get("rect")
            sh = it.get("analysis_shape") or [2, 3]
            if it.get("status") == "uncertain" or not r or len(r) != 4 or r[2] <= r[0] or r[3] <= r[1]:
                snapped = [round(float(v), 5) for v in med]
                if aspect_lock and aspect_lock != "free":
                    snapped = _apply_aspect_lock_rect(snapped, sh, aspect_lock)
                it["rect"] = snapped
                it["angle"] = med_angle
                it["status"] = "consensus"
                it["consensus_edges"] = ["left", "top", "right", "bottom"]
                it["consensus_note"] = "按整卷片框共识补全片框"
                continue

            new_r = [float(v) for v in r]
            snapped_edges = []
            for ei, ename in enumerate(("left", "top", "right", "bottom")):
                if abs(new_r[ei] - float(med[ei])) > float(max_edge_deviation):
                    new_r[ei] = float(med[ei])
                    snapped_edges.append(ename)
            if new_r[2] <= new_r[0] + 0.1 or new_r[3] <= new_r[1] + 0.1:
                new_r = [float(v) for v in med]
                snapped_edges = ["left", "top", "right", "bottom"]
            new_r = [round(v, 5) for v in new_r]
            if aspect_lock and aspect_lock != "free":
                new_r = _apply_aspect_lock_rect(new_r, sh, aspect_lock)
            it["rect"] = new_r
            if snapped_edges:
                it["consensus_edges"] = snapped_edges
                it["consensus_note"] = f"已按整卷共识修正离群边（{','.join(snapped_edges)}）"
    return out


def detect_film_frame(lin_oriented, border_mode="auto"):
    """Detect four physical borders with multi-mode scanning awareness:
    - dark_holder: strips opaque film holder (including periodic 35mm sprocket-hole bands,
      outer plastic bezel seams, and defocused macro shadow ramps), then strips any inner
      bright film-base rebate.
    - bright_base: strips bare high-transmittance film base without black borders
      using negative polarity + light-box detrended uniformity (immune to edge lettering).
    - positive_slide: detects bright positive/reversal slide aperture inside dark carrier mask.
    - medium_120: two-stage 120 strip peeling (outer white backlight + inner unexposed film border).
    - coupled X<->Y span re-detection: when one axis has a wide holder (e.g. vertical/645
      frame), restricts perpendicular border sampling strictly inside the valid film span.
    - auto (default): automatically classifies dark_holder vs bright_base vs none.
    Never invents a fallback crop for borderless frames.
    """
    mode = str(border_mode or "auto").strip().lower()
    if mode not in ("auto", "dark_holder", "bright_base", "positive_slide", "medium_120"):
        mode = "auto"
    full = dict(rect=[0.0, 0.0, 1.0, 1.0], confidence=0.0,
                detected_edges=0, status="uncertain", edges={},
                border_type="none", border_mode=mode,
                analysis_shape=list(np.shape(lin_oriented)[:2]))
    if mode == "positive_slide":
        rect = _detect_positive_slide_aperture(lin_oriented)
        if rect is None:
            return full
        return dict(rect=rect, confidence=0.88, detected_edges=4, status="detected",
                    edges={k: dict(offset=0.0, slope=0.0, confidence=0.88, method="positive-slide")
                           for k in ("left", "top", "right", "bottom")},
                    border_type="positive_slide", border_mode=mode,
                    analysis_shape=list(np.shape(lin_oriented)[:2]))
    if mode == "medium_120":
        rect = _detect_medium_120_inner(lin_oriented)
        if rect is None:
            return full
        return dict(rect=rect, confidence=0.86, detected_edges=4, status="detected",
                    edges={k: dict(offset=0.0, slope=0.0, confidence=0.86, method="medium-120")
                           for k in ("left", "top", "right", "bottom")},
                    border_type="medium_120", border_mode=mode,
                    analysis_shape=list(np.shape(lin_oriented)[:2]))
    try:
        a = _film_edge_image(lin_oriented)
    except (ValueError, TypeError):
        return full
    h, w = a.shape[:2]
    detected_type, side_info = _classify_scan_border(a)
    active_type = detected_type if mode == "auto" else mode

    views = dict(
        top=a,
        bottom=a[::-1],
        left=a.transpose(1, 0, 2),
        right=a[:, ::-1].transpose(1, 0, 2),
    )

    # Pass 1: Standard high-precision outer contrast-edge voting
    edges = {name: _detect_outer_edge(view) for name, view in views.items()}

    # Pass 2A: Dark-holder specialized recovery (sprockets, dark interior bezel, defocused ramps, inner rebate)
    if active_type == "dark_holder":
        for name, view in views.items():
            si = side_info[name]
            if edges[name] is None and (si["dark"] or si["soft_ramp"] or (mode == "dark_holder" and si["p15"] < 0.35)):
                edges[name] = _detect_sprocket_or_ramp_edge(
                    view, allow_soft_dark_start=(mode == "dark_holder" or si["soft_ramp"])
                )
            elif edges[name] is not None and (si["dark"] or si["soft_ramp"] or edges[name]["offset"] > view.shape[0] * 0.02):
                # Advance past outer bezel seams (pitch-black interior), sprockets, or continuing shadow ramps
                if si["dark"]:
                    edges[name] = _advance_past_sprocket_or_ramp(view, edges[name])
                else:
                    edges[name] = _advance_past_dark_interior(view, edges[name])
            # If we found an outer dark/sprocket edge, check for an inner bright film-base strip right behind it
            if edges[name] is not None and (
                si["dark"] or edges[name].get("method") in ("dark-ramp", "dark-sprocket")
            ):
                edges[name] = _refine_inner_bright_rebate(view, edges[name])

    # Pass 2B: Bright-base specialized recovery (no black holder, bare bright orange/clear rebate)
    strong_angles = [(1 if name in ('top', 'right') else -1) * np.degrees(np.arctan(edge['slope']))
                     for name, edge in edges.items() if edge is not None and edge['confidence'] >= .75]
    if active_type == "bright_base" or (active_type == "dark_holder" and any(side_info[n]["bright"] for n in views)):
        has_any_edge = any(e is not None for e in edges.values())
        for name, view in views.items():
            if edges[name] is not None:
                continue
            si = side_info[name]
            if active_type == "dark_holder" and not si["bright"]:
                continue
            if not si["bright"] and mode != "bright_base":
                continue
            if strong_angles:
                ref_deg = float(np.median(strong_angles))
                sign = 1 if name in ('top', 'right') else -1
                exp_slope = float(np.tan(np.radians(sign * ref_deg)))
                edge = _detect_bright_base_edge(view, expected_angle_slope=exp_slope)
            else:
                # Run even when Pass 1 found 0 edges (e.g. gentle bright-base negative),
                # using stricter polarity when no other strong physical edge exists yet.
                edge = _detect_bright_base_edge(view, strict_polarity=(not has_any_edge and mode != "bright_base"))
            if edge is not None:
                if strong_angles:
                    angle = (1 if name in ('top', 'right') else -1) * np.degrees(np.arctan(edge['slope']))
                    if min(abs(angle - reference) for reference in strong_angles) > 1.2:
                        continue
                edges[name] = edge

    # Pass 2C: Coupled perpendicular span re-detection (handles vertical/645/offset frames where
    # wide holders on one axis contaminated the scanlines of the perpendicular axis)
    def _edge_inset_px(edge, span):
        if edge is None:
            return 0
        endpoints = [edge['offset'] + edge['slope'] * (t - edge['center']) for t in (0, span - 1)]
        return max(0, int(np.ceil(max(endpoints) + 1.0 + edge['residual'])))

    def _detect_on_cropped_span(full_view, start_c, end_c, side_name):
        sub = full_view[:, start_c:end_c]
        if sub.shape[1] < 48:
            return None
        e = _detect_outer_edge(sub)
        if e is None and mode != "bright_base":
            e = _detect_sprocket_or_ramp_edge(sub, allow_soft_dark_start=(active_type == "dark_holder"))
        if e is None:
            e = _detect_bright_base_edge(sub, strict_polarity=True)
        if e is None:
            return None
        if active_type == "dark_holder":
            e = _advance_past_dark_interior(sub, e)
            e = _refine_inner_bright_rebate(sub, e)
        # Map sub-view center back to full-view center coordinates
        full_center = (full_view.shape[1] - 1) / 2.0
        sub_center_in_full = start_c + e["center"]
        new_offset = e["offset"] + e["slope"] * (full_center - sub_center_in_full)
        return dict(offset=float(new_offset), slope=float(e["slope"]),
                    residual=float(e["residual"]), confidence=float(e["confidence"]),
                    center=full_center, method=e["method"])

    lx_px = _edge_inset_px(edges["left"], h)
    rx_px = _edge_inset_px(edges["right"], h)
    if (lx_px > w * 0.06 or rx_px > w * 0.06) and (edges["top"] is None or edges["bottom"] is None):
        x_lo = min(w - 48, lx_px + 4)
        x_hi = max(x_lo + 48, w - rx_px - 4)
        if x_hi - x_lo >= max(48, int(w * 0.28)):
            for side_name in ("top", "bottom"):
                if edges[side_name] is None:
                    e = _detect_on_cropped_span(views[side_name], x_lo, x_hi, side_name)
                    if e is not None:
                        edges[side_name] = e

    ty_px = _edge_inset_px(edges["top"], w)
    by_px = _edge_inset_px(edges["bottom"], w)
    if (ty_px > h * 0.06 or by_px > h * 0.06) and (edges["left"] is None or edges["right"] is None):
        y_lo = min(h - 48, ty_px + 4)
        y_hi = max(y_lo + 48, h - by_px - 4)
        if y_hi - y_lo >= max(48, int(h * 0.28)):
            for side_name in ("left", "right"):
                if edges[side_name] is None:
                    # Note: left/right views are transposed (axis 1 is original y)
                    e = _detect_on_cropped_span(views[side_name], y_lo, y_hi, side_name)
                    if e is not None:
                        edges[side_name] = e

    # Pass 3: Existing weak-edge recovery (requires independent strong physical-frame evidence)
    strong_angles = [(1 if name in ('top', 'right') else -1) * np.degrees(np.arctan(edge['slope']))
                     for name, edge in edges.items() if edge is not None and edge['confidence'] >= .75]
    if strong_angles:
        for name, view in views.items():
            if edges[name] is not None:
                continue
            edge = _detect_outer_edge(view, soft=True)
            if edge is not None:
                angle = (1 if name in ('top', 'right') else -1) * np.degrees(np.arctan(edge['slope']))
                if min(abs(angle - reference) for reference in strong_angles) <= 1.0:
                    edges[name] = edge
    # Stay inside even tilted borders. The margin is tied to fit uncertainty,
    # not to a fixed percentage of the photograph.
    def inset(edge, span):
        if edge is None:
            return 0.0
        endpoints = [edge['offset'] + edge['slope'] * (t - edge['center'])
                     for t in (0, span - 1)]
        return max(0, max(endpoints) + 1.0 + edge['residual'])
    rect = [inset(edges['left'], h) / w, inset(edges['top'], w) / h,
            1 - inset(edges['right'], h) / w, 1 - inset(edges['bottom'], w) / h]
    if rect[2] - rect[0] < 0.3 or rect[3] - rect[1] < 0.3:
        return full
    found = [e for e in edges.values() if e is not None]
    return dict(analysis_shape=[h, w], rect=[round(float(v), 5) for v in rect],
                confidence=round(float(np.mean([e['confidence'] for e in found])), 3) if found else 0.0,
                detected_edges=len(found), status="detected" if len(found) == 4 else
                "partial" if found else "uncertain", edges=edges,
                border_type=active_type if found else "none",
                border_mode=mode)


def detect_film_rect(lin_oriented, border_mode="auto"):
    """Return normalized crop coordinates; uncertain sides retain the full image."""
    return detect_film_frame(lin_oriented, border_mode=border_mode)['rect']


def _robust_slope(x, y, max_tan, iters=240, thresh=1.5):
    """RANSAC + 总体最小二乘(TLS)拟合直线斜率（借鉴 darktable ashift 的做法）：
    随机取两点定线、统计内点，取内点最多的模型，再对内点用 SVD 精修方向。
    比普通最小二乘更抗齿孔/灰尘/片边文字/漏光等离群点。
    内点太少或斜率超过 max_tan（角度过大，多半误检）则返回 None。"""
    n = len(x)
    if n < 12:
        return None
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    rng = np.random.default_rng(12345)   # 固定种子：同一张图结果可复现
    best_inl = None
    for _ in range(iters):
        i = int(rng.integers(n)); j = int(rng.integers(n))
        if x[i] == x[j]:
            continue
        m = (y[j] - y[i]) / (x[j] - x[i])
        b = y[i] - m * x[i]
        d = np.abs(y - (m * x + b)) / np.hypot(m, 1.0)   # 到直线的垂直距离
        inl = d < thresh
        if best_inl is None or int(inl.sum()) > int(best_inl.sum()):
            best_inl = inl
    if best_inl is None or int(best_inl.sum()) < max(12, int(0.35 * n)):
        return None
    P = np.column_stack([x[best_inl], y[best_inl]])
    P = P - P.mean(axis=0)
    _, _, Vt = np.linalg.svd(P, full_matrices=False)
    dx, dy = Vt[0]
    if abs(dx) < 1e-9:
        return None
    m = dy / dx
    if abs(m) > max_tan:
        return None
    return float(m)


def _frame_level(frame, max_angle=8.0):
    """Consensus of measured frame edges; returns None when angle is unknown."""
    candidates = []
    for name, edge in frame['edges'].items():
        if edge is not None and edge['confidence'] >= 0.55:
            sign = 1 if name in ('top', 'right') else -1
            angle = sign * np.degrees(np.arctan(edge['slope']))
            candidates.append((float(angle), edge['confidence'], name))
    if len(candidates) < 2:
        return None
    # Two adjacent edges can agree accidentally on a bent film edge or subject.
    # Require an opposite pair or three agreeing borders before replacing a manual angle.
    groups = []
    for angle, _, _ in candidates:
        group = [v for v in candidates if abs(v[0] - angle) <= 0.25]
        names = {v[2] for v in group}
        opposite = {'top', 'bottom'} <= names or {'left', 'right'} <= names
        if opposite or len(group) >= 3:
            groups.append((sum(v[1] for v in group) + (0.35 if opposite else 0), group))
    if not groups:
        return None
    group = max(groups, key=lambda v: v[0])[1]
    angle = float(np.average([v[0] for v in group], weights=[v[1] for v in group]))
    if abs(angle) > max_angle:
        return None
    return round(angle, 2) if abs(angle) >= 0.08 else 0.0


def _aligned_frame_rect(frame, angle):
    """Transform frame half-planes, then inscribe a safe axis-aligned rectangle.

    Include the original sensor bounds so rotation can never introduce black
    corners. All calculations use image-edge coordinates (PIL's rotation center).
    No second edge detection on an interpolated/rotated image is needed.
    """
    h, w = frame['analysis_shape']
    center = np.array([w / 2, h / 2])
    rad = np.radians(angle)
    rotation = np.array([[np.cos(rad), np.sin(rad)], [-np.sin(rad), np.cos(rad)]])
    planes = [(np.array([1., 0.]), 0.), (np.array([-1., 0.]), -float(w)),
              (np.array([0., 1.]), 0.), (np.array([0., -1.]), -float(h))]
    for name, edge in frame['edges'].items():
        if edge is None:
            continue
        m = edge['slope']
        # Narrow clean-up margin, sized in analysis pixels plus fit uncertainty.
        margin = 1.0 + edge['residual'] + min(h, w) * 0.002
        b = edge['offset'] + .5 - m * (edge['center'] + .5) + margin
        if name == 'top':
            n = np.array([-m, 1.])
        elif name == 'bottom':
            n = np.array([-m, -1.]); b -= h
        elif name == 'left':
            n = np.array([1., -m])
        else:
            n = np.array([-1., -m]); b -= w
        planes.append((n, b))
    transformed = [(rotation @ n, b + (rotation @ n - n) @ center) for n, b in planes]
    # Near-horizontal/vertical boundaries yield monotone inward updates.
    rect = np.array([0., 0., float(w), float(h)])
    for _ in range(24):
        previous = rect.copy()
        for n, b in transformed:
            nx, ny = n
            if abs(nx) >= abs(ny):
                y = rect[1] if ny >= 0 else rect[3]
                value = (b - ny * y) / nx
                if nx > 0:
                    rect[0] = max(rect[0], value)
                else:
                    rect[2] = min(rect[2], value)
            else:
                x = rect[0] if nx >= 0 else rect[2]
                value = (b - nx * x) / ny
                if ny > 0:
                    rect[1] = max(rect[1], value)
                else:
                    rect[3] = min(rect[3], value)
        if np.max(np.abs(rect - previous)) < 1e-5:
            break
    rect /= np.array([w, h, w, h])
    if rect[2] - rect[0] < .3 or rect[3] - rect[1] < .3:
        return None
    # Round inward, not toward a potentially invalid pixel beyond the boundary.
    rect[:2] = np.ceil(rect[:2] * 1e6) / 1e6
    rect[2:] = np.floor(rect[2:] * 1e6) / 1e6
    return rect.tolist()


def detect_film_alignment(lin_oriented, current_angle=0.0, auto_level=True, reference=None, border_mode="auto", aspect_lock="free"):
    """Joint crop/level from the original image; current angle is an absolute angle.

    Repeated Auto clicks are idempotent. If angle evidence is insufficient, keep
    the user's existing angle and still crop any reliable boundaries.
    """
    def diagnostics(result):
        # Confidence must describe the edges still used after angle-consistency
        # filtering, not the stronger edges we discarded as probable subjects.
        found = [e for e in result.get('edges', {}).values() if e is not None]
        count = len(found)
        mean = float(np.mean([e['confidence'] for e in found])) if found else 0.0
        evidence = mean * count / 4 if result['status'] != 'uncertain' else 0.0
        warnings = []
        if count < 4:
            warnings.append(f"仅实测到 {count} 条片边，请复核其余方向的裁切范围。")
        if result.get('reference_edges'):
            warnings.append("部分边界来自同卷手动参考，不是本张实测结果。")
        if result.get('angle_status') == 'reference':
            warnings.append("校平角来自同卷手动参考，请检查翻拍机位是否一致。")
        elif auto_level and result.get('angle_status') == 'preserved':
            warnings.append("片边角度证据不足，已保留当前校平角。")
        result.update(confidence=round(mean, 3), detected_edges=count,
                      geometry_confidence=round(evidence, 3),
                      confidence_label='high' if evidence >= .8 else
                      'medium' if evidence >= .45 else 'low' if evidence > 0 else 'none',
                      edge_coverage=round(count / 4, 2), warnings=warnings)
        return result

    bmode = str(border_mode or "auto").strip().lower()
    if bmode in ("positive_slide", "medium_120"):
        # Estimate subtle tilt from standard frame edges when available, while using the specialized aperture crop
        base_frame = detect_film_frame(lin_oriented, border_mode="auto")
        est = _frame_level(base_frame) if auto_level else None
        angle = float(current_angle) if (est is None or abs(est) > 2.0) else float(est)
        spec = detect_film_frame(lin_oriented, border_mode=bmode)
        if spec["status"] == "uncertain":
            spec.update(angle=round(float(current_angle), 2), leveled=False, angle_status="preserved")
            return diagnostics(spec)
        rect = _apply_aspect_lock_rect(spec["rect"], spec["analysis_shape"], aspect_lock)
        spec.update(rect=rect, angle=round(angle, 2), leveled=(est is not None and abs(est) <= 2.0),
                    angle_status="detected" if (est is not None and abs(est) <= 2.0) else "preserved")
        return diagnostics(spec)

    frame = detect_film_frame(lin_oriented, border_mode=border_mode)
    # A moved copy stand / different framing must not borrow an unrelated crop.
    if reference is not None:
        measured = _aligned_frame_rect(frame, float(current_angle))
        conflicts = [i for i, name in enumerate(('left', 'top', 'right', 'bottom'))
                     if frame['edges'].get(name) is not None
                     and frame['edges'][name]['confidence'] >= .75
                     and measured is not None and abs(measured[i] - reference['rect'][i]) > .05]
        if conflicts:
            reference = None
    estimated = _frame_level(frame) if auto_level else None
    angle = float(current_angle) if estimated is None else estimated
    borrowed_angle = False
    if (estimated is None and auto_level and abs(current_angle) < 0.01 and
            reference is not None and reference.get('angle') is not None):
        angle = float(reference['angle'])
        borrowed_angle = True
    result = dict(frame, angle=round(angle, 2), leveled=estimated is not None,
                  angle_status='detected' if estimated is not None else 'preserved')
    if frame['status'] == 'uncertain' and reference is None:
        result.update(angle=float(current_angle), leveled=False, angle_status='preserved')
        return diagnostics(result)
    if borrowed_angle:
        result.update(angle_status='reference', leveled=True)
    # A deep edge inconsistent with the rest is probably a road/horizon.
    consistency_angle = estimated
    if consistency_angle is None and reference is not None:
        consistency_angle = reference.get('angle')
    if consistency_angle is not None:
        for name, edge in frame['edges'].items():
            if edge is None:
                continue
            sign = 1 if name in ('top', 'right') else -1
            edge_angle = sign * np.degrees(np.arctan(edge['slope']))
            if abs(edge_angle - consistency_angle) > 1.2:
                result['edges'] = dict(result['edges'])
                result['edges'][name] = None
    rect = _aligned_frame_rect(result, angle)
    if rect is None:
        result.update(rect=[0., 0., 1., 1.], status='uncertain',
                      angle=float(current_angle), leveled=False, angle_status='preserved')
    else:
        reference_edges = []
        if reference is not None:
            for i, name in enumerate(('left', 'top', 'right', 'bottom')):
                if result['edges'].get(name) is None and name in reference.get('stable_edges', ('left', 'top', 'right', 'bottom')):
                    value = reference['rect'][i]
                    rect[i] = max(rect[i], value) if i < 2 else min(rect[i], value)
                    reference_edges.append(name)
        count = sum(e is not None for e in result['edges'].values())
        rect = _apply_aspect_lock_rect(rect, result.get('analysis_shape') or list(np.shape(lin_oriented)[:2]), aspect_lock)
        result.update(rect=rect, detected_edges=count,
                      reference_edges=reference_edges,
                      reference_samples=reference['samples'] if reference_edges or borrowed_angle else 0,
                      status='referenced' if reference_edges else 'detected' if count == 4 else 'partial')
    return diagnostics(result)


def estimate_skew(lin, max_angle=8.0):
    """Return the absolute leveling angle, or zero when evidence is insufficient."""
    angle = _frame_level(detect_film_frame(lin), max_angle)
    return 0.0 if angle is None else angle


def _deskew_lin(lin, angle):
    """按 angle（度，正=逆时针）旋转线性图；每通道用 PIL 'F' 模式保精度，
    expand=False 保持画幅（旋转带入的黑角随后由裁切内缩去掉）。"""
    if abs(angle) < 0.0001:
        return lin
    out = [np.asarray(Image.fromarray(np.ascontiguousarray(lin[..., c]), mode="F")
                      .rotate(angle, resample=Image.BILINEAR, expand=False))
           for c in range(3)]
    return np.ascontiguousarray(np.stack(out, axis=-1))


def _safe_inset_rect(shape, angle):
    """旋转 angle 后能避开黑角的最大居中矩形，返回 [x0,y0,x1,y1]（0~1）。
    旋转产生的黑区只在四角，所以对称向内收，直到矩形四角都落在有效区即可。"""
    h, w = shape[:2]
    if abs(angle) < .0001:
        return [0., 0., 1., 1.]
    theta = np.radians(abs(angle))
    c, s = abs(np.cos(theta)), abs(np.sin(theta))
    # Analytic same-aspect inscribed rectangle; preserve sub-degree precision.
    # Leave one source pixel for bilinear interpolation instead of rounding to 0.5% bands.
    scale = min((w - 2) / (w*c + h*s), (h - 2) / (w*s + h*c))
    if scale <= 0:
        return None
    inset = (1 - min(1, scale)) / 2
    return [inset, inset, 1-inset, 1-inset]


def _rect_intersect(a, b):
    """两个 [x0,y0,x1,y1] 归一化矩形取交集；退化时退回 b（安全框）。"""
    if a is None:
        return b
    x0 = max(a[0], b[0]); y0 = max(a[1], b[1])
    x1 = min(a[2], b[2]); y1 = min(a[3], b[3])
    if x1 - x0 < 0.02 or y1 - y0 < 0.02:
        return b
    return [x0, y0, x1, y1]


def orient_image(lin, rotate=0, flip="none"):
    """按 rotate/flip 调整图像方向（与 crop_rect 的坐标系一致）。

    rotate 是「顺时针」角度（与 CLI --rotate、界面「右转」一致）；
    np.rot90 的正 k 是逆时针，所以这里取负。
    """
    if rotate:
        lin = np.rot90(lin, k=-(rotate // 90) % 4, axes=(0, 1))
    if flip == "h":
        lin = lin[:, ::-1]
    elif flip == "v":
        lin = lin[::-1, :]
    return np.ascontiguousarray(lin)


# --------------------------------------------------------------------------- #
# 核心：去色罩 + 反转
# --------------------------------------------------------------------------- #
def stats_view(lin, max_side=1000):
    """为求百分位做的下采样视图，避免在超大图上算得太慢。"""
    h, w = lin.shape[:2]
    scale = max(h, w) / max_side
    if scale <= 1:
        return lin
    step = int(np.ceil(scale))
    return lin[::step, ::step]


def _rect_px(rect, w, h):
    """把 [x0,y0,x1,y1]（0~1 比例）换成像素整数，做好边界与顺序保护。"""
    x0, y0, x1, y1 = rect
    xa, xb = sorted((int(round(w * x0)), int(round(w * x1))))
    ya, yb = sorted((int(round(h * y0)), int(round(h * y1))))
    xa = max(0, min(xa, w - 2)); xb = max(xa + 2, min(xb, w))
    ya = max(0, min(ya, h - 2)); yb = max(ya + 2, min(yb, h))
    return xa, ya, xb, yb


def _lut1d_apply(x, lut):
    """在线性 [0,1] 网格 LUT 上做快速线性插值（float32，误差 < 1e-6）。"""
    n_m1 = np.float32(lut.shape[0] - 1)
    pos = np.clip(x, np.float32(0.0), np.float32(1.0)) * n_m1
    idx = pos.astype(np.int32)
    np.minimum(idx, lut.shape[0] - 2, out=idx)
    frac = pos - idx
    y0 = lut[idx]
    return y0 + (lut[idx + 1] - y0) * frac


def _tone_curve(P, gamma, contrast):
    """影调：gamma（提亮中间调）+ 对比度 S 曲线（与旧版逻辑一致）。"""
    has_g = bool(gamma and abs(gamma - 1.0) > 1e-3)
    has_c = bool(contrast and abs(contrast) > 1e-3)
    if not has_g and not has_c:
        return P
    if P.size > 250_000:
        grid = np.linspace(0.0, 1.0, 16384, dtype=np.float64)
        y = np.power(grid, 1.0 / float(gamma)) if has_g else grid
        if has_c:
            k = float(contrast)
            d = y - 0.5
            y = np.clip(0.5 + d * (1.0 + k) - (k * 4.0 * d * d * d if k > 0 else 0.0), 0.0, 1.0)
        lut = y.astype(np.float32)
        if decast_accel is not None and decast_accel.AVAILABLE and P.ndim == 3 and P.shape[-1] == 3:
            fast = decast_accel.apply_lut1d(P, lut)
            if fast is not None:
                return fast
        if P.size <= 3_000_000:
            return _lut1d_apply(P, lut)
        out = np.empty_like(P)
        for start in range(0, P.shape[0], 256):
            stop = min(start + 256, P.shape[0])
            out[start:stop] = _lut1d_apply(P[start:stop], lut)
        return out
    if has_g:
        P = np.power(P, np.float32(1.0 / gamma))
    if has_c:
        k = np.float32(contrast)
        d = P - np.float32(0.5)
        if k > 0:
            P = np.clip(np.float32(0.5) + d * (np.float32(1.0) + k) - k * np.float32(4.0) * d * d * d,
                        np.float32(0.0), np.float32(1.0))
        else:
            P = np.clip(np.float32(0.5) + d * (np.float32(1.0) + k),
                        np.float32(0.0), np.float32(1.0))
    return P


def apply_dye_unmix(D_rel, strength):
    """密度空间 3×3 CMY 染料串扰解耦（灵感来自窄带 RGB 扫描光源 Scanlight）。

    普通白光灯箱翻拍彩色负片时，CMY 三层染料的吸收光谱重叠会导致通道串扰；
    在扣除片基后的相对密度空间施加行和为 1 的逆串扰矩阵，可在保持中性灰完全
    不变的前提下显著提升色彩分离度与通透感。strength 范围 0~1。
    """
    s = float(np.clip(strength or 0.0, 0.0, 1.0))
    if s < 1e-3:
        return D_rel
    # 行和严格为 0 的去串扰增量矩阵：I + s * K 的每行和为 1.0（中性灰严格不变）
    K = np.array([
        [0.22, -0.16, -0.06],
        [-0.10, 0.24, -0.14],
        [-0.04, -0.14, 0.18],
    ], dtype=np.float32)
    M = np.eye(3, dtype=np.float32) + np.float32(s) * K
    return D_rel @ M.T


def wb_smart_grey_edge(P, stats_P=None):
    """智能灰边白平衡（Grey-Edge + 黑体色温物理约束）。

    相比传统灰世界（按像素面积求均值，大面积蓝天/绿地/夕阳必偏色），
    优先统计画面「边缘梯度」处的色彩均值（纯色天空与背景内部梯度为 0），
    再与中间调中立像素融合，并在红蓝（色温）/绿品红（色调）空间对非物理的
    绿-品红偏色做强阻尼，显著提高复杂场景与单主色画面的自动白平衡稳健性。
    """
    src = stats_view(P if stats_P is None else stats_P, max_side=640)
    if src.shape[0] < 4 or src.shape[1] < 4:
        return P
    Y = src @ LUMA_W.astype(src.dtype)
    valid = (Y > np.float32(0.08)) & (Y < np.float32(0.94))
    if int(valid.sum()) < 64:
        return P
    # 1) Grey-Edge：用一阶差分梯度的局部幅值做权重，忽略大面积单色天空/墙面
    gx = np.abs(src[:, 1:, :] - src[:, :-1, :]).max(axis=-1)
    gy = np.abs(src[1:, :, :] - src[:-1, :, :]).max(axis=-1)
    edge = np.zeros_like(Y)
    edge[:, :-1] += gx
    edge[:-1, :] += gy
    edge *= valid
    e_hi = float(np.percentile(edge[valid], 98)) if valid.any() else 0.0
    if e_hi > 1e-4:
        # 裁掉极端锐利噪点/高对比色边，防止单条彩色边主导
        w_edge = np.minimum(edge, np.float32(e_hi))
        w_sum = float(w_edge.sum())
    else:
        w_sum = 0.0
    if w_sum > 1e-3:
        ge_mean = (src * w_edge[..., None]).reshape(-1, 3).sum(axis=0, dtype=np.float64) / w_sum
    else:
        ge_mean = None

    # 2) 中高调低饱和中立区均值（稳健保底）
    cmax = src.max(axis=-1)
    cmin = src.min(axis=-1)
    sat = (cmax - cmin) / np.maximum(cmax, np.float32(1e-4))
    neutral_mask = (Y > np.float32(0.18)) & (Y < np.float32(0.88)) & (sat < np.float32(0.42))
    if int(neutral_mask.sum()) > max(64, int(0.03 * Y.size)):
        mid_mean = src[neutral_mask].mean(axis=0, dtype=np.float64)
    else:
        mid_mean = src[valid].mean(axis=0, dtype=np.float64)

    est = (0.65 * ge_mean + 0.35 * mid_mean) if ge_mean is not None else mid_mean
    est = np.clip(est, 1e-4, None)
    # 3) 黑体色温物理约束：在 log 通道增益中保留红蓝轴，抑制非物理的绿/品红偏移
    log_g = np.log(est.mean() / est)
    temp_axis = 0.5 * (log_g[0] - log_g[2])          # 暖-冷色温轴
    tint_axis = log_g[1] - 0.5 * (log_g[0] + log_g[2])  # 绿-品红色调轴
    # 黑体光源主要沿温轴变化，色调轴阻尼 0.55 并限制幅度，避免把草地/肤色拉坏
    temp_axis = float(np.clip(temp_axis, -0.45, 0.45))
    tint_axis = float(np.clip(tint_axis * 0.55, -0.22, 0.22))
    gains = np.exp(np.array([temp_axis - tint_axis * 0.5,
                             tint_axis * 0.5,
                             -temp_axis - tint_axis * 0.5], dtype=np.float64))
    gains = np.clip(gains / gains.mean(), 0.58, 1.75).astype(np.float32)
    out = P * gains
    np.clip(out, np.float32(0.0), np.float32(1.0), out=out)
    return out


def suppress_crossover(P, stats_P=None, strength=0.0):
    """暗部/高光分区域去交叉偏色（Crossover Suppression）。

    彩色负片常见「暗部偏品红/青、高光偏绿/黄」的交叉偏色。本函数在保持中间调
    不变的前提下，分别估计暗部与高光的色度残差并做平滑局部抵消。
    strength 范围 0~1。
    """
    s = float(np.clip(strength or 0.0, 0.0, 1.0))
    if s < 1e-3:
        return P
    src = stats_view(P if stats_P is None else stats_P, max_side=512)
    Y = src @ LUMA_W.astype(src.dtype)
    sh_mask = (Y > np.float32(0.04)) & (Y < np.float32(0.24))
    hl_mask = (Y > np.float32(0.76)) & (Y < np.float32(0.96))

    def _residual(mask):
        if int(mask.sum()) < max(48, int(0.015 * Y.size)):
            return np.zeros(3, dtype=np.float32)
        pix = src[mask]
        lum = Y[mask]
        chroma = pix - lum[..., None]
        med = np.median(chroma, axis=0)
        # 剔除纯色主体（若色度中位数过大，说明是真实彩色物体而非色偏，保守衰减）
        mag = float(np.linalg.norm(med))
        damp = 1.0 / (1.0 + (mag / 0.09) ** 2)
        return np.clip(med * damp, -0.06, 0.06).astype(np.float32)

    sh_bias = _residual(sh_mask) * np.float32(s * 0.85)
    hl_bias = _residual(hl_mask) * np.float32(s * 0.85)
    if float(np.abs(sh_bias).max()) < 1e-4 and float(np.abs(hl_bias).max()) < 1e-4:
        return P
    zero, one = np.float32(0.0), np.float32(1.0)
    luma_w = LUMA_W.astype(P.dtype)

    def _apply(tile):
        Yt = tile @ luma_w
        invY = one - Yt
        w_sh = (invY * invY * invY)[..., None]
        w_hl = (Yt * Yt * Yt)[..., None]
        out = tile - w_sh * sh_bias - w_hl * hl_bias
        np.clip(out, zero, one, out=out)
        return out

    if P.size <= 3_000_000:
        return _apply(P)
    res = np.empty_like(P)
    for start in range(0, P.shape[0], 256):
        stop = min(start + 256, P.shape[0])
        res[start:stop] = _apply(P[start:stop])
    return res


def apply_filmic_rolloff(P, strength=0.0):
    """AgX 风格电影感高光滚降（Highlight Rolloff + 自然高光去饱和）。

    高亮区域（> 0.62）平滑向中性相纸白压缩并温和降低高光过饱和，消除数字硬截断
    与亮部色相偏移，同时保持暗部与中间调完全不动。strength 范围 0~1。
    """
    s = float(np.clip(strength or 0.0, 0.0, 1.0))
    if s < 1e-3:
        return P
    knee = np.float32(0.62)
    span = np.float32(1.0 - 0.62)
    inv_span = np.float32(1.0 / 0.38)
    sf = np.float32(s)
    zero, one = np.float32(0.0), np.float32(1.0)
    luma_w = LUMA_W.astype(P.dtype)

    # 预计算 1D 肩部软压缩 LUT（速度极快，误差 < 1e-6）
    grid = np.linspace(0.0, 1.0, 4096, dtype=np.float64)
    over = np.maximum(grid - 0.62, 0.0) / 0.38
    # 指数软肩：过膝盖后平滑趋近 1.0，一阶连续（C1）
    compressed = 0.62 + 0.38 * (1.0 - np.exp(-over * (1.0 + 1.35 * s))) / (1.0 - np.exp(-(1.0 + 1.35 * s)))
    shoulder = np.where(grid > 0.62, grid * (1.0 - s) + compressed * s, grid).astype(np.float32)

    def _apply(tile):
        Yt = tile @ luma_w
        # 高光自然去饱和（类似 AgX inset 效果，仅在亮部生效）
        t = np.clip((Yt - knee) * inv_span, zero, one)
        desat = t * t * (sf * np.float32(0.45))
        mixed = tile + (Yt[..., None] - tile) * desat[..., None]
        return _lut1d_apply(mixed, shoulder)

    if P.size <= 3_000_000:
        return _apply(P)
    out = np.empty_like(P)
    for start in range(0, P.shape[0], 256):
        stop = min(start + 256, P.shape[0])
        out[start:stop] = _apply(P[start:stop])
    return out


def negadoctor(lin, dmin, args, stats_lin=None):
    """darktable negadoctor 负转正（逐通道），比线性密度拉伸更"胶片化"：
    密度相对片基 Dmin 取对数、D_max 定反差、相纸 gamma、外加高光指数柔化(soft-clip)。

    darktable 的默认参数假定扫描件已归一化到片基≈1、且密度范围完整；翻拍负片往往偏暗、
    动态范围压缩，直接套会一片死黑。因此这里在保持公式结构的前提下做标量自动曝光：
    让最亮的场景（负片最密处）映到接近白，三个通道共用曝光系数。
    nd_exposure 作为全局亮度增益微调（默认 1.0），nd_gamma 控制反差。"""
    THR = 2.3283e-10
    Dmax = float(getattr(args, "nd_dmax", 2.046))
    offset = float(getattr(args, "nd_offset", -0.05))
    black = float(getattr(args, "nd_black", 0.0755))
    gamma = float(getattr(args, "nd_gamma", 4.0))
    softclip = float(getattr(args, "nd_softclip", 0.75))
    gain = float(getattr(args, "nd_exposure", 1.0))
    if not np.isfinite([Dmax, offset, black, gamma, softclip, gain]).all():
        raise ValueError("negadoctor 参数必须是有限数")
    if Dmax <= 0 or gamma <= 0 or gain < 0 or not 0 <= softclip <= 1:
        raise ValueError("negadoctor 需要 Dmax/gamma > 0、exposure >= 0、softclip 在 0~1")
    dmin = np.asarray(dmin, dtype=np.float64).reshape(3)
    if not np.isfinite(dmin).all():
        raise ValueError("片基取样无效，请重新选择有效区域")
    dmin = np.maximum(dmin, THR)

    # 1) 在下采样统计图上精确（float64）求标量自动曝光系数
    sv = stats_view(lin) if stats_lin is None else stats_lin
    sv_x = np.maximum(sv.astype(np.float64), THR)
    sv_corr = np.log10(sv_x / dmin.reshape(1, 1, 3)) / Dmax + offset
    view = np.power(10.0, np.clip(sv_corr, -300.0, 300.0)).reshape(-1, 3)
    ten_lo = float(np.percentile(view @ np.array([0.299, 0.587, 0.114], dtype=np.float64), 0.5))
    auto_exp = 1.0 / max(1.0 + black - ten_lo, 1e-3)
    exp = auto_exp * gain
    scc = max(1.0 - softclip, 1e-4)
    g_clamped = min(gamma, 100.0)

    # 2) negadoctor 是严格的逐通道 1D 函数：用 sqrt(x) 非均匀 16384 级 float64 LUT
    #    暗部（x≈1e-5）步长仅 1.2e-6（优于 16bit 精度），速度比逐像素 float64 pow 快 30~50 倍。
    n_lut = 16384
    u = np.linspace(0.0, 1.0, n_lut, dtype=np.float64)
    x_grid = np.maximum(u * u, THR)
    luts = []
    for c in range(3):
        corr = np.log10(x_grid / dmin[c]) / Dmax + offset
        ten = np.power(10.0, np.clip(corr, -300.0, 300.0))
        print_lin = np.maximum(exp * (1.0 + black - ten), 0.0)
        pg = np.power(np.minimum(print_lin, 100.0), g_clamped)
        y = np.where(pg > softclip,
                     softclip - np.expm1(-np.maximum(pg - softclip, 0.0) / scc) * scc,
                     pg)
        luts.append(np.clip(y, 0.0, 1.0).astype(np.float32))

    if decast_accel is not None and decast_accel.AVAILABLE:
        fast = decast_accel.negadoctor_lut(lin, luts)
        if fast is not None:
            return fast

    out = np.empty(lin.shape, dtype=np.float32)
    zero, one = np.float32(0.0), np.float32(1.0)
    n_m1 = np.float32(n_lut - 1)
    strip = 256 if lin.size > 1_500_000 else lin.shape[0]
    for start in range(0, lin.shape[0], strip):
        stop = min(start + strip, lin.shape[0])
        tile = lin[start:stop]
        for c in range(3):
            pos = np.sqrt(np.clip(tile[..., c], zero, one)) * n_m1
            idx = pos.astype(np.int32)
            np.minimum(idx, n_lut - 2, out=idx)
            frac = pos - idx
            lut = luts[c]
            y0 = lut[idx]
            out[start:stop, :, c] = y0 + (lut[idx + 1] - y0) * frac
    return out


def convert_base(lin, args):
    """管线前半（重活）：方向 → 裁切 → (按 mode 反转/拉伸)
    → 白平衡(取样点优先于灰世界) → 色温/色调
    → [直方图匹配] 或 [gamma → 对比度]。

    返回 (P, vin_rect)：P 是 0~1 显示值，vin_rect 是晕影的参照矩形
    （预览「整幅显示+裁切框」时=裁切框，其余=None）。
    界面把这半段的结果按参数缓存起来，拖 LR 精调滑杆时只重算后半段
    （参考 darktable pixelpipe 的分阶段缓存思路）。
    """
    eps = 1e-5
    mode = getattr(args, "mode", "color")  # color / bw / positive

    # 1) 方向先做（旋转/镜像）——这样裁切坐标就是最终显示方向，所见即所裁
    lin = orient_image(lin, getattr(args, "rotate", 0),
                       getattr(args, "flip", "none"))

    # 1.5) 自动校平：按 level_angle 去斜。旋转会带入黑角，没有显式裁切框时
    #      用 _safe_inset_rect 算出避开黑角的最大矩形当裁切框。
    _lvl = float(getattr(args, "level_angle", 0.0) or 0.0)
    _safe_rect = None
    if abs(_lvl) >= 0.0001:
        lin = _deskew_lin(lin, _lvl)
        # 非「整幅预览」时算安全内缩框；下面裁切框会和它取交集，任意角度都不出黑角
        if not getattr(args, "stats_rect", None):
            _safe_rect = _safe_inset_rect(lin.shape[:2], _lvl)

    # Film base usually lies outside the final crop. Sampling must retain the
    # oriented, leveled full image rather than clamp a removed border onto the
    # nearest image pixel (which previously produced a false base measurement).
    sample_source = lin

    # 2) 裁切
    #    crop_rect: 任意位置矩形裁切（会真正裁掉，用于导出/最终结果）
    #    stats_rect: 只把这块区域用于算色阶/白平衡，但输出仍是整幅（预览定位裁切框用）
    #    crop: 老的居中比例裁切（向后兼容）
    crop_rect = getattr(args, "crop_rect", None)
    if _safe_rect is not None:               # 去斜后：用户裁切框与安全框取交集去黑角
        crop_rect = _rect_intersect(crop_rect, _safe_rect)
    stats_rect = getattr(args, "stats_rect", None)
    h, w = lin.shape[:2]
    off_x, off_y = 0, 0  # 裁切偏移，用于把 wb_point 换算到裁切后坐标

    if crop_rect:
        xa, ya, xb, yb = _rect_px(crop_rect, w, h)
        lin = lin[ya:yb, xa:xb]
        off_x, off_y = xa, ya
        stats_lin = lin
    elif getattr(args, "crop", 0) and not stats_rect:
        cy, cx = int(h * args.crop), int(w * args.crop)
        if h - 2 * cy > 4 and w - 2 * cx > 4:
            lin = lin[cy:h - cy, cx:w - cx]
            off_x, off_y = cx, cy
        stats_lin = lin
    elif stats_rect:
        xa, ya, xb, yb = _rect_px(stats_rect, w, h)
        stats_lin = lin[ya:yb, xa:xb]
    else:
        stats_lin = lin

    # 晕影参照矩形：预览（整幅显示+裁切框）时以裁切框为画面，导出/CLI 用整幅
    vin_rect = stats_rect if (stats_rect and not crop_rect) else None

    # 白点取样坐标：0~1 比例，基于「方向调整后的整幅图」（与 crop_rect 同一坐标系），
    # 这里换算成裁切后图像里的像素坐标。新版 UI 传 wb_rect，旧参数可继续传 wb_point。
    wb_rect = getattr(args, "wb_rect", None)
    wb_point = getattr(args, "wb_point", None)
    wb_sample_rect = None
    wb_px = None
    if wb_rect is not None and mode != "bw":
        if isinstance(wb_rect, dict):
            x0, y0, x1, y1 = (wb_rect.get("x0"), wb_rect.get("y0"),
                              wb_rect.get("x1"), wb_rect.get("y1"))
        else:
            x0, y0, x1, y1 = wb_rect
        x0, y0, x1, y1 = [float(v) for v in (x0, y0, x1, y1)]
        xa = int(round(min(x0, x1) * w)) - off_x
        xb = int(round(max(x0, x1) * w)) - off_x
        ya = int(round(min(y0, y1) * h)) - off_y
        yb = int(round(max(y0, y1) * h)) - off_y
        wb_sample_rect = (xa, ya, xb, yb)
    elif wb_point is not None and mode != "bw":
        wb_px = (int(round(float(wb_point[0]) * w)) - off_x,
                 int(round(float(wb_point[1]) * h)) - off_y)

    # darktable negadoctor 式引导取样（都可选，缺省走自动流程）：
    #   film_base_rect 片基 → 去色罩锚点；shadow_rect 暗部 → 黑点；
    #   highlight_rect 亮部 → 白点。坐标同 wb_rect（方向调整后整幅 0~1 比例）。
    def _sample_lin_median(rect):
        if rect is None:
            return None
        if isinstance(rect, dict):
            x0, y0, x1, y1 = (rect.get("x0"), rect.get("y0"),
                              rect.get("x1"), rect.get("y1"))
        else:
            x0, y0, x1, y1 = rect
        x0, y0, x1, y1 = [float(v) for v in (x0, y0, x1, y1)]
        xa = int(round(min(x0, x1) * w))
        xb = int(round(max(x0, x1) * w))
        ya = int(round(min(y0, y1) * h))
        yb = int(round(max(y0, y1) * h))
        hh2, ww2 = sample_source.shape[:2]
        xa = max(0, min(xa, ww2 - 1)); xb = max(xa + 1, min(xb, ww2))
        ya = max(0, min(ya, hh2 - 1)); yb = max(ya + 1, min(yb, hh2))
        return np.median(np.clip(sample_source[ya:yb, xa:xb], eps, 1.0)
                         .reshape(-1, 3), axis=0)

    _fb = _sample_lin_median(getattr(args, "film_base_rect", None))
    _sh = _sample_lin_median(getattr(args, "shadow_rect", None))
    _hl = _sample_lin_median(getattr(args, "highlight_rect", None))
    film_base_density = None if _fb is None else -np.log10(_fb)
    shadow_density = None if _sh is None else -np.log10(_sh)
    highlight_density = None if _hl is None else -np.log10(_hl)

    use_margin = (getattr(args, "margin", 0) > 0
                  and not crop_rect and not stats_rect)

    def _trim_margin(V):
        # 只用中心区域统计，避开片基边框 / 漏光（仅在没有裁切/统计矩形时）
        if not use_margin:
            return V
        hh, ww = V.shape[:2]
        m = args.margin
        y0, y1 = int(hh * m), int(hh * (1 - m))
        x0, x1 = int(ww * m), int(ww * (1 - m))
        if y1 > y0 and x1 > x0:
            return V[y0:y1, x0:x1]
        return V

    black_pct = getattr(args, "black_pct", 0.5)
    white_pct = getattr(args, "white_pct", 99.7)

    # 3) 按 mode 做反转 / 拉伸
    if mode == "bw":
        # 黑白负片：用线性亮度算密度 D=-log10(luma)，单通道黑白点归一，
        # 输出 R=G=B。跳过 白平衡/temp/tint/饱和度/色度降噪/直方图匹配。
        Wl = LUMA_W.astype(lin.dtype)
        luma = np.clip(lin @ Wl, eps, 1.0)
        D1 = -np.log10(luma)
        Dv = _trim_margin(-np.log10(
            np.clip(stats_view(stats_lin) @ Wl, eps, 1.0)))
        bp = np.percentile(Dv, black_pct)
        wp = np.percentile(Dv, white_pct)
        if wp - bp < 1e-6:
            wp = bp + 1e-6
        P1 = np.clip((D1 - bp) / (wp - bp), 0.0, 1.0)
        P1 = _tone_curve(P1, getattr(args, "gamma", 1.8),
                         getattr(args, "contrast", 0.08))
        P = np.clip(np.stack([P1] * 3, axis=-1), 0.0, 1.0)
        return P, vin_rect  # 后续 LR 精调/锐化/晕影在 apply_finishing 里做

    if mode == "positive":
        # 正片（E-6/幻灯片）：不做密度反转。用亮度的黑白点做统一线性拉伸
        # （三通道同一系数，保留原片色彩），其余影调管线照常。
        Wl = LUMA_W.astype(lin.dtype)
        lv = _trim_margin(np.clip(stats_view(stats_lin), 0.0, 1.0)) @ Wl
        bp = float(np.percentile(lv, black_pct))
        wp = float(np.percentile(lv, white_pct))
        if wp - bp < 1e-6:
            wp = bp + 1e-6
        P = np.clip((lin - bp) / (wp - bp), 0.0, 1.0)
    elif getattr(args, "negadoctor", False):
        # 彩色负片 · negadoctor 引擎（可选）：先定每通道片基 Dmin，再套 darktable 公式
        roll_dmin = getattr(args, "roll_dmin", None)
        if film_base_density is not None:           # 片基取样最准
            dmin = np.power(10.0, -film_base_density)
        elif getattr(args, "base_rect", None):
            x, y, bw, bh = args.base_rect
            dmin = np.median(np.clip(lin[y:y + bh, x:x + bw], eps, 1.0)
                             .reshape(-1, 3), axis=0)
        elif roll_dmin is not None and len(roll_dmin) == 3:
            dmin = np.clip(np.asarray(roll_dmin, dtype=np.float32), eps, 1.0)
        else:                                       # 自动：片基≈负片最亮（高百分位）
            Vv = _trim_margin(np.clip(stats_view(stats_lin), eps, 1.0))
            dmin = np.percentile(Vv.reshape(-1, 3), 99.5, axis=0)
        P = negadoctor(lin, dmin, args,
                       stats_lin=_trim_margin(np.clip(stats_view(stats_lin), eps, 1.0)))
    else:
        # 彩色负片：密度空间去色罩 + 反转（可选 3×3 染料串扰解耦与整卷片基锁定）
        sv = _trim_margin(np.clip(stats_view(stats_lin), eps, 1.0))
        Dv = -np.log10(sv)  # 下采样统计用

        base_density = None
        if getattr(args, "base_rect", None):
            # 老参数：像素坐标片基矩形（橙色片基，无影像区）锚定色罩黑点
            x, y, bw, bh = args.base_rect
            patch = np.clip(lin[y:y + bh, x:x + bw], eps, 1.0)
            base_lin = np.median(patch.reshape(-1, 3), axis=0)
            base_density = -np.log10(base_lin)  # 每通道片基密度 = 黑点
        roll_dmin = getattr(args, "roll_dmin", None)
        roll_density = None
        if roll_dmin is not None and len(roll_dmin) == 3:
            rd = np.clip(np.asarray(roll_dmin, dtype=np.float64), eps, 1.0)
            if np.isfinite(rd).all():
                roll_density = -np.log10(rd)

        dye_unmix = float(np.clip(getattr(args, "dye_unmix", 0.0) or 0.0, 0.0, 1.0))

        # 黑点优先级：暗部取样 > 片基取样(新/老) > 整卷片基锁定 > 自动百分位
        # 白点优先级：亮部取样 > 自动百分位
        bps = np.empty(3, dtype=np.float32)
        wps = np.empty(3, dtype=np.float32)
        for c in range(3):
            col = Dv[..., c].reshape(-1)
            if shadow_density is not None:
                bp = float(shadow_density[c])
            elif film_base_density is not None:
                bp = float(film_base_density[c])
            elif base_density is not None:
                bp = float(base_density[c])
            elif roll_density is not None:
                bp = float(roll_density[c])
            else:
                bp = float(np.percentile(col, black_pct))
            if highlight_density is not None:
                wp = float(highlight_density[c])
            else:
                wp = float(np.percentile(col, white_pct))
            if wp < bp:            # 取样反了也不崩坏：黑白点自动摆正
                bp, wp = wp, bp
            if wp - bp < 1e-6:
                wp = bp + 1e-6
            bps[c] = bp
            wps[c] = wp

        if dye_unmix >= 1e-3:
            # 在扣除片基的相对密度空间解耦 CMY 染料串扰，再重估归一化跨度保持动态范围
            Dv_rel = apply_dye_unmix(Dv - bps, dye_unmix)
            u_bp = np.percentile(Dv_rel.reshape(-1, 3), black_pct, axis=0).astype(np.float32)
            u_wp = np.percentile(Dv_rel.reshape(-1, 3), white_pct, axis=0).astype(np.float32)
            u_span = np.maximum(u_wp - u_bp, np.float32(1e-6))
            inv_span = np.float32(1.0) / u_span
            K_unmix = np.array([
                [0.22, -0.16, -0.06],
                [-0.10, 0.24, -0.14],
                [-0.04, -0.14, 0.18],
            ], dtype=np.float32)
            unmix_mat = np.eye(3, dtype=np.float32) + np.float32(dye_unmix) * K_unmix
        else:
            inv_span = np.float32(1.0) / np.maximum(wps - bps, np.float32(1e-6))
            u_bp = None
            unmix_mat = None

        fast_P = (decast_accel.density_invert(lin, bps, inv_span, unmix_mat, u_bp, eps)
                  if (decast_accel is not None and decast_accel.AVAILABLE) else None)
        if fast_P is not None:
            P = fast_P
        else:
            # 分条带就地执行密度转换，大幅降低 24MP+ 导出峰值内存与带宽开销
            P = np.empty(lin.shape, dtype=np.float32)
            neg_log10_of_2 = np.float32(-0.3010299956639812)
            eps_f = np.float32(eps)
            zero, one = np.float32(0.0), np.float32(1.0)
            strip = 256 if lin.size > 1_500_000 else lin.shape[0]
            for start in range(0, lin.shape[0], strip):
                stop = min(start + strip, lin.shape[0])
                tile = np.clip(lin[start:stop], eps_f, one)
                D_tile = np.log2(tile)
                D_tile *= neg_log10_of_2
                D_tile -= bps
                if dye_unmix >= 1e-3:
                    D_tile = apply_dye_unmix(D_tile, dye_unmix)
                    D_tile -= u_bp
                D_tile *= inv_span
                np.clip(D_tile, zero, one, out=P[start:stop])

    # 4) 白平衡：框选/取样点优先于自动白平衡
    if wb_sample_rect is not None:
        P = wb_from_sample(P, rect=wb_sample_rect)
    elif wb_px is not None:
        P = wb_from_point(P, wb_px[0], wb_px[1])

    if getattr(args, "_ref_cdfs", None) is not None:
        # 有参照图：直接做直方图匹配，转移参照的色调与色彩
        # （覆盖手动色调；temp/tint 与灰世界白平衡在此模式下跳过）
        P = hist_match(P, args._ref_centers, args._ref_cdfs)
    else:
        wb_mode = getattr(args, "wb", "gray")
        wb_stats = P
        if stats_rect and not crop_rect:
            xa, ya, xb, yb = _rect_px(stats_rect, w, h)
            wb_stats = P[ya:yb, xa:xb]
        wb_stats_trimmed = _trim_margin(wb_stats)
        if wb_sample_rect is None and wb_px is None and wb_mode == "smart":
            P = wb_smart_grey_edge(P, wb_stats_trimmed)
        elif wb_sample_rect is None and wb_px is None and wb_mode == "gray":
            # 灰世界白平衡（在已反转的正片上做，去掉残留偏色）
            # 只用「中间调」像素估计：排除接近黑的片基/边框和过曝高光，更稳健
            flat = stats_view(wb_stats_trimmed).reshape(-1, 3)
            lum = flat @ LUMA_W.astype(flat.dtype)
            mask = (lum > np.float32(0.15)) & (lum < np.float32(0.9))
            sample = flat[mask] if mask.sum() > 0.02 * len(flat) else flat
            mean = sample.mean(axis=0)
            g = mean.mean()
            scale = np.clip(g / np.clip(mean, 1e-4, None), 0.5, 2.0).astype(np.float32)
            if decast_accel is not None and decast_accel.AVAILABLE:
                P = decast_accel.scale_lut1d(P, scale, None, inplace=True)
            else:
                P = np.clip(P * scale, np.float32(0.0), np.float32(1.0))

        # 4.5) 暗部/高光分区域去交叉偏色（可选）
        crossover = float(getattr(args, "auto_crossover", 0.0) or 0.0)
        if crossover > 1e-3:
            c_stats = P
            if stats_rect and not crop_rect:
                xa, ya, xb, yb = _rect_px(stats_rect, w, h)
                c_stats = P[ya:yb, xa:xb]
            P = suppress_crossover(P, _trim_margin(c_stats), crossover)

        # 5) 色温/色调 + 6) 影调（gamma + S 曲线）融合执行
        temp_v = float(getattr(args, "temp", 0.0) or 0.0)
        tint_v = float(getattr(args, "tint", 0.0) or 0.0)
        do_tc = (mode == "positive" or not getattr(args, "negadoctor", False))
        gamma_v = float(getattr(args, "gamma", 1.8)) if do_tc else 1.0
        contrast_v = float(getattr(args, "contrast", 0.08)) if do_tc else 0.0
        has_tt = abs(temp_v) >= 1e-3 or abs(tint_v) >= 1e-3
        has_tc = do_tc and (abs(gamma_v - 1.0) > 1e-3 or abs(contrast_v) > 1e-3)
        if decast_accel is not None and decast_accel.AVAILABLE and (has_tt or has_tc):
            gains = (1.0, 1.0, 1.0)
            if has_tt:
                t = float(np.clip(temp_v, -100.0, 100.0)) / 100.0
                ti = float(np.clip(tint_v, -100.0, 100.0)) / 100.0
                gv = np.array([1.0 + 0.3 * t, 1.0 - 0.3 * ti, 1.0 - 0.3 * t], dtype=np.float64)
                gv /= gv.mean()
                gains = tuple(gv.tolist())
            lut = None
            if has_tc:
                grid = np.linspace(0.0, 1.0, 16384, dtype=np.float64)
                y = np.power(grid, 1.0 / gamma_v) if abs(gamma_v - 1.0) > 1e-3 else grid
                if abs(contrast_v) > 1e-3:
                    d = y - 0.5
                    y = np.clip(0.5 + d * (1.0 + contrast_v) - (contrast_v * 4.0 * d * d * d if contrast_v > 0 else 0.0), 0.0, 1.0)
                lut = y.astype(np.float32)
            P = decast_accel.scale_lut1d(P, gains, lut, inplace=True)
        else:
            P = apply_temp_tint(P, temp_v, tint_v)
            if do_tc:
                P = _tone_curve(P, gamma_v, contrast_v)

    return P, vin_rect


def apply_finishing(P, args, vin_rect=None):
    """管线后半（轻活，LR 精调）：曝光/高光阴影/白黑场 → 曲线
    → HSL/鲜艳度 → 饱和度 → AgX 高光滚降 → 明度降噪 → 锐化 → 色度降噪 → 晕影。

    输入是 convert_base 的输出（或其缓存），全程不改写传入数组，
    所以缓存的 base 可以反复复用。大图时把所有逐像素精调融合在 256 行条带内，
    使中间结果常驻 L2 缓存，显著加速全分辨率导出。
    """
    mode = getattr(args, "mode", "color")
    exposure = getattr(args, "exposure", 0.0)
    highlights = getattr(args, "highlights", 0.0)
    shadows = getattr(args, "shadows", 0.0)
    whites = getattr(args, "whites", 0.0)
    blacks = getattr(args, "blacks", 0.0)
    curve = getattr(args, "curve", None)
    curve_r = None if mode == "bw" else getattr(args, "curve_r", None)
    curve_g = None if mode == "bw" else getattr(args, "curve_g", None)
    curve_b = None if mode == "bw" else getattr(args, "curve_b", None)
    hsl = None if mode == "bw" else getattr(args, "hsl", None)
    vibrance = 0.0 if mode == "bw" else getattr(args, "vibrance", 0.0)
    saturation = 1.0 if mode == "bw" else getattr(args, "saturation", 1.0)
    filmic = float(getattr(args, "filmic_rolloff", 0.0) or 0.0)

    def _build_filmic_lut(s):
        grid = np.linspace(0.0, 1.0, 4096, dtype=np.float64)
        over = np.maximum(grid - 0.62, 0.0) / 0.38
        compressed = 0.62 + 0.38 * (1.0 - np.exp(-over * (1.0 + 1.35 * s))) / (1.0 - np.exp(-(1.0 + 1.35 * s)))
        return np.where(grid > 0.62, grid * (1.0 - s) + compressed * s, grid).astype(np.float32)

    owned = False
    if decast_accel is not None and decast_accel.AVAILABLE:
        ev = float(np.clip(exposure, -3.0, 3.0))
        hi = float(np.clip(highlights, -100, 100)) / 100.0
        sh = float(np.clip(shadows, -100, 100)) / 100.0
        wh = float(np.clip(whites, -100, 100)) / 100.0
        bl = float(np.clip(blacks, -100, 100)) / 100.0
        do_tone = not (abs(ev) < 1e-4 and abs(hi) < 1e-3 and abs(sh) < 1e-3 and abs(wh) < 1e-3 and abs(bl) < 1e-3)
        per_luts = [(_pchip_lut(c)[1] if (c and _pchip_lut(c) is not None) else None)
                    for c in (curve_r, curve_g, curve_b)]
        m_pair = _pchip_lut(curve) if curve else None
        master_lut = m_pair[1] if m_pair is not None else None
        hsl_dict = hsl or {}
        has_hsl = any(abs(float((v or {}).get(k, 0))) > 1e-3
                      for v in hsl_dict.values() for k in ("h", "s", "l"))
        hsl_luts = _hsl_luts(hsl_dict, 1024) if has_hsl else None
        vib2 = float(np.clip(vibrance, -100, 100)) / 100.0 * 2.0
        filmic_lut = _build_filmic_lut(filmic) if filmic > 1e-3 else None
        need_pw = (do_tone or any(x is not None for x in per_luts) or master_lut is not None
                   or hsl_luts is not None or abs(vib2) >= 2e-3
                   or abs(float(saturation) - 1.0) >= 1e-3 or filmic_lut is not None)
        if need_pw:
            fast = decast_accel.finishing_pointwise(
                P,
                ev_gain=2.0 ** ev, hi_k=2.2 * hi, sh_k=2.2 * sh,
                w0=0.30 * wh, b0=0.30 * bl, do_tone=do_tone,
                curve_luts=per_luts, master_lut=master_lut,
                hsl_luts=hsl_luts, vib2=vib2,
                sat=float(saturation),
                filmic_lut=filmic_lut, filmic_desat=filmic * 0.45,
            )
            if fast is not None:
                P = fast
                owned = True
    else:
        def _pointwise(tile):
            t = tone_adjust(tile, exposure, highlights, shadows, whites, blacks)
            t = apply_curves(t, curve, curve_r, curve_g, curve_b)
            if mode != "bw":
                t = hsl_adjust(t, hsl, vibrance)
                t = saturation_adjust(t, saturation)
            if filmic > 1e-3:
                t = apply_filmic_rolloff(t, filmic)
            return np.clip(t, np.float32(0.0), np.float32(1.0))

        if P.size > 3_000_000:
            out = np.empty_like(P)
            for start in range(0, P.shape[0], 256):
                stop = min(start + 256, P.shape[0])
                out[start:stop] = _pointwise(P[start:stop])
            P = out
            owned = True
        else:
            P = _pointwise(P)
            owned = True

    luma_dn = float(getattr(args, "luma_denoise", 0.0) or 0.0)
    if luma_dn > 0 and decast_accel is not None and decast_accel.AVAILABLE:
        support = 2.0 * float(np.clip(getattr(args, "detail_scale", 1.0), 0.0, 1.0))
        if support > 0:
            r_ld = max(1, int(np.floor(support + 0.5)))
            s_ld = min(luma_dn, 100.0) / 100.0 * min(support, 1.0)
            fast = decast_accel.luma_denoise(P, r_ld, s_ld, inplace=owned)
            if fast is not None:
                P = fast; owned = True
    else:
        P = luminance_denoise(P, luma_dn, getattr(args, "detail_scale", 1.0))

    # 锐化：只锐化亮度，不碰色度
    sh_amt = float(getattr(args, "sharpen", 0.0) or 0.0)
    sh_rad = int(round(getattr(args, "sharpen_radius", 2.0)))
    if sh_amt > 1e-3 and sh_rad >= 1 and decast_accel is not None and decast_accel.AVAILABLE:
        fast = decast_accel.unsharp_luma(P, sh_rad, sh_amt, inplace=owned)
        if fast is not None:
            P = fast; owned = True
    else:
        P = unsharp_luma(P, sh_amt, getattr(args, "sharpen_radius", 2.0))

    # 色度降噪：去掉反转放大出来的彩色颗粒（黑白无色度，跳过）
    dn_rad = int(getattr(args, "denoise", 0) or 0)
    if mode != "bw" and dn_rad > 0:
        if decast_accel is not None and decast_accel.AVAILABLE:
            fast = decast_accel.chroma_denoise(P, dn_rad, inplace=owned)
            if fast is not None:
                P = fast; owned = True
        else:
            P = chroma_denoise(P, dn_rad)

    # 晕影（最后做）：预览时以裁切框为画面中心，与导出裁切后一致
    vig = float(getattr(args, "vignette", 0.0) or 0.0)
    if abs(vig) >= 0.1 and decast_accel is not None and decast_accel.AVAILABLE:
        h, w = P.shape[:2]
        if vin_rect:
            xa, ya, xb, yb = _rect_px(vin_rect, w, h)
            cx, cy = (xa + xb - 1) / 2.0, (ya + yb - 1) / 2.0
            rx, ry = max((xb - xa) / 2.0, 1.0), max((yb - ya) / 2.0, 1.0)
        else:
            cx, cy = (w - 1) / 2.0, (h - 1) / 2.0
            rx, ry = max(w / 2.0, 1.0), max(h / 2.0, 1.0)
        a = float(np.clip(vig, -100, 100)) / 100.0
        fast = decast_accel.vignette(P, cx, cy, 1.0 / rx, 1.0 / ry, a * 0.7, inplace=owned)
        if fast is not None:
            P = fast; owned = True
    else:
        P = apply_vignette(P, vig, vin_rect)

    return np.ascontiguousarray(P)


def convert_negative(lin, args):
    """完整转换管线 = convert_base（重活）+ apply_finishing（LR 精调）。
    顺序与行为与拆分前完全一致；新参数一律 getattr 读取，
    gui.py 传旧 Namespace 也能跑。
    """
    P, vin_rect = convert_base(lin, args)
    return apply_finishing(P, args, vin_rect)


def _compute_hdr_excess_mask(lin, args):
    """从原始线性负片密度中提取超过 SDR 白点以上的真实物理高光密度余量（Scene-Referred）。

    返回与最终裁切/旋转后图像同尺寸的 float32 高光密度余量（>= 0，单位为对数密度档位），
    仅对高密度真实高光（太阳、霓虹、云层、镜面反光）非零，中间调与暗部严格为 0。
    """
    eps = 1e-5
    mode = getattr(args, "mode", "color")
    view = orient_image(lin, getattr(args, "rotate", 0), getattr(args, "flip", "none"))
    lvl = float(getattr(args, "level_angle", 0.0) or 0.0)
    safe_rect = None
    if abs(lvl) >= 0.0001:
        view = _deskew_lin(view, lvl)
        if not getattr(args, "stats_rect", None):
            safe_rect = _safe_inset_rect(view.shape[:2], lvl)
    crop_rect = getattr(args, "crop_rect", None)
    if safe_rect is not None:
        crop_rect = _rect_intersect(crop_rect, safe_rect)
    h, w = view.shape[:2]
    if crop_rect:
        xa, ya, xb, yb = _rect_px(crop_rect, w, h)
        view = view[ya:yb, xa:xb]
    elif getattr(args, "crop", 0) and not getattr(args, "stats_rect", None):
        cy, cx = int(h * args.crop), int(w * args.crop)
        if h - 2 * cy > 4 and w - 2 * cx > 4:
            view = view[cy:h - cy, cx:w - cx]

    luma = np.clip(view @ LUMA_W.astype(view.dtype), eps, 1.0)
    if mode == "positive":
        lv = stats_view(luma)
        knee = float(np.percentile(lv, 92.0))
        hi = max(float(np.percentile(lv, 99.95)), knee + 1e-4)
        excess = np.clip((luma - knee) / max(hi - knee, 1e-4), 0.0, 2.0)
        return excess.astype(np.float32)

    # 负片（彩负 / 黑白）：场景越亮 → 负片透光率越低 → 密度 D = -log10(luma) 越高
    D = -np.log10(luma)
    Dv = -np.log10(np.clip(stats_view(luma), eps, 1.0))
    d_knee = float(np.percentile(Dv, 90.0))
    d_hi = max(float(np.percentile(Dv, 99.95)), d_knee + 0.05)
    # 超过 90% 密度阈值的真实高光余量，经平滑平方过渡避免中灰被误点亮
    t = np.clip((D - d_knee) / max(d_hi - d_knee, 0.05), 0.0, 1.5)
    return (t * t).astype(np.float32)


def convert_negative_hdr(lin, args, headroom_ev=2.0):
    """生成配对的 (sdr_rgb [0,1], hdr_linear_rgb [0, 2^headroom_ev]) 用于 Ultra HDR Gain Map 导出。

    - sdr_rgb 走完整标准负转正与精调管线，确保普通屏幕效果与预览完全一致；
    - hdr_linear_rgb 以 sdr_rgb 的线性光为基准，在真实高密度高光区按物理密度余量
      平滑扩展到最高 2^headroom_ev 倍（默认 +2.0 EV = 4.0 线性亮度），中灰/人像肤色
      保持 1.0 以下不发虚、不刺眼。
    """
    headroom = float(np.clip(headroom_ev, 0.5, 3.5))
    max_boost = np.float32(2.0 ** headroom)
    sdr = convert_negative(lin, args)
    excess = _compute_hdr_excess_mask(lin, args)
    if excess.shape[:2] != sdr.shape[:2]:
        excess = np.zeros(sdr.shape[:2], dtype=np.float32)

    # 将 SDR sRGB 还原到线性光 [0, 1]
    sdr_lin = srgb_to_linear(np.clip(sdr, np.float32(0.0), np.float32(1.0))).astype(np.float32)
    Y_sdr = sdr @ LUMA_W.astype(np.float32)
    # 只有画面中本身处于亮部（SDR Y > 0.55）且负片原始密度极高处才施加 HDR 增益
    gate = np.clip((Y_sdr - np.float32(0.55)) * np.float32(1.0 / 0.45), np.float32(0.0), np.float32(1.0))
    gate = gate * gate * (np.float32(3.0) - np.float32(2.0) * gate)
    # 平滑压缩到 [1.0, max_boost]，防止极端高光刺眼
    boost = np.float32(1.0) + (max_boost - np.float32(1.0)) * (np.float32(1.0) - np.exp(-excess * gate * np.float32(1.45)))
    hdr_lin = np.clip(sdr_lin * boost[..., None], np.float32(0.0), max_boost)
    return sdr, hdr_lin


def find_ultrahdr_app():
    import shutil
    for candidate in ("/opt/homebrew/bin/ultrahdr_app", "/usr/local/bin/ultrahdr_app", shutil.which("ultrahdr_app")):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def save_ultrahdr_jpeg(sdr, hdr_lin, path, quality=92, resize=0):
    """使用 libultrahdr (ultrahdr_app) 编码标准 ISO 21496-1 Ultra HDR Gain Map JPEG。"""
    import subprocess
    import tempfile
    exe = find_ultrahdr_app()
    if not exe:
        raise RuntimeError("未找到 ultrahdr_app。请通过 Homebrew 安装：brew install libultrahdr")
    sdr_c = np.clip(sdr, np.float32(0.0), np.float32(1.0))
    hdr_c = np.maximum(hdr_lin, np.float32(0.0))
    if resize and int(resize) > 0:
        sdr_c = _resize_long_edge(sdr_c, int(resize))
        # 对扩展浮点 HDR 图同样用 float32 LANCZOS 缩放到完全一致的分辨率
        h0, w0 = hdr_c.shape[:2]
        nh, nw = sdr_c.shape[:2]
        if (nh, nw) != (h0, w0):
            chans = [np.asarray(Image.fromarray(
                         np.ascontiguousarray(hdr_c[..., c], dtype=np.float32), mode="F")
                         .resize((nw, nh), Image.LANCZOS))
                     for c in range(3)]
            hdr_c = np.maximum(np.stack(chans, axis=-1), np.float32(0.0))

    h, w = sdr_c.shape[:2]
    # ultrahdr_app 要求宽高为偶数（4:2:0 兼容）
    if (h % 2) != 0 or (w % 2) != 0:
        nh, nw = h - (h % 2), w - (w % 2)
        sdr_c = sdr_c[:nh, :nw]
        hdr_c = hdr_c[:nh, :nw]
        h, w = nh, nw

    with tempfile.TemporaryDirectory(prefix="nm-uhdr-") as tmpdir:
        hdr_raw = os.path.join(tmpdir, "hdr_f16.raw")
        sdr_raw = os.path.join(tmpdir, "sdr_rgba8.raw")
        out_tmp = os.path.join(tmpdir, "out_uhdr.jpg")

        # 打包 RGBA float16（linear, bt709, full-range）
        hdr_rgba = np.ones((h, w, 4), dtype=np.float16)
        hdr_rgba[..., :3] = hdr_c.astype(np.float16)
        hdr_rgba.tofile(hdr_raw)

        # 打包 RGBA uint8（sRGB）
        if decast_accel is not None and decast_accel.AVAILABLE:
            sdr_rgba = decast_accel.pack_rgba8(sdr_c)
        else:
            sdr_rgba = np.full((h, w, 4), 255, dtype=np.uint8)
            sdr_rgba[..., :3] = (sdr_c * np.float32(255.0) + np.float32(0.5)).astype(np.uint8)
        sdr_rgba.tofile(sdr_raw)

        cmd = [
            exe, "-m", "0",
            "-p", hdr_raw, "-y", sdr_raw,
            "-w", str(w), "-h", str(h),
            "-a", "4", "-b", "3",
            "-C", "0", "-c", "0", "-t", "0", "-R", "1",
            "-s", "1", "-M", "1",
            "-q", str(int(np.clip(quality, 1, 100))),
            "-Q", "95", "-D", "1",
            "-z", out_tmp,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if proc.returncode != 0 or not os.path.isfile(out_tmp):
            raise RuntimeError(f"Ultra HDR 编码失败：{proc.stderr.strip() or proc.stdout.strip()}")
        os.replace(out_tmp, path)


# --------------------------------------------------------------------------- #
# 保存
# --------------------------------------------------------------------------- #
_ICC_CACHE = {"loaded": False, "bytes": None}


def _srgb_icc_bytes():
    """生成 sRGB ICC 配置文件字节串（缓存），失败返回 None。"""
    if not _ICC_CACHE["loaded"]:
        _ICC_CACHE["loaded"] = True
        try:
            from PIL import ImageCms
            _ICC_CACHE["bytes"] = ImageCms.ImageCmsProfile(
                ImageCms.createProfile("sRGB")).tobytes()
        except Exception:
            _ICC_CACHE["bytes"] = None
    return _ICC_CACHE["bytes"]


def _resize_long_edge(P, long_edge):
    """把 float [0,1] 图像的长边缩到 long_edge 像素（LANCZOS，量化前做保画质）。
    长边本来就不超过 long_edge 时原样返回，不放大。"""
    h, w = P.shape[:2]
    m = max(h, w)
    if long_edge <= 0 or m <= long_edge:
        return P
    s = long_edge / m
    nw = max(1, int(round(w * s)))
    nh = max(1, int(round(h * s)))
    chans = [np.asarray(Image.fromarray(
                 np.ascontiguousarray(P[..., c], dtype=np.float32), mode="F")
                 .resize((nw, nh), Image.LANCZOS))
             for c in range(3)]
    return np.clip(np.stack(chans, axis=-1), 0.0, 1.0)


def save_image(P, path, bits, quality=92, resize=0, icc=True):
    """保存图像。

    quality: jpg 压缩质量(1~100)，默认 92。
    resize:  >0 时把长边缩到该像素数（LANCZOS，不放大），默认 0 不缩放。
    icc:     尽量嵌入 sRGB ICC 配置（tif 用 extratags，jpg/png 用
             icc_profile），失败静默降级为不嵌。
    旧调用 save_image(P, path, bits) 行为不变。
    """
    Pc = np.clip(P, 0, 1)
    if resize and int(resize) > 0:
        Pc = _resize_long_edge(Pc, int(resize))
    ext = os.path.splitext(path)[1].lower()
    icc_bytes = _srgb_icc_bytes() if icc else None

    if bits == 16:
        out = (Pc * 65535.0 + 0.5).astype(np.uint16)
        # Pillow 的 RGB 模式只支持 8bit，16bit RGB 用 tifffile 写
        if ext in (".tif", ".tiff"):
            import tifffile
            if icc_bytes:
                try:
                    tifffile.imwrite(
                        path, out, photometric="rgb", compression="zlib",
                        extratags=[(34675, 7, len(icc_bytes), icc_bytes, True)])
                    return
                except Exception:
                    pass  # 嵌 ICC 失败就不嵌，继续正常写
            tifffile.imwrite(path, out, photometric="rgb", compression="zlib")
            return
        # 非 tif 想要 16bit 时退回 tif
        raise RuntimeError("16bit 仅支持 tif 输出；png/jpg 请用 --bits 8")

    out = (Pc * 255.0 + 0.5).astype(np.uint8)
    im = Image.fromarray(out, mode="RGB")
    kw = {}
    if ext in (".jpg", ".jpeg"):
        kw["quality"] = int(quality)
    if icc_bytes:
        kw["icc_profile"] = icc_bytes
    try:
        im.save(path, **kw)
    except Exception:
        # 带 ICC 保存失败时降级重存（去掉 icc_profile）
        kw.pop("icc_profile", None)
        im.save(path, **kw)


def copy_exif_best_effort(src_path, dst_path):
    """尽力而为地从源文件（RAW/图像）抄 EXIF 到导出的 jpg。

    只抄 拍摄时间(DateTimeOriginal/DateTimeDigitized/DateTime) 与
    机身(Make/Model)。ARW 是 TIFF 容器，piexif.load 通常可直接读。
    任何异常（没装 piexif、格式读不了等）都静默跳过，绝不影响主流程。
    """
    try:
        import piexif
        ed = piexif.load(src_path)
        new = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}, "thumbnail": None}
        for tag in (piexif.ImageIFD.Make, piexif.ImageIFD.Model,
                    piexif.ImageIFD.DateTime):
            if tag in ed.get("0th", {}):
                new["0th"][tag] = ed["0th"][tag]
        for tag in (piexif.ExifIFD.DateTimeOriginal,
                    piexif.ExifIFD.DateTimeDigitized):
            if tag in ed.get("Exif", {}):
                new["Exif"][tag] = ed["Exif"][tag]
        if new["0th"] or new["Exif"]:
            piexif.insert(piexif.dump(new), dst_path)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 文件搜集 / 主流程
# --------------------------------------------------------------------------- #
def gather_inputs(inp, recursive):
    if os.path.isfile(inp):
        return [inp]
    files = []
    exts = RAW_EXTS | IMG_EXTS
    if recursive:
        for root, _, names in os.walk(inp):
            for n in names:
                if os.path.splitext(n)[1].lower() in exts:
                    files.append(os.path.join(root, n))
    else:
        for n in sorted(os.listdir(inp)):
            p = os.path.join(inp, n)
            if os.path.isfile(p) and os.path.splitext(n)[1].lower() in exts:
                files.append(p)
    return sorted(files)


def out_path_for(src, out, batch, ext, suffix):
    base = os.path.splitext(os.path.basename(src))[0] + suffix + "." + ext
    if batch:
        os.makedirs(out, exist_ok=True)
        return os.path.join(out, base)
    if out:
        # 若 out 是已存在目录或以分隔符结尾，则当目录用
        if os.path.isdir(out) or out.endswith((os.sep, "/")):
            os.makedirs(out, exist_ok=True)
            return os.path.join(out, base)
        return out
    return os.path.join(os.path.dirname(src) or ".", base)


def parse_rect(s):
    parts = [int(v) for v in s.split(",")]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("--base-rect 需要 4 个整数：x,y,w,h")
    return parts


def parse_rect_f(s):
    parts = [float(v) for v in s.split(",")]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("--crop-rect 需要 4 个比例：x0,y0,x1,y1")
    return parts


def parse_point_f(s):
    parts = [float(v) for v in s.split(",")]
    if len(parts) != 2:
        raise argparse.ArgumentTypeError("--wb-point 需要 2 个比例：x,y（0~1）")
    return parts


def parse_curve(s):
    """曲线控制点："0,0;0.3,0.28;1,1" → [[x,y],...]"""
    try:
        pts = [[float(a) for a in seg.split(",")]
               for seg in s.split(";") if seg.strip()]
    except ValueError:
        raise argparse.ArgumentTypeError("曲线形如 0,0;0.3,0.28;1,1")
    for p in pts:
        if len(p) != 2:
            raise argparse.ArgumentTypeError("曲线每个控制点是 x,y（0~1）")
    if len(pts) < 2:
        raise argparse.ArgumentTypeError("曲线至少两个控制点")
    return pts


def parse_hsl(s):
    """HSL："orange:h=-10,s=15,l=5;blue:s=-20" → {色区:{h,s,l}}"""
    out = {}
    for seg in s.split(";"):
        seg = seg.strip()
        if not seg:
            continue
        band, _, kv = seg.partition(":")
        band = band.strip().lower()
        if band not in HSL_BANDS:
            raise argparse.ArgumentTypeError(
                "HSL 色区应为 " + "/".join(HSL_BANDS))
        d = {}
        for item in kv.split(","):
            item = item.strip()
            if not item:
                continue
            k, _, v = item.partition("=")
            k = k.strip().lower()
            if k not in ("h", "s", "l"):
                raise argparse.ArgumentTypeError("HSL 每项键只能是 h/s/l")
            try:
                d[k] = float(v)
            except ValueError:
                raise argparse.ArgumentTypeError(f"HSL 值不是数字：{item}")
        out[band] = d
    return out


def main():
    ap = argparse.ArgumentParser(
        description="胶片翻拍负片去色罩 + 反转为正片",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-i", "--input", required=True,
                    help="输入文件或文件夹")
    ap.add_argument("-o", "--output", default=None,
                    help="输出文件或文件夹（输入为文件夹时这里当输出文件夹）")
    ap.add_argument("--recursive", action="store_true",
                    help="递归处理子文件夹")
    ap.add_argument("--format", default="tif",
                    choices=["tif", "tiff", "png", "jpg", "jpeg"],
                    help="输出格式，默认 tif")
    ap.add_argument("--bits", type=int, default=16, choices=[8, 16],
                    help="输出位深，默认 16（jpg/png 会强制 8，16bit 仅 tif 支持）")
    ap.add_argument("--suffix", default="_pos",
                    help="输出文件名后缀，默认 _pos")

    ap.add_argument("--black-pct", type=float, default=0.5,
                    help="自动黑点百分位（去片基/色罩），默认 0.5")
    ap.add_argument("--white-pct", type=float, default=99.7,
                    help="自动白点百分位，默认 99.7")
    ap.add_argument("--base-rect", type=parse_rect, default=None,
                    help="片基取样矩形 x,y,w,h（精确去色罩）")
    ap.add_argument("--margin", type=float, default=0.0,
                    help="统计时忽略四周比例(0~0.4)，避开边框漏光，默认 0")
    ap.add_argument("--crop", type=float, default=0.0,
                    help="处理前按比例裁掉四周(0~0.45)，去掉片基/齿孔边框，默认 0")
    ap.add_argument("--crop-rect", type=parse_rect_f, default=None,
                    dest="crop_rect",
                    help="任意位置矩形裁切 x0,y0,x1,y1（0~1 比例，非居中）")

    ap.add_argument("--auto-crop", action="store_true", dest="auto_crop",
                    help="自动检测胶片画面区域并当作 --crop-rect 用"
                         "（已显式给 --crop-rect 时不生效）")
    ap.add_argument("--border-mode", default="auto", dest="border_mode",
                    choices=["auto", "dark_holder", "bright_base"],
                    help="自动裁剪的片边判断模式：auto=自动判断(默认)，"
                         "dark_holder=周围有黑边(片夹/齿孔)，bright_base=周围无黑边(纯亮片基)")
    ap.add_argument("--auto-level", action="store_true", dest="auto_level",
                    help="自动校平：检测画面倾斜角并旋正（和 --auto-crop 一起用最好）")
    ap.add_argument("--negadoctor", action="store_true", dest="negadoctor",
                    help="用 darktable negadoctor 负转正引擎（默认关；彩负模式生效，"
                         "自带相纸 gamma/高光柔化，跳过普通 gamma/对比度）")
    ap.add_argument("--nd-gamma", type=float, default=2.4, dest="nd_gamma",
                    help="negadoctor 相纸反差 gamma（1~8，越大越硬），默认 2.4")
    ap.add_argument("--nd-exposure", type=float, default=1.0, dest="nd_exposure",
                    help="negadoctor 亮度增益微调（自动曝光基础上乘，默认 1.0）")
    ap.add_argument("--nd-dmax", type=float, default=2.046, dest="nd_dmax",
                    help="negadoctor 片基最大密度 D_max（0.1~6），默认 2.046")
    ap.add_argument("--nd-offset", type=float, default=-0.05, dest="nd_offset",
                    help="negadoctor 扫描曝光偏移（-1~1），默认 -0.05")
    ap.add_argument("--nd-black", type=float, default=0.0755, dest="nd_black",
                    help="negadoctor 相纸黑（-0.5~0.5），默认 0.0755")
    ap.add_argument("--nd-softclip", type=float, default=0.75, dest="nd_softclip",
                    help="negadoctor 高光柔化（1e-4~1），默认 0.75")
    ap.add_argument("--level-angle", type=float, default=0.0, dest="level_angle",
                    help="手动旋转/拉直角度（度，正=逆时针）；会自动内缩去黑角")

    ap.add_argument("--wb", default="gray", choices=["gray", "smart", "none"],
                    help="反转后白平衡：gray=灰世界(默认)，smart=智能灰边+黑体约束，none=不做")
    ap.add_argument("--dye-unmix", type=float, default=0.0, dest="dye_unmix",
                    help="密度空间 CMY 染料串扰解耦强度 0~1（白光翻拍提升色彩分离度），默认 0")
    ap.add_argument("--auto-crossover", type=float, default=0.0, dest="auto_crossover",
                    help="暗部/高光分区域去交叉偏色强度 0~1，默认 0")
    ap.add_argument("--filmic-rolloff", type=float, default=0.0, dest="filmic_rolloff",
                    help="AgX 风格电影感高光滚降强度 0~1，默认 0")
    ap.add_argument("--wb-point", type=parse_point_f, default=None,
                    dest="wb_point",
                    help="白点取样白平衡 x,y（0~1 比例，基于方向调整后的整幅图，"
                         "与 --crop-rect 同一坐标系）；设了它就取代灰世界")
    ap.add_argument("--wb-rect", type=parse_rect_f, default=None,
                    dest="wb_rect",
                    help="框选范围白平衡 x0,y0,x1,y1（0~1 比例，取平均颜色，"
                         "优先于 --wb-point）")
    ap.add_argument("--temp", type=float, default=0.0,
                    help="色温 -100~100（>0 偏暖 R↑B↓），默认 0；"
                         "--match 模式下跳过")
    ap.add_argument("--tint", type=float, default=0.0,
                    help="色调 -100~100（>0 偏品红 G↓，<0 偏绿），默认 0；"
                         "--match 模式下跳过")
    ap.add_argument("--mode", default="color",
                    choices=["color", "bw", "positive"],
                    help="胶片类型：color=彩色负片(默认)，bw=黑白负片，"
                         "positive=正片(E-6/幻灯片，不反转)")
    ap.add_argument("--sharpen", type=float, default=0.0,
                    help="锐化量 0~3（只锐化亮度，USM），默认 0 不锐化")
    ap.add_argument("--sharpen-radius", type=float, default=2.0,
                    dest="sharpen_radius",
                    help="锐化半径(像素)，默认 2")
    ap.add_argument("--gamma", type=float, default=1.8,
                    help="输出 gamma（>1 提亮中间调），默认 1.8")
    ap.add_argument("--contrast", type=float, default=0.08,
                    help="对比度 S 曲线强度(-1~1)，默认 0.08")
    ap.add_argument("--saturation", type=float, default=1.0,
                    help="饱和度(<1 降，>1 增)，默认 1.0")

    # LR 风格精调（match 模式下也生效，叠加在匹配结果之上）
    ap.add_argument("--exposure", type=float, default=0.0,
                    help="曝光 EV（-3~3），默认 0")
    ap.add_argument("--highlights", type=float, default=0.0,
                    help="高光 -100~100（<0 压高光/找回细节），默认 0")
    ap.add_argument("--shadows", type=float, default=0.0,
                    help="阴影 -100~100（>0 提亮暗部），默认 0")
    ap.add_argument("--whites", type=float, default=0.0,
                    help="白色色阶 -100~100（移动白场端点），默认 0")
    ap.add_argument("--blacks", type=float, default=0.0,
                    help="黑色色阶 -100~100（>0 抬黑褪色，<0 压黑），默认 0")
    ap.add_argument("--curve", type=parse_curve, default=None,
                    help='RGB 主曲线控制点，如 "0,0;0.25,0.22;0.75,0.8;1,1"')
    ap.add_argument("--curve-r", type=parse_curve, default=None,
                    dest="curve_r", help="红通道曲线（写法同 --curve）")
    ap.add_argument("--curve-g", type=parse_curve, default=None,
                    dest="curve_g", help="绿通道曲线")
    ap.add_argument("--curve-b", type=parse_curve, default=None,
                    dest="curve_b", help="蓝通道曲线")
    ap.add_argument("--hsl", type=parse_hsl, default=None,
                    help='HSL 八色调整，如 "orange:h=-10,s=15,l=5;blue:s=-20"；'
                         "色区: " + "/".join(HSL_BANDS))
    ap.add_argument("--vibrance", type=float, default=0.0,
                    help="鲜艳度 -100~100（低饱和像素受力大，比饱和度温和），默认 0")
    ap.add_argument("--vignette", type=float, default=0.0,
                    help="晕影 -100~100（<0 四角压暗），默认 0")

    ap.add_argument("--match", default=None,
                    help="参照图路径：直方图匹配到该图的色调与色彩"
                         "（有实验室扫描件时最好用；会覆盖 gamma/对比度/白平衡）")
    ap.add_argument("--rotate", type=int, default=0, choices=[0, 90, 180, 270],
                    help="顺时针旋转角度，默认 0")
    ap.add_argument("--flip", default="none", choices=["none", "h", "v"],
                    help="水平/垂直翻转，默认 none")
    ap.add_argument("--denoise", type=float, default=0,
                    help="色度降噪半径(像素)，去彩色颗粒不掉锐度，建议 2~4，默认 0")
    ap.add_argument("--luma-denoise", type=float, default=0,
                    help="明度降噪强度 0~100，保留颜色差异，默认 0")
    ap.add_argument("--raw-denoise", action="store_true",
                    help="RAW 阶段再开 FBDD 降噪（更干净但稍慢）")

    ap.add_argument("--quality", type=int, default=92,
                    help="jpg 压缩质量 1~100，默认 92")
    ap.add_argument("--resize", type=int, default=0,
                    help="导出时长边缩到该像素数（LANCZOS，不放大），默认 0 不缩")

    ap.add_argument("--preset", default=None,
                    help="加载 presets/ 里的预设名（显式命令行参数仍可覆盖）")
    ap.add_argument("--save-preset", default=None, dest="save_preset",
                    help="把本次生效的色调参数存成预设（存到 presets/名.json）")

    ap.add_argument("--input-gamma", default="srgb",
                    help="普通图像输入的伽马：srgb(默认)/linear/数字")
    ap.add_argument("--no-camera-wb", action="store_true",
                    help="RAW 不使用相机白平衡作为起点")
    ap.add_argument("--no-autorotate", action="store_true",
                    help="RAW 不按 EXIF 自动旋转")

    # 预设：在正式 parse_args 前先偷看 --preset，把预设值设为默认值，
    # 这样命令行里显式给出的参数仍然可以覆盖预设
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--preset", default=None)
    pre_args, _ = pre.parse_known_args()
    if pre_args.preset:
        try:
            d = load_preset(pre_args.preset)
        except FileNotFoundError:
            print(f"找不到预设 {pre_args.preset}"
                  f"（可用：{', '.join(list_presets()) or '无'}）",
                  file=sys.stderr)
            sys.exit(1)
        ap.set_defaults(**d)
        print(f"已加载预设：{pre_args.preset}")

    args = ap.parse_args()

    # 保存预设：把本次生效的色调相关参数存盘
    if args.save_preset:
        p = save_preset(args.save_preset,
                        {k: getattr(args, k) for k in PRESET_KEYS})
        print(f"预设已保存：{p}")

    files = gather_inputs(args.input, args.recursive)
    if not files:
        print("没有找到可处理的文件。", file=sys.stderr)
        sys.exit(1)

    # 参照图：一次性载入并建 CDF
    args._ref_cdfs = None
    if args.match:
        ref_raw = np.asarray(Image.open(args.match).convert("RGB"))
        maxv = 65535.0 if ref_raw.dtype == np.uint16 else 255.0
        ref = ref_raw.astype(np.float32) / maxv
        step = max(1, int(np.ceil(max(ref.shape[:2]) / 1000)))
        args._ref_centers, args._ref_cdfs = build_ref_cdf(ref[::step, ::step])
        print(f"参照图：{os.path.basename(args.match)}（直方图匹配）")

    batch = os.path.isdir(args.input)
    ext = "jpg" if args.format in ("jpg", "jpeg") else \
          ("tif" if args.format in ("tif", "tiff") else args.format)
    # jpg/png 只能 8bit（16bit RGB 仅 tif 能写），强制降到 8 避免整批报错
    bits = 8 if ext in ("jpg", "png") else args.bits

    print(f"共 {len(files)} 个文件，输出 {ext}/{bits}bit"
          f"{'（rawpy 可用）' if HAVE_RAWPY else '（无 rawpy，RAW 将跳过）'}")
    ok = 0
    for idx, src in enumerate(files, 1):
        try:
            lin, _ = load_image(src, args)
            fargs = args
            do_level = getattr(args, "auto_level", False)
            do_crop = getattr(args, "auto_crop", False) and not args.crop_rect
            if do_level or do_crop:
                # Use one geometry solution for both leveling and cropping.
                fargs = argparse.Namespace(**vars(args))
                small = orient_image(stats_view(lin, max_side=1500), args.rotate, args.flip)
                alignment = detect_film_alignment(
                    small, args.level_angle, auto_level=do_level,
                    border_mode=getattr(args, "border_mode", "auto"))
                if do_level:
                    fargs.level_angle = alignment['angle']
                    print(f"[{idx}/{len(files)}] 自动校平：{fargs.level_angle:+.2f}°")
                if do_crop:
                    fargs.crop_rect = alignment['rect']
                    print(f"[{idx}/{len(files)}] 自动画面区域："
                          f"{','.join(f'{v:.3f}' for v in alignment['rect'])}")
            P = convert_negative(lin, fargs)
            dst = out_path_for(src, args.output, batch, ext, args.suffix)
            save_image(P, dst, bits, quality=args.quality, resize=args.resize)
            if ext == "jpg":
                copy_exif_best_effort(src, dst)  # 尽力抄 EXIF，失败静默
            print(f"[{idx}/{len(files)}] {os.path.basename(src)} -> {dst}")
            ok += 1
        except Exception as e:
            print(f"[{idx}/{len(files)}] 跳过 {os.path.basename(src)}：{e}",
                  file=sys.stderr)
    print(f"完成：{ok}/{len(files)} 成功。")


if __name__ == "__main__":
    main()
