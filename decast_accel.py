"""Optional multi-core C acceleration (libdecast_fast.dylib) via ctypes.

Uses macOS built-in Grand Central Dispatch (dispatch_apply) with zero external
dependencies. Automatically falls back to pure NumPy if unavailable.
"""

import ctypes
import os
import numpy as np

_LIB = None
_F32P = ctypes.POINTER(ctypes.c_float)
_U8P = ctypes.POINTER(ctypes.c_uint8)


def _load():
    if os.environ.get("NM_DISABLE_ACCEL") == "1":
        return None
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(here, "libdecast_fast.dylib"),
        os.path.join(here, "libdecast_fast.so"),
    ]
    for path in candidates:
        if not os.path.isfile(path):
            continue
        try:
            lib = ctypes.CDLL(path)
            lib.decast_density_invert.argtypes = [
                _F32P, _F32P, ctypes.c_int, ctypes.c_int,
                _F32P, _F32P,
                ctypes.c_int, _F32P, _F32P,
                ctypes.c_float,
            ]
            lib.decast_density_invert.restype = None

            lib.decast_negadoctor_lut.argtypes = [
                _F32P, _F32P, ctypes.c_int, ctypes.c_int,
                _F32P, _F32P, _F32P, ctypes.c_int,
            ]
            lib.decast_negadoctor_lut.restype = None

            lib.decast_scale_lut1d.argtypes = [
                _F32P, _F32P, ctypes.c_int, ctypes.c_int,
                ctypes.c_float, ctypes.c_float, ctypes.c_float,
                _F32P, ctypes.c_int,
            ]
            lib.decast_scale_lut1d.restype = None

            lib.decast_apply_lut1d.argtypes = [
                _F32P, _F32P, ctypes.c_int, ctypes.c_int,
                _F32P, ctypes.c_int,
            ]
            lib.decast_apply_lut1d.restype = None

            lib.decast_finishing_pointwise.argtypes = [
                _F32P, _F32P, ctypes.c_int, ctypes.c_int,
                ctypes.c_float, ctypes.c_float, ctypes.c_float,
                ctypes.c_float, ctypes.c_float, ctypes.c_int,
                _F32P, _F32P, _F32P, _F32P, ctypes.c_int,
                _F32P, _F32P, _F32P, ctypes.c_int,
                ctypes.c_float, ctypes.c_int,
                ctypes.c_float,
                _F32P, ctypes.c_int, ctypes.c_float,
            ]
            lib.decast_finishing_pointwise.restype = None

            lib.decast_luma_denoise.argtypes = [
                _F32P, _F32P, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, ctypes.c_float,
            ]
            lib.decast_luma_denoise.restype = ctypes.c_int

            lib.decast_unsharp_luma.argtypes = [
                _F32P, _F32P, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, ctypes.c_float,
            ]
            lib.decast_unsharp_luma.restype = ctypes.c_int

            lib.decast_chroma_denoise.argtypes = [
                _F32P, _F32P, ctypes.c_int, ctypes.c_int,
                ctypes.c_int,
            ]
            lib.decast_chroma_denoise.restype = ctypes.c_int

            lib.decast_vignette.argtypes = [
                _F32P, _F32P, ctypes.c_int, ctypes.c_int,
                ctypes.c_float, ctypes.c_float, ctypes.c_float,
                ctypes.c_float, ctypes.c_float,
            ]
            lib.decast_vignette.restype = None

            lib.decast_vote_edges.argtypes = [
                _F32P, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                _F32P, _F32P,
                _F32P, ctypes.c_int,
                _F32P, _F32P, _F32P,
            ]
            lib.decast_vote_edges.restype = ctypes.c_int

            lib.decast_pack_rgba8.argtypes = [
                _F32P, _U8P, ctypes.c_int, ctypes.c_int,
            ]
            lib.decast_pack_rgba8.restype = None
            return lib
        except OSError:
            continue
    return None


_LIB = _load()
AVAILABLE = _LIB is not None


def _ptr(arr):
    if arr is None:
        return ctypes.cast(0, _F32P)
    return arr.ctypes.data_as(_F32P)


def _c32(arr):
    return np.ascontiguousarray(arr, dtype=np.float32)


def density_invert(lin, bps, inv_span, unmix_mat=None, u_bp=None, eps=1e-5):
    if _LIB is None:
        return None
    src = _c32(lin)
    h, w = src.shape[:2]
    dst = np.empty_like(src)
    bps_c = _c32(bps)
    inv_c = _c32(inv_span)
    use_u = 1 if (unmix_mat is not None and u_bp is not None) else 0
    mat_c = _c32(unmix_mat) if use_u else None
    ubp_c = _c32(u_bp) if use_u else None
    _LIB.decast_density_invert(
        _ptr(src), _ptr(dst), h, w,
        _ptr(bps_c), _ptr(inv_c),
        use_u, _ptr(mat_c), _ptr(ubp_c),
        float(eps),
    )
    return dst


def negadoctor_lut(lin, luts):
    if _LIB is None:
        return None
    src = _c32(lin)
    h, w = src.shape[:2]
    dst = np.empty_like(src)
    lr, lg, lb = (_c32(l) for l in luts)
    _LIB.decast_negadoctor_lut(
        _ptr(src), _ptr(dst), h, w,
        _ptr(lr), _ptr(lg), _ptr(lb), int(lr.shape[0]),
    )
    return dst


def scale_lut1d(P, gains=(1.0, 1.0, 1.0), lut=None, inplace=False):
    if _LIB is None:
        return None
    src = _c32(P)
    h, w = src.shape[:2]
    dst = src if (inplace and src is P) else np.empty_like(src)
    lc = _c32(lut) if lut is not None else None
    n_lut = int(lc.shape[0]) if lc is not None else 0
    _LIB.decast_scale_lut1d(
        _ptr(src), _ptr(dst), h, w,
        float(gains[0]), float(gains[1]), float(gains[2]),
        _ptr(lc), n_lut,
    )
    return dst


def apply_lut1d(P, lut, inplace=False):
    return scale_lut1d(P, (1.0, 1.0, 1.0), lut, inplace=inplace)


def finishing_pointwise(
    P, *, ev_gain, hi_k, sh_k, w0, b0, do_tone,
    curve_luts, master_lut,
    hsl_luts, vib2,
    sat,
    filmic_lut=None, filmic_desat=0.0,
):
    if _LIB is None:
        return None
    src = _c32(P)
    h, w = src.shape[:2]
    dst = np.empty_like(src)
    cr = _c32(curve_luts[0]) if curve_luts[0] is not None else None
    cg = _c32(curve_luts[1]) if curve_luts[1] is not None else None
    cb = _c32(curve_luts[2]) if curve_luts[2] is not None else None
    cm = _c32(master_lut) if master_lut is not None else None
    curve_n = int((cm if cm is not None else cr if cr is not None else cg if cg is not None else cb).shape[0]) if any(x is not None for x in (cr, cg, cb, cm)) else 0
    if hsl_luts is not None:
        hl, sl, ll = (_c32(x) for x in hsl_luts)
        hsl_n = int(hl.shape[0])
        do_hsl = 1
    else:
        hl = sl = ll = None
        hsl_n = 0
        do_hsl = 0
    fl = _c32(filmic_lut) if filmic_lut is not None else None
    fl_n = int(fl.shape[0]) if fl is not None else 0
    _LIB.decast_finishing_pointwise(
        _ptr(src), _ptr(dst), h, w,
        float(ev_gain), float(hi_k), float(sh_k),
        float(w0), float(b0), 1 if do_tone else 0,
        _ptr(cr), _ptr(cg), _ptr(cb), _ptr(cm), curve_n,
        _ptr(hl), _ptr(sl), _ptr(ll), hsl_n,
        float(vib2), do_hsl,
        float(sat),
        _ptr(fl), fl_n, float(filmic_desat),
    )
    return dst


def luma_denoise(P, radius, strength, inplace=False):
    if _LIB is None:
        return None
    src = _c32(P)
    h, w = src.shape[:2]
    dst = src if (inplace and src is P) else np.empty_like(src)
    rc = _LIB.decast_luma_denoise(_ptr(src), _ptr(dst), h, w, int(radius), float(strength))
    return dst if rc == 0 else None


def unsharp_luma(P, radius, amount, inplace=False):
    if _LIB is None:
        return None
    src = _c32(P)
    h, w = src.shape[:2]
    dst = src if (inplace and src is P) else np.empty_like(src)
    rc = _LIB.decast_unsharp_luma(_ptr(src), _ptr(dst), h, w, int(radius), float(amount))
    return dst if rc == 0 else None


def chroma_denoise(P, radius, inplace=False):
    if _LIB is None:
        return None
    src = _c32(P)
    h, w = src.shape[:2]
    dst = src if (inplace and src is P) else np.empty_like(src)
    rc = _LIB.decast_chroma_denoise(_ptr(src), _ptr(dst), h, w, int(radius))
    return dst if rc == 0 else None


def vignette(P, cx, cy, inv_rx, inv_ry, a07, inplace=False):
    if _LIB is None:
        return None
    src = _c32(P)
    h, w = src.shape[:2]
    dst = src if (inplace and src is P) else np.empty_like(src)
    _LIB.decast_vignette(_ptr(src), _ptr(dst), h, w, float(cx), float(cy), float(inv_rx), float(inv_ry), float(a07))
    return dst


def vote_edges(grad, limit, tx, threshold, slopes):
    if _LIB is None:
        return None
    g_c = _c32(grad)
    h, n_ts = g_c.shape
    tx_c = _c32(tx)
    th_c = _c32(threshold)
    sl_c = _c32(slopes)
    n_slopes = int(sl_c.shape[0])
    cap = n_slopes * 8
    out_s = np.empty(cap, dtype=np.float32)
    out_d = np.empty(cap, dtype=np.float32)
    out_m = np.empty(cap, dtype=np.float32)
    cnt = _LIB.decast_vote_edges(
        _ptr(g_c), h, n_ts, int(limit),
        _ptr(tx_c), _ptr(th_c),
        _ptr(sl_c), n_slopes,
        _ptr(out_s), _ptr(out_d), _ptr(out_m),
    )
    return list(zip(out_s[:cnt].tolist(), out_d[:cnt].tolist(), out_m[:cnt].tolist()))


def pack_rgba8(P):
    src = _c32(P)
    h, w = src.shape[:2]
    if _LIB is not None:
        dst = np.empty((h, w, 4), dtype=np.uint8)
        _LIB.decast_pack_rgba8(_ptr(src), dst.ctypes.data_as(_U8P), h, w)
        return dst
    rgb = (np.clip(src, np.float32(0.0), np.float32(1.0)) * np.float32(255.0) + np.float32(0.5)).astype(np.uint8)
    alpha = np.full((h, w, 1), 255, dtype=np.uint8)
    return np.concatenate([rgb, alpha], axis=-1)
