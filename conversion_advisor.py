"""Conservative, explainable display-tone suggestions for negatives and rolls.

No camera/film response calibration is inferred from scene content. Suggestions
are optional creative starting points, never automatic per-frame corrections.
The caller owns decoding, persistence and deciding which frames belong to a roll.
"""

from collections.abc import Mapping
from types import SimpleNamespace

import numpy as np

import decast


METHOD = "robust-display-midtones-v1"
HEURISTIC_NOTE = "这是基于画面统计的影调建议，不是实测胶片 gamma；夜景、高调或低调作品请保留创作意图。"
# BT.709 coefficients describe the sRGB primaries. Here RGB is rendered display
# code, so this is explicitly a luma proxy, not scene-linear luminance in cd/m².
DISPLAY_LUMA = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)


def _config(params):
    return dict(params) if isinstance(params, Mapping) else vars(params).copy()


def _report(params, scope="frame"):
    mode = params.get("mode", "color")
    nd = mode == "color" and bool(params.get("negadoctor", False))
    return dict(scope=scope, parameter_key="nd_gamma" if nd else "gamma",
                recommendation=None, confidence="none", confidence_score=0.0,
                warnings=[HEURISTIC_NOTE], stats={}, mode=mode,
                engine="negadoctor" if nd else "positive" if mode == "positive" else "density",
                method=METHOD)


def _reject(report, message):
    report["warnings"].append(message)
    return report


def _region(lin, params):
    """Mirror conversion geometry for input-quality statistics only."""
    view = decast.orient_image(lin, params.get("rotate", 0), params.get("flip", "none"))
    angle = float(params.get("level_angle", 0) or 0)
    rect = params.get("crop_rect")
    if abs(angle) >= .1:
        view = decast._deskew_lin(view, angle)
        rect = decast._rect_intersect(rect, decast._safe_inset_rect(view.shape[:2], angle))
    if rect:
        h, w = view.shape[:2]
        x0, y0, x1, y1 = decast._rect_px(rect, w, h)
        return view[y0:y1, x0:x1]
    margin = float(params.get("crop", 0) or params.get("margin", 0) or 0)
    if margin > 0:
        h, w = view.shape[:2]
        dy, dx = int(h * margin), int(w * margin)
        if h - 2 * dy > 4 and w - 2 * dx > 4:
            return view[dy:h-dy, dx:w-dx]
    return view


def _midpoint(rgb):
    q = np.percentile(rgb @ DISPLAY_LUMA, [35, 50, 65])
    return float(q @ np.array([.25, .5, .25]))


def analyze_frame(lin, params, respect_finishing=False):
    """Return a JSON-safe suggestion without mutating the image or parameters.

    ``lin`` is decoded linear RGB transmittance, H×W×3. ``params`` is a mapping
    or argparse namespace accepted by decast.convert_base. Crop/sample geometry
    is honored. Finishing edits, current gamma and contrast do not influence the
    estimate by default; film-base, inversion and white-balance settings do.
    With respect_finishing=True, evaluate saved finishing edits as part of the
    candidate output, without changing them. This is the native per-frame mode.

    The result's ``parameter_key`` identifies gamma vs negadoctor paper gamma.
    A null ``recommendation`` means the evidence is insufficient; do not apply.
    """
    params = _config(params)
    report = _report(params)
    if respect_finishing:
        report["method"] = "per-frame-finished-midtones-v1"
        if params.get("mode") == "positive":
            return _reject(report, "已是正片，跳过负片 Gamma 分析。")
    if params.get("use_match") or params.get("_ref_cdfs") is not None:
        return _reject(report, "正在使用参照图匹配，gamma 不参与当前输出；请先关闭匹配再分析。")
    lin = np.asarray(lin)
    if lin.ndim != 3 or lin.shape[-1] != 3 or min(lin.shape[:2], default=0) < 8:
        return _reject(report, "画面太小或不是 RGB 图像，无法可靠分析。")
    if not np.isfinite(lin).all():
        return _reject(report, "输入包含非有限数值，请检查扫描文件或解码设置。")

    step = max(1, int(np.ceil(max(lin.shape[:2]) / 384)))
    sample = np.asarray(lin[::step, ::step], dtype=np.float32)
    opts = params.copy()
    opts.update(gamma=1.0, contrast=0.0, _ref_cdfs=None, _ref_centers=None)
    # A preview statistics rectangle becomes an actual analysis crop; frame
    # borders must not influence the rendered statistics used by the advisor.
    opts["crop_rect"] = params.get("crop_rect") or params.get("stats_rect")
    opts["stats_rect"] = None
    if opts.get("base_rect"):
        opts["base_rect"] = [max(1 if i > 1 else 0, int(round(v / step)))
                             for i, v in enumerate(opts["base_rect"])]
    region = _region(sample, opts)
    if region.size < 192:
        return _reject(report, "有效裁切区域太小，无法可靠分析。")
    flat = region.reshape(-1, 3)
    clipped_dark = float(np.mean(np.any(flat <= 1e-5, axis=1)))
    clipped_bright = float(np.mean(np.any(flat >= .99999, axis=1)))
    density = -np.log10(np.clip(flat, 1e-5, 1))
    density_span = float(np.median(np.percentile(density, 99, axis=0) -
                                   np.percentile(density, 1, axis=0)))
    report["stats"].update(sample_pixels=int(len(flat)), density_span=round(density_span, 4),
                           input_dark_clip_fraction=round(clipped_dark, 4),
                           input_bright_clip_fraction=round(clipped_bright, 4),
                           target_midpoint=.5)
    if density_span < .015:
        return _reject(report, "有效画面密度变化过小；可能是片基、空白帧或近乎均匀的画面，保留当前 gamma。")
    if max(clipped_dark, clipped_bright) > .5:
        return _reject(report, "超过一半像素存在输入通道截断，无法给出可靠 gamma；请先检查翻拍曝光和裁切。")

    namespace = SimpleNamespace(**opts)
    def midpoint(rgb):
        if respect_finishing:
            finish = SimpleNamespace(**dict(params, sharpen=0, denoise=0, luma_denoise=0))
            rgb = decast._tone_curve(rgb, 1, params.get('contrast', 0)) if not is_nd else rgb
            rgb = decast.apply_finishing(rgb, finish)
        return _midpoint(rgb)
    is_nd = report["engine"] == "negadoctor"
    if is_nd:
        namespace.nd_gamma = 1.0
    neutral, _ = decast.convert_base(sample, namespace)
    if not np.isfinite(neutral).all():
        return _reject(report, "反转结果包含无效数值，请检查片基、黑白点及引擎参数。")
    luma = neutral @ DISPLAY_LUMA
    q = np.percentile(luma, [5, 25, 50, 75, 95])
    report["stats"].update(neutral_luma_percentiles=[round(float(v), 4) for v in q],
                           output_dark_clip_fraction=round(float(np.mean(luma <= .001)), 4),
                           output_bright_clip_fraction=round(float(np.mean(luma >= .999)), 4))
    if q[4] - q[0] < .025 or q[2] <= .005 or q[2] >= .995:
        return _reject(report, "反转后有效中间调不足；请先检查片基、黑白点、裁切或曝光设置。")

    low, high = (1.0, 6.0) if is_nd else (.8, 2.8)
    if is_nd or respect_finishing:
        # Saved curves can be non-monotonic, so evaluate a bounded grid.
        # Paper gamma acts in the opposite direction from the density engine's
        # display gamma, and precedes highlight compression / white balance.
        # Evaluate the real pipeline; do not pretend a gamma power commutes with
        # those operations. A bounded grid tolerates small non-monotonic changes.
        candidates = np.geomspace(low, high, 21)
        errors = []
        for value in candidates:
            namespace.nd_gamma = float(value)
            if is_nd:
                rendered, _ = decast.convert_base(sample, namespace)
            else:
                rendered = np.power(neutral, 1 / float(value))
            errors.append(abs(midpoint(rendered) - .5))
        index = int(np.argmin(errors))
        candidate = float(candidates[index])
        residual = errors[index]
        refine = np.linspace(candidates[max(0, index-1)], candidates[min(20, index+1)], 9)
        for value in refine:
            namespace.nd_gamma = float(value)
            if is_nd:
                rendered, _ = decast.convert_base(sample, namespace)
            else:
                rendered = np.power(neutral, 1 / float(value))
            error = abs(midpoint(rendered) - .5)
            if error < residual:
                candidate, residual = float(value), error
    else:
        # Transform RGB first, then measure luma. pow(luma) would be inaccurate
        # for colorful scenes because the nonlinear transform does not commute.
        left, right = low, high
        for _ in range(16):
            mid = (left + right) / 2
            if midpoint(np.power(neutral, 1 / mid)) < .5:
                left = mid
            else:
                right = mid
        candidate = (left + right) / 2
        residual = abs(midpoint(np.power(neutral, 1 / candidate)) - .5)

    confidence = .7  # One frame cannot establish the intended scene brightness.
    if max(clipped_dark, clipped_bright) > .01:
        confidence -= .2
        report["warnings"].append("输入存在通道截断；gamma 无法恢复已丢失的细节。")
    if q[2] < .12 or q[2] > .85:
        confidence -= .15
        report["warnings"].append("画面中间调偏向一端，建议与同卷其他照片一起判断。")
    if candidate < low + .025 or candidate > high - .025 or residual > .05:
        confidence -= .25
        report["warnings"].append("建议触及保守范围或不能充分平衡中间调；请手动复核，不继续自动扩大 gamma。")
    report.update(recommendation=round(candidate, 3),
                  confidence="medium" if confidence >= .55 else "low",
                  confidence_score=round(max(confidence, .1), 3))
    report["stats"].update(midpoint_residual=round(residual, 4), gamma_bounds=[low, high])
    return report


def analyze_roll(reports):
    """Combine frame reports into one common gamma, with equal weight per frame.

    Use representative frames from a single film roll / scan setup. A robust
    median in log-gamma space ignores minority outliers. Different engines,
    modes or methods are deliberately not pooled. Caller applies the result to
    the roll; this module never changes per-frame exposure or any saved edits.
    """
    reports = list(reports)
    result = _report({}, "roll")
    result.update(sample_count=len(reports), accepted_count=0, rejected_count=len(reports), spread=None)
    valid = [r for r in reports if r.get("recommendation") is not None
             and np.isfinite(r["recommendation"]) and r["recommendation"] > 0
             and r.get("confidence") != "none"]
    if not valid:
        return _reject(result, "没有可用的画面建议，请选取同卷具有细节的代表照片。")
    signatures = {(r.get("engine"), r.get("mode"), r.get("parameter_key"), r.get("method")) for r in valid}
    if len(signatures) != 1:
        return _reject(result, "所选照片的反转引擎或胶片模式不一致，请按相同模式分组分析。")
    engine, mode, key, method = signatures.pop()
    result.update(engine=engine, mode=mode, parameter_key=key, method=method)
    values = np.log([r["recommendation"] for r in valid])
    center = float(np.median(values))
    mad = float(np.median(np.abs(values - center)))
    # A floor avoids excluding ordinary noise when several frames are identical.
    keep = np.abs(values - center) <= max(.12, 3 * 1.4826 * mad)
    retained = values[keep]
    count = int(keep.sum())
    score = float(np.median([r.get("confidence_score", .3) for r, k in zip(valid, keep) if k]))
    spread = float(np.expm1(np.percentile(retained, 75) - np.percentile(retained, 25)))
    if count < 3:
        score = min(score, .4)
        result["warnings"].append("可用样本不足 3 张，当前建议不能充分代表整卷。")
    elif count >= 5 and spread < .15 and score >= .55:
        score = min(.85, score + .12)
    if spread > .35:
        score = min(score, .4)
        result["warnings"].append("同卷建议差异较大；检查是否混入不同胶卷、翻拍设置或特殊明暗场景。")
    rejected = len(reports) - count
    if rejected:
        result["warnings"].append(f"已排除 {rejected} 张无效或离群样本。")
    result.update(recommendation=round(float(np.exp(np.median(retained))), 3),
                  confidence="high" if score >= .8 else "medium" if score >= .55 else "low",
                  confidence_score=round(score, 3), accepted_count=count,
                  rejected_count=rejected, spread=round(spread, 4))
    result["stats"] = {"gamma_min": round(float(np.exp(retained.min())), 3),
                       "gamma_max": round(float(np.exp(retained.max())), 3)}
    result["warnings"].append("整卷共用一个 gamma，保留各张曝光与精调；不同拍摄意图仍需单独判断。")
    return result


def sample_roll_frame(lin, params):
    """Extract compact per-frame transmittance & density stats for roll-level calibration."""
    params = _config(params)
    mode = params.get("mode", "color")
    if mode != "color":
        return dict(ok=False, mode=mode, reason="仅彩色负片需要整卷片基与色彩联合标定。")
    lin = np.asarray(lin)
    if lin.ndim != 3 or lin.shape[-1] != 3 or min(lin.shape[:2], default=0) < 8 or not np.isfinite(lin).all():
        return dict(ok=False, mode=mode, reason="画面无效，已跳过。")
    step = max(1, int(np.ceil(max(lin.shape[:2]) / 384)))
    sample = np.asarray(lin[::step, ::step], dtype=np.float32)
    # 1) 全图（含未裁掉的片边/高透区）用于估计片基透过率 Dmin
    oriented = decast.orient_image(sample, params.get("rotate", 0), params.get("flip", "none"))
    flat_all = np.clip(oriented.reshape(-1, 3), 1e-5, 1.0)
    dmin_est = np.percentile(flat_all, 99.5, axis=0)
    # 2) 有效画面区域用于检查画面是否有真实曝光内容（排除纯片基/黑片）
    opts = params.copy()
    opts["crop_rect"] = params.get("crop_rect") or params.get("stats_rect")
    opts["stats_rect"] = None
    region = _region(sample, opts)
    if region.size < 192:
        return dict(ok=False, mode=mode, reason="有效裁切区域太小。")
    flat = np.clip(region.reshape(-1, 3), 1e-5, 1.0)
    density = -np.log10(flat)
    span = float(np.median(np.percentile(density, 99, axis=0) - np.percentile(density, 1, axis=0)))
    if span < 0.02:
        return dict(ok=False, mode=mode, reason="画面密度变化过小（可能是空白帧）。")
    return dict(
        ok=True,
        mode=mode,
        dmin=[round(float(v), 5) for v in dmin_est],
        density_span=round(span, 4),
    )


def calibrate_roll_base(frame_samples):
    """Compute a robust roll-wide joint film base (Dmin) from per-frame samples.

    Rejects outlier frames via MAD in log-transmittance space so one blank or
    heavily overexposed frame cannot corrupt the roll's shared orange-mask anchor.
    """
    valid = [s for s in frame_samples if s and s.get("ok") and isinstance(s.get("dmin"), list) and len(s["dmin"]) == 3]
    if not valid:
        return dict(ok=False, roll_dmin=None, accepted_count=0, rejected_count=len(frame_samples),
                    warnings=["没有可用于整卷片基标定的彩色负片样本。"])
    arr = np.clip(np.asarray([s["dmin"] for s in valid], dtype=np.float64), 1e-5, 1.0)
    log_arr = np.log(arr)
    med = np.median(log_arr, axis=0)
    dist = np.linalg.norm(log_arr - med, axis=1)
    mad = float(np.median(dist))
    keep = dist <= max(0.18, 3.0 * 1.4826 * mad)
    if not keep.any():
        keep[:] = True
    retained = arr[keep]
    roll_dmin = np.median(retained, axis=0)
    accepted = int(keep.sum())
    rejected = len(frame_samples) - accepted
    warnings = []
    if accepted < 3:
        warnings.append("可用样本不足 3 张，片基估计稳定性有限。")
    if rejected > 0:
        warnings.append(f"已自动排除 {rejected} 张离群或非彩负样本。")
    return dict(
        ok=True,
        roll_dmin=[round(float(v), 5) for v in roll_dmin],
        accepted_count=accepted,
        rejected_count=rejected,
        warnings=warnings,
    )


def analyze_darkroom_tone(lin, params, neutral_bw_positive=True):
    """Adaptive darkroom auto-tone engine for B&W negatives, positive/reversal slides, and HDR frames.

    Measures the true linear transmittance dynamic range (EV span) and baseline positive
    luminance quantiles inside the cropped interior, then computes explainable darkroom
    adjustments (black/white points, gamma, contrast, filmic_rolloff, exposure, highlights,
    shadows, whites, blacks in NegativeMaster's native -100..+100 tone_adjust units).
    """
    import argparse
    p = dict(params or {})
    mode = str(p.get("mode", "color") or "color").lower()

    # Build a clean baseline namespace (reset finishing sliders so measurements reflect raw film density)
    base_p = dict(p)
    base_p.update(
        exposure=0.0, highlights=0.0, shadows=0.0, whites=0.0, blacks=0.0,
        filmic_rolloff=0.0, contrast=0.08, black_pct=0.5, white_pct=99.7,
        gamma=(2.15 if mode == "positive" else 1.52 if mode == "bw" else float(p.get("gamma", 1.8) or 1.8)),
    )
    if mode == "positive":
        base_p["wb"] = "none"

    ns = argparse.Namespace(**base_p)
    # Measure linear dynamic range inside the oriented & cropped interior
    lin_o = decast.orient_image(lin, int(p.get("rotate", 0) or 0), str(p.get("flip", "none") or "none"))
    cr = p.get("crop_rect")
    if cr and isinstance(cr, (list, tuple)) and len(cr) == 4:
        h, w = lin_o.shape[:2]
        xa = max(0, min(w - 1, int(round(min(cr[0], cr[2]) * w))))
        xb = max(xa + 1, min(w, int(round(max(cr[0], cr[2]) * w))))
        ya = max(0, min(h - 1, int(round(min(cr[1], cr[3]) * h))))
        yb = max(ya + 1, min(h, int(round(max(cr[1], cr[3]) * h))))
        interior_lin = lin_o[ya:yb, xa:xb]
    else:
        interior_lin = lin_o

    sv_lin = decast.stats_view(np.clip(interior_lin, 1e-6, 1.0), 512) @ decast.LUMA_W
    l01, l99 = [float(v) for v in np.percentile(sv_lin, [1.0, 99.0])]
    ev_span = float(np.log2(max(l99, 1e-5) / max(l01, 1e-5)))

    pos0 = decast.convert_negative(lin, ns)
    lum0 = decast.stats_view(pos0, 512) @ decast.LUMA_W
    p2, p10, p50, p90, p98 = [float(v) for v in np.percentile(lum0, [2, 10, 50, 90, 98])]

    notes = []
    patch = {}

    if mode == "positive":
        gamma = 2.15
        contrast = 0.14
        black_pct = 0.08
        white_pct = 99.85
        exposure = 0.0
        highlights = -24.0
        shadows = 26.0
        whites = 6.0
        blacks = -10.0
        filmic = 0.26

        # Wide HDR slide (sunburst, backlit corridor, night lamp) -> stronger highlight protection + shadow lift
        if ev_span >= 4.2 or (p90 > 0.85 and p50 < 0.30):
            gamma = 2.22
            highlights = -34.0
            shadows = 42.0
            exposure = 0.12 if p50 < 0.25 else 0.04
            filmic = 0.32
            notes.append("大光比正片高光回收+暗部提亮")
        # Hazy / lifted shadows daylight slide (p2 > 0.10)
        if p2 > 0.10:
            black_pct = min(0.25, round(0.08 + (p2 - 0.08) * 1.2, 2))
            blacks = round(max(-36.0, -10.0 - (p2 - 0.08) * 160.0), 1)
            contrast = min(0.20, round(contrast + 0.04, 2))
            exposure = round(exposure - min(0.18, (p2 - 0.08) * 1.2), 2)
            gamma = min(gamma, 2.08)
            notes.append("压实黑场去灰雾")
        # Low-key night slide where speculars stay muted
        if p50 < 0.16 and p98 < 0.88:
            exposure = round(min(0.30, exposure + 0.18), 2)
            whites = 14.0
            shadows = max(shadows, 40.0)
            notes.append("低调夜景提亮中间调与高光")

        patch = dict(
            mode="positive",
            wb="none",
            gamma=round(gamma, 2),
            contrast=round(contrast, 2),
            black_pct=round(black_pct, 2),
            white_pct=round(white_pct, 2),
            exposure=round(exposure, 2),
            highlights=round(highlights, 1),
            shadows=round(shadows, 1),
            whites=round(whites, 1),
            blacks=round(blacks, 1),
            filmic_rolloff=round(filmic, 2),
        )
        if neutral_bw_positive:
            patch["saturation"] = 0.0
            notes.append("中性纯黑白")
    else:
        # B&W Negative (or color negative tone refinement)
        gamma = 1.50 if mode == "bw" else float(p.get("gamma", 1.75) or 1.75)
        contrast = 0.15 if mode == "bw" else 0.10
        black_pct = 0.08
        white_pct = 99.85
        exposure = 0.0
        highlights = -22.0
        shadows = 20.0
        whites = 6.0
        blacks = -10.0
        filmic = 0.28

        # 1) Hazy / veiled frame with lifted blacks (p2 > 0.09)
        if p2 > 0.09:
            black_pct = min(0.25, round(0.08 + (p2 - 0.08) * 1.2, 2))
            blacks = round(max(-40.0, -10.0 - (p2 - 0.08) * 160.0), 1)
            contrast = min(0.22, round(contrast + min(0.07, (p2 - 0.08) * 0.45), 2))
            exposure = round(exposure - min(0.22, (p2 - 0.08) * 1.1), 2)
            gamma = round(max(1.40, gamma - 0.06), 2)
            notes.append("沉黑场去灰雾")

        # 2) Overexposed / flash / light-leak highlight protection (p90 > 0.90 or p50 > 0.66)
        if p90 > 0.90 or p50 > 0.66:
            highlights = round(max(-45.0, highlights - 16.0), 1)
            filmic = min(0.42, round(filmic + 0.08, 2))
            exposure = round(exposure - min(0.24, max(0.0, (p50 - 0.58) * 0.9)), 2)
            white_pct = 99.85
            notes.append("高光柔化保护")

        # 3) Dark indoor / backlit silhouette (p50 < 0.30)
        if p50 < 0.30 and p2 < 0.12:
            shadows = round(min(45.0, shadows + (0.30 - p50) * 120.0), 1)
            exposure = round(exposure + min(0.32, (0.30 - p50) * 1.1), 2)
            gamma = round(min(1.64, gamma + 0.08), 2)
            notes.append("暗部细节提亮")

        # 4) Small bright specular lamp squashing overall whites (p98 < 0.80 while p50 < 0.35)
        if p98 < 0.80 and p50 < 0.35:
            white_pct = 99.1
            whites = 16.0
            exposure = round(min(0.36, exposure + 0.14), 2)
            notes.append("释放纸白防小光源压暗")
        elif p98 < 0.90 and p90 < 0.86:
            whites = round(min(16.0, whites + (0.92 - p98) * 90.0), 1)

        if ev_span >= 4.0:
            filmic = max(filmic, 0.30)
            highlights = min(highlights, -28.0)

        patch = dict(
            gamma=round(gamma, 2),
            contrast=round(contrast, 2),
            black_pct=round(black_pct, 2),
            white_pct=round(white_pct, 2),
            exposure=round(exposure, 2),
            highlights=round(highlights, 1),
            shadows=round(shadows, 1),
            whites=round(whites, 1),
            blacks=round(blacks, 1),
            filmic_rolloff=round(filmic, 2),
        )

    # Closed-loop check on the resulting preview luminance
    trial_p = dict(p, **patch)
    pos1 = decast.convert_negative(lin, argparse.Namespace(**trial_p))
    lum1 = decast.stats_view(pos1, 512) @ decast.LUMA_W
    q1 = [round(float(v), 3) for v in np.percentile(lum1, [2, 50, 98])]

    return dict(
        ok=True,
        mode=mode,
        patch=patch,
        summary=" · ".join(notes) if notes else "均衡银盐暗房影调",
        metrics=dict(
            ev_span=round(ev_span, 2),
            before_q=[round(p2, 3), round(p50, 3), round(p98, 3)],
            after_q=q1,
        ),
    )
