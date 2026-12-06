/*
 * decast_fast.c - Multi-core native pixel kernels for NegativeMaster (macOS GCD).
 *
 * Zero external dependencies: uses standard C11 math + macOS libSystem GCD
 * (dispatch_apply) to fuse multi-pass NumPy pixel loops into cache-resident,
 * 8-core parallel passes. Every kernel matches decast.py's exact math.
 */

#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#ifdef __APPLE__
#include <dispatch/dispatch.h>
#define PARALLEL_FOR(count, ...) \
    dispatch_apply((size_t)(count), dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^(size_t _idx) { \
        int idx = (int)_idx; \
        __VA_ARGS__ \
    })
#else
#define PARALLEL_FOR(count, ...) \
    for (int idx = 0; idx < (int)(count); ++idx) { __VA_ARGS__ }
#endif

static inline float clampf(float v, float lo, float hi) {
    return v < lo ? lo : (v > hi ? hi : v);
}

static inline float lut_linear(const float *lut, int n, float x) {
    float xc = clampf(x, 0.0f, 1.0f);
    float pos = xc * (float)(n - 1);
    int i = (int)pos;
    if (i >= n - 1) return lut[n - 1];
    float f = pos - (float)i;
    return lut[i] + (lut[i + 1] - lut[i]) * f;
}

static inline float lut_nearest(const float *lut, int n, float x) {
    float xc = clampf(x, 0.0f, 1.0f);
    int i = (int)(xc * (float)(n - 1) + 0.5f);
    if (i < 0) i = 0;
    if (i >= n) i = n - 1;
    return lut[i];
}

/* --------------------------------------------------------------------------
 * 1. Fused Density Inversion + Optional 3x3 Dye Crosstalk Unmixing
 * -------------------------------------------------------------------------- */
void decast_density_invert(
    const float *src, float *dst, int h, int w,
    const float *bps, const float *inv_span,
    int use_unmix, const float *unmix_mat, const float *u_bp,
    float eps
) {
    const float neg_log10_2 = -0.3010299956639812f;
    const float bp0 = bps[0], bp1 = bps[1], bp2 = bps[2];
    const float is0 = inv_span[0], is1 = inv_span[1], is2 = inv_span[2];
    float m00 = 1, m01 = 0, m02 = 0, m10 = 0, m11 = 1, m12 = 0, m20 = 0, m21 = 0, m22 = 1;
    float ub0 = 0, ub1 = 0, ub2 = 0;
    if (use_unmix && unmix_mat && u_bp) {
        m00 = unmix_mat[0]; m01 = unmix_mat[1]; m02 = unmix_mat[2];
        m10 = unmix_mat[3]; m11 = unmix_mat[4]; m12 = unmix_mat[5];
        m20 = unmix_mat[6]; m21 = unmix_mat[7]; m22 = unmix_mat[8];
        ub0 = u_bp[0]; ub1 = u_bp[1]; ub2 = u_bp[2];
    }

    const int chunk = 64;
    const int nchunks = (h + chunk - 1) / chunk;
    PARALLEL_FOR(nchunks, {
        int y0 = idx * chunk;
        int y1 = y0 + chunk;
        if (y1 > h) y1 = h;
        size_t n = (size_t)(y1 - y0) * (size_t)w;
        const float *s = src + (size_t)y0 * (size_t)w * 3;
        float *d = dst + (size_t)y0 * (size_t)w * 3;
        for (size_t i = 0; i < n; ++i) {
            float r = clampf(s[0], eps, 1.0f);
            float g = clampf(s[1], eps, 1.0f);
            float b = clampf(s[2], eps, 1.0f);
            float d0 = log2f(r) * neg_log10_2 - bp0;
            float d1 = log2f(g) * neg_log10_2 - bp1;
            float d2 = log2f(b) * neg_log10_2 - bp2;
            if (use_unmix) {
                float u0 = m00 * d0 + m01 * d1 + m02 * d2 - ub0;
                float u1 = m10 * d0 + m11 * d1 + m12 * d2 - ub1;
                float u2 = m20 * d0 + m21 * d1 + m22 * d2 - ub2;
                d0 = u0; d1 = u1; d2 = u2;
            }
            d[0] = clampf(d0 * is0, 0.0f, 1.0f);
            d[1] = clampf(d1 * is1, 0.0f, 1.0f);
            d[2] = clampf(d2 * is2, 0.0f, 1.0f);
            s += 3;
            d += 3;
        }
    });
}

/* --------------------------------------------------------------------------
 * 2. Negadoctor 3-Channel Non-Uniform sqrt(x) LUT (16384 entries per channel)
 * -------------------------------------------------------------------------- */
void decast_negadoctor_lut(
    const float *src, float *dst, int h, int w,
    const float *lut_r, const float *lut_g, const float *lut_b, int n_lut
) {
    const float n_m1 = (float)(n_lut - 1);
    const int max_i = n_lut - 2;
    const int chunk = 64;
    const int nchunks = (h + chunk - 1) / chunk;
    PARALLEL_FOR(nchunks, {
        int y0 = idx * chunk;
        int y1 = y0 + chunk;
        if (y1 > h) y1 = h;
        size_t n = (size_t)(y1 - y0) * (size_t)w;
        const float *s = src + (size_t)y0 * (size_t)w * 3;
        float *d = dst + (size_t)y0 * (size_t)w * 3;
        for (size_t i = 0; i < n; ++i) {
            float pr = sqrtf(clampf(s[0], 0.0f, 1.0f)) * n_m1;
            int ir = (int)pr; if (ir > max_i) ir = max_i;
            float fr = pr - (float)ir;
            d[0] = lut_r[ir] + (lut_r[ir + 1] - lut_r[ir]) * fr;

            float pg = sqrtf(clampf(s[1], 0.0f, 1.0f)) * n_m1;
            int ig = (int)pg; if (ig > max_i) ig = max_i;
            float fg = pg - (float)ig;
            d[1] = lut_g[ig] + (lut_g[ig + 1] - lut_g[ig]) * fg;

            float pb = sqrtf(clampf(s[2], 0.0f, 1.0f)) * n_m1;
            int ib = (int)pb; if (ib > max_i) ib = max_i;
            float fb = pb - (float)ib;
            d[2] = lut_b[ib] + (lut_b[ib + 1] - lut_b[ib]) * fb;

            s += 3;
            d += 3;
        }
    });
}

/* --------------------------------------------------------------------------
 * 3. Fused Channel Scale (WB + Temp/Tint) + Optional 1D Tone LUT (in-place safe)
 * -------------------------------------------------------------------------- */
void decast_scale_lut1d(
    const float *src, float *dst, int h, int w,
    float g0, float g1, float g2,
    const float *lut, int n_lut
) {
    const int has_scale = (fabsf(g0 - 1.0f) >= 1e-6f || fabsf(g1 - 1.0f) >= 1e-6f || fabsf(g2 - 1.0f) >= 1e-6f);
    const int has_lut = (lut != NULL && n_lut > 1);
    const int chunk = 64;
    const int nchunks = (h + chunk - 1) / chunk;
    PARALLEL_FOR(nchunks, {
        int y0 = idx * chunk;
        int y1 = y0 + chunk;
        if (y1 > h) y1 = h;
        size_t n = (size_t)(y1 - y0) * (size_t)w;
        const float *s = src + (size_t)y0 * (size_t)w * 3;
        float *d = dst + (size_t)y0 * (size_t)w * 3;
        for (size_t i = 0; i < n; ++i) {
            float r = s[0], g = s[1], b = s[2];
            if (has_scale) {
                r = clampf(r * g0, 0.0f, 1.0f);
                g = clampf(g * g1, 0.0f, 1.0f);
                b = clampf(b * g2, 0.0f, 1.0f);
            }
            if (has_lut) {
                r = lut_linear(lut, n_lut, r);
                g = lut_linear(lut, n_lut, g);
                b = lut_linear(lut, n_lut, b);
            }
            d[0] = r; d[1] = g; d[2] = b;
            s += 3; d += 3;
        }
    });
}

void decast_apply_lut1d(const float *src, float *dst, int h, int w, const float *lut, int n_lut) {
    decast_scale_lut1d(src, dst, h, w, 1.0f, 1.0f, 1.0f, lut, n_lut);
}

/* --------------------------------------------------------------------------
 * 4. Fused Point-Wise Finishing Pipeline:
 *    tone_adjust -> curves -> HSL/vibrance -> saturation -> filmic rolloff
 * -------------------------------------------------------------------------- */
void decast_finishing_pointwise(
    const float *src, float *dst, int h, int w,
    float ev_gain, float hi_k, float sh_k, float w0, float b0, int do_tone,
    const float *cr, const float *cg, const float *cb, const float *cm, int curve_n,
    const float *h_lut, const float *s_lut, const float *l_lut, int hsl_n,
    float vib2, int do_hsl,
    float sat,
    const float *filmic_lut, int filmic_n, float filmic_desat
) {
    const float w0_mul = (w0 > 0.0f) ? (1.0f / fmaxf(1.0f - w0, 0.1f)) : (1.0f + w0);
    const float b0_inv = (b0 > 0.0f) ? (1.0f - b0) : 1.0f;
    const int do_ev_hs = (fabsf(ev_gain - 1.0f) >= 1e-4f || fabsf(hi_k) >= 1e-3f || fabsf(sh_k) >= 1e-3f);
    const int do_w0 = fabsf(w0) >= 1e-4f;
    const int do_b0 = fabsf(b0) >= 3e-4f;
    float toe_lut[1025];
    if (do_b0 && b0 < 0.0f) {
        const double alpha = (2.2 / 0.30) * (double)(-b0);
        toe_lut[0] = 0.0f;
        for (int k = 1; k <= 1024; ++k) {
            double x = (double)k / 1024.0;
            double om = 1.0 - x;
            toe_lut[k] = (float)pow(x, 1.0 + alpha * om * om);
        }
    }
    const float *toe_ptr = toe_lut;
    const int do_sat = fabsf(sat - 1.0f) >= 1e-3f;
    const int do_vib = fabsf(vib2) >= 2e-3f;
    const int do_filmic = (filmic_lut != NULL && filmic_n > 1);
    const int do_hsv = do_hsl || do_vib;

    const int chunk = 64;
    const int nchunks = (h + chunk - 1) / chunk;
    PARALLEL_FOR(nchunks, {
        int y0 = idx * chunk;
        int y1 = y0 + chunk;
        if (y1 > h) y1 = h;
        size_t n = (size_t)(y1 - y0) * (size_t)w;
        const float *s = src + (size_t)y0 * (size_t)w * 3;
        float *d = dst + (size_t)y0 * (size_t)w * 3;
        for (size_t i = 0; i < n; ++i) {
            float r = clampf(s[0], 0.0f, 1.0f);
            float g = clampf(s[1], 0.0f, 1.0f);
            float b = clampf(s[2], 0.0f, 1.0f);

            /* 1) tone_adjust */
            if (do_tone) {
                if (do_ev_hs) {
                    float Y = clampf(0.299f * r + 0.587f * g + 0.114f * b, 0.0f, 1.0f);
                    float Y2 = Y * ev_gain;
                    if (fabsf(sh_k) >= 1e-3f || fabsf(hi_k) >= 1e-3f) {
                        float Yc = clampf(Y2, 0.0f, 1.0f);
                        float inv = 1.0f - Yc;
                        if (fabsf(sh_k) >= 1e-3f) Y2 += sh_k * Yc * inv * inv * inv;
                        if (fabsf(hi_k) >= 1e-3f) Y2 += hi_k * Yc * Yc * Yc * inv;
                    }
                    float ratio = (Y2 > 0.0f ? Y2 : 0.0f) / (Y > 1e-6f ? Y : 1e-6f);
                    r = clampf(r * ratio, 0.0f, 1.0f);
                    g = clampf(g * ratio, 0.0f, 1.0f);
                    b = clampf(b * ratio, 0.0f, 1.0f);
                }
                if (do_w0) {
                    r = clampf(r * w0_mul, 0.0f, 1.0f);
                    g = clampf(g * w0_mul, 0.0f, 1.0f);
                    b = clampf(b * w0_mul, 0.0f, 1.0f);
                }
                if (do_b0) {
                    if (b0 > 0.0f) {
                        r = b0 + r * b0_inv;
                        g = b0 + g * b0_inv;
                        b = b0 + b * b0_inv;
                    } else {
                        float pr = clampf(r, 0.0f, 1.0f) * 1024.0f;
                        int ir = (int)pr; if (ir > 1023) ir = 1023;
                        r = toe_ptr[ir] + (pr - (float)ir) * (toe_ptr[ir + 1] - toe_ptr[ir]);

                        float pg = clampf(g, 0.0f, 1.0f) * 1024.0f;
                        int ig = (int)pg; if (ig > 1023) ig = 1023;
                        g = toe_ptr[ig] + (pg - (float)ig) * (toe_ptr[ig + 1] - toe_ptr[ig]);

                        float pb = clampf(b, 0.0f, 1.0f) * 1024.0f;
                        int ib = (int)pb; if (ib > 1023) ib = 1023;
                        b = toe_ptr[ib] + (pb - (float)ib) * (toe_ptr[ib + 1] - toe_ptr[ib]);
                    }
                }
                r = clampf(r, 0.0f, 1.0f);
                g = clampf(g, 0.0f, 1.0f);
                b = clampf(b, 0.0f, 1.0f);
            }

            /* 2) curves */
            if (cr) r = lut_nearest(cr, curve_n, r);
            if (cg) g = lut_nearest(cg, curve_n, g);
            if (cb) b = lut_nearest(cb, curve_n, b);
            if (cm) {
                r = lut_nearest(cm, curve_n, r);
                g = lut_nearest(cm, curve_n, g);
                b = lut_nearest(cm, curve_n, b);
            }

            /* 3) HSL + vibrance */
            if (do_hsv) {
                float mx = fmaxf(fmaxf(r, g), b);
                float mn = fminf(fminf(r, g), b);
                float diff = mx - mn;
                float H = 0.0f;
                float S = (mx > 1e-8f) ? (diff / mx) : 0.0f;
                float V = mx;
                if (diff > 1e-8f) {
                    float inv_d = 1.0f / diff;
                    if (mx == r) {
                        H = fmodf((g - b) * inv_d, 6.0f);
                        if (H < 0.0f) H += 6.0f;
                    } else if (mx == g) {
                        H = (b - r) * inv_d + 2.0f;
                    } else {
                        H = (r - g) * inv_d + 4.0f;
                    }
                    H *= (1.0f / 6.0f);
                    if (H >= 1.0f) H -= 1.0f;
                }
                if (do_hsl) {
                    int hi = (int)(H * (float)hsl_n) & (hsl_n - 1);
                    float wS = clampf(S * (1.0f / 0.15f), 0.0f, 1.0f);
                    H += h_lut[hi] * wS;
                    H -= floorf(H);
                    S = clampf(S * (1.0f + s_lut[hi] * wS), 0.0f, 1.0f);
                    V = clampf(V * (1.0f + l_lut[hi] * wS), 0.0f, 1.0f);
                }
                if (do_vib) {
                    S = clampf(S + vib2 * (1.0f - S) * S, 0.0f, 1.0f);
                }
                /* HSV -> RGB */
                float h6 = (H - floorf(H)) * 6.0f;
                int sec = (int)floorf(h6) % 6;
                float f = h6 - floorf(h6);
                float p = V * (1.0f - S);
                float q = V * (1.0f - S * f);
                float t = V * (1.0f - S * (1.0f - f));
                switch (sec) {
                    case 0: r = V; g = t; b = p; break;
                    case 1: r = q; g = V; b = p; break;
                    case 2: r = p; g = V; b = t; break;
                    case 3: r = p; g = q; b = V; break;
                    case 4: r = t; g = p; b = V; break;
                    default: r = V; g = p; b = q; break;
                }
            }

            /* 4) saturation */
            if (do_sat) {
                float Y = 0.299f * r + 0.587f * g + 0.114f * b;
                r = clampf(Y + (r - Y) * sat, 0.0f, 1.0f);
                g = clampf(Y + (g - Y) * sat, 0.0f, 1.0f);
                b = clampf(Y + (b - Y) * sat, 0.0f, 1.0f);
            }

            /* 5) AgX-style filmic highlight rolloff */
            if (do_filmic) {
                float Y = 0.299f * r + 0.587f * g + 0.114f * b;
                if (Y > 0.62f) {
                    float t = clampf((Y - 0.62f) * (1.0f / 0.38f), 0.0f, 1.0f);
                    float desat = t * t * filmic_desat;
                    r += (Y - r) * desat;
                    g += (Y - g) * desat;
                    b += (Y - b) * desat;
                }
                r = lut_linear(filmic_lut, filmic_n, r);
                g = lut_linear(filmic_lut, filmic_n, g);
                b = lut_linear(filmic_lut, filmic_n, b);
            }

            d[0] = clampf(r, 0.0f, 1.0f);
            d[1] = clampf(g, 0.0f, 1.0f);
            d[2] = clampf(b, 0.0f, 1.0f);
            s += 3;
            d += 3;
        }
    });
}

/* --------------------------------------------------------------------------
 * 5. Fast Separable 2D Box Blur helper (1-channel float32, multi-core)
 * -------------------------------------------------------------------------- */
static void box_blur_plane(const float *src, float *tmp, float *dst, int h, int w, int r) {
    const float inv_k = 1.0f / (float)(2 * r + 1);
    const int chunk_h = 64;
    const int nchunks_h = (h + chunk_h - 1) / chunk_h;
    /* Horizontal pass */
    PARALLEL_FOR(nchunks_h, {
        int y0 = idx * chunk_h;
        int y1 = y0 + chunk_h;
        if (y1 > h) y1 = h;
        for (int y = y0; y < y1; ++y) {
            const float *row = src + (size_t)y * (size_t)w;
            float *out = tmp + (size_t)y * (size_t)w;
            double acc = (double)row[0] * (double)(r + 1);
            for (int dx = 1; dx <= r; ++dx) {
                int x = dx < w ? dx : (w - 1);
                acc += (double)row[x];
            }
            out[0] = (float)(acc * inv_k);
            for (int x = 1; x < w; ++x) {
                int x_add = x + r; if (x_add >= w) x_add = w - 1;
                int x_sub = x - r - 1; if (x_sub < 0) x_sub = 0;
                acc += (double)row[x_add] - (double)row[x_sub];
                out[x] = (float)(acc * inv_k);
            }
        }
    });
    /* Vertical pass (parallelized over column blocks for cache locality) */
    const int chunk_w = 128;
    const int nchunks_w = (w + chunk_w - 1) / chunk_w;
    PARALLEL_FOR(nchunks_w, {
        int x0 = idx * chunk_w;
        int x1 = x0 + chunk_w;
        if (x1 > w) x1 = w;
        int cw = x1 - x0;
        double *acc = (double *)malloc((size_t)cw * sizeof(double));
        if (!acc) return;
        for (int j = 0; j < cw; ++j) {
            acc[j] = (double)tmp[x0 + j] * (double)(r + 1);
        }
        for (int dy = 1; dy <= r; ++dy) {
            int yy = dy < h ? dy : (h - 1);
            const float *trow = tmp + (size_t)yy * (size_t)w + x0;
            for (int j = 0; j < cw; ++j) acc[j] += (double)trow[j];
        }
        float *d0 = dst + x0;
        for (int j = 0; j < cw; ++j) d0[j] = (float)(acc[j] * inv_k);
        for (int y = 1; y < h; ++y) {
            int y_add = y + r; if (y_add >= h) y_add = h - 1;
            int y_sub = y - r - 1; if (y_sub < 0) y_sub = 0;
            const float *r_add = tmp + (size_t)y_add * (size_t)w + x0;
            const float *r_sub = tmp + (size_t)y_sub * (size_t)w + x0;
            float *drow = dst + (size_t)y * (size_t)w + x0;
            for (int j = 0; j < cw; ++j) {
                acc[j] += (double)r_add[j] - (double)r_sub[j];
                drow[j] = (float)(acc[j] * inv_k);
            }
        }
        free(acc);
    });
}

/* --------------------------------------------------------------------------
 * 6. Spatial ops: Luma Denoise, Luma USM Sharpen, Chroma Denoise, Vignette
 * -------------------------------------------------------------------------- */
int decast_luma_denoise(const float *src, float *dst, int h, int w, int radius, float strength) {
    size_t npix = (size_t)h * (size_t)w;
    float *luma = (float *)malloc(npix * sizeof(float));
    float *luma2 = (float *)malloc(npix * sizeof(float));
    float *tmp = (float *)malloc(npix * sizeof(float));
    float *mean = (float *)malloc(npix * sizeof(float));
    float *mean2 = (float *)malloc(npix * sizeof(float));
    if (!luma || !luma2 || !tmp || !mean || !mean2) {
        free(luma); free(luma2); free(tmp); free(mean); free(mean2);
        return -1;
    }
    const int chunk = 64;
    const int nchunks = (h + chunk - 1) / chunk;
    PARALLEL_FOR(nchunks, {
        int y0 = idx * chunk;
        int y1 = y0 + chunk; if (y1 > h) y1 = h;
        for (int y = y0; y < y1; ++y) {
            const float *s = src + (size_t)y * (size_t)w * 3;
            float *ly = luma + (size_t)y * (size_t)w;
            float *ly2 = luma2 + (size_t)y * (size_t)w;
            for (int x = 0; x < w; ++x) {
                float v = 0.299f * s[0] + 0.587f * s[1] + 0.114f * s[2];
                ly[x] = v;
                ly2[x] = v * v;
                s += 3;
            }
        }
    });
    box_blur_plane(luma, tmp, mean, h, w, radius);
    box_blur_plane(luma2, tmp, mean2, h, w, radius);
    const float nv = 0.05f * 0.05f;
    const float snv = strength * nv;
    PARALLEL_FOR(nchunks, {
        int y0 = idx * chunk;
        int y1 = y0 + chunk; if (y1 > h) y1 = h;
        for (int y = y0; y < y1; ++y) {
            const float *s = src + (size_t)y * (size_t)w * 3;
            float *d = dst + (size_t)y * (size_t)w * 3;
            const float *ly = luma + (size_t)y * (size_t)w;
            const float *mn = mean + (size_t)y * (size_t)w;
            const float *m2 = mean2 + (size_t)y * (size_t)w;
            for (int x = 0; x < w; ++x) {
                float var = m2[x] - mn[x] * mn[x];
                if (var < 0.0f) var = 0.0f;
                float delta = (mn[x] - ly[x]) * (snv / (var + nv));
                float r = s[0], g = s[1], b = s[2];
                float cmin = fminf(fminf(r, g), b);
                float cmax = fmaxf(fmaxf(r, g), b);
                delta = clampf(delta, -cmin, 1.0f - cmax);
                d[0] = r + delta;
                d[1] = g + delta;
                d[2] = b + delta;
                s += 3; d += 3;
            }
        }
    });
    free(luma); free(luma2); free(tmp); free(mean); free(mean2);
    return 0;
}

int decast_unsharp_luma(const float *src, float *dst, int h, int w, int radius, float amount) {
    size_t npix = (size_t)h * (size_t)w;
    float *luma = (float *)malloc(npix * sizeof(float));
    float *tmp = (float *)malloc(npix * sizeof(float));
    float *blur = (float *)malloc(npix * sizeof(float));
    if (!luma || !tmp || !blur) {
        free(luma); free(tmp); free(blur);
        return -1;
    }
    const int chunk = 64;
    const int nchunks = (h + chunk - 1) / chunk;
    PARALLEL_FOR(nchunks, {
        int y0 = idx * chunk;
        int y1 = y0 + chunk; if (y1 > h) y1 = h;
        for (int y = y0; y < y1; ++y) {
            const float *s = src + (size_t)y * (size_t)w * 3;
            float *ly = luma + (size_t)y * (size_t)w;
            for (int x = 0; x < w; ++x) {
                ly[x] = 0.299f * s[0] + 0.587f * s[1] + 0.114f * s[2];
                s += 3;
            }
        }
    });
    box_blur_plane(luma, tmp, blur, h, w, radius);
    PARALLEL_FOR(nchunks, {
        int y0 = idx * chunk;
        int y1 = y0 + chunk; if (y1 > h) y1 = h;
        for (int y = y0; y < y1; ++y) {
            const float *s = src + (size_t)y * (size_t)w * 3;
            float *d = dst + (size_t)y * (size_t)w * 3;
            const float *ly = luma + (size_t)y * (size_t)w;
            const float *bl = blur + (size_t)y * (size_t)w;
            for (int x = 0; x < w; ++x) {
                float delta = (ly[x] - bl[x]) * amount;
                d[0] = clampf(s[0] + delta, 0.0f, 1.0f);
                d[1] = clampf(s[1] + delta, 0.0f, 1.0f);
                d[2] = clampf(s[2] + delta, 0.0f, 1.0f);
                s += 3; d += 3;
            }
        }
    });
    free(luma); free(tmp); free(blur);
    return 0;
}

int decast_chroma_denoise(const float *src, float *dst, int h, int w, int radius) {
    size_t npix = (size_t)h * (size_t)w;
    float *luma = (float *)malloc(npix * sizeof(float));
    float *pr = (float *)malloc(npix * sizeof(float));
    float *pb = (float *)malloc(npix * sizeof(float));
    float *tmp = (float *)malloc(npix * sizeof(float));
    float *pr_b = (float *)malloc(npix * sizeof(float));
    float *pb_b = (float *)malloc(npix * sizeof(float));
    if (!luma || !pr || !pb || !tmp || !pr_b || !pb_b) {
        free(luma); free(pr); free(pb); free(tmp); free(pr_b); free(pb_b);
        return -1;
    }
    const int chunk = 64;
    const int nchunks = (h + chunk - 1) / chunk;
    PARALLEL_FOR(nchunks, {
        int y0 = idx * chunk;
        int y1 = y0 + chunk; if (y1 > h) y1 = h;
        for (int y = y0; y < y1; ++y) {
            const float *s = src + (size_t)y * (size_t)w * 3;
            size_t off = (size_t)y * (size_t)w;
            for (int x = 0; x < w; ++x) {
                float Y = 0.299f * s[0] + 0.587f * s[1] + 0.114f * s[2];
                luma[off + x] = Y;
                pr[off + x] = s[0] - Y;
                pb[off + x] = s[2] - Y;
                s += 3;
            }
        }
    });
    box_blur_plane(pr, tmp, pr_b, h, w, radius);
    box_blur_plane(pb, tmp, pb_b, h, w, radius);
    const float inv_w1 = 1.0f / 0.587f;
    PARALLEL_FOR(nchunks, {
        int y0 = idx * chunk;
        int y1 = y0 + chunk; if (y1 > h) y1 = h;
        for (int y = y0; y < y1; ++y) {
            float *d = dst + (size_t)y * (size_t)w * 3;
            size_t off = (size_t)y * (size_t)w;
            for (int x = 0; x < w; ++x) {
                float Y = luma[off + x];
                float r2 = Y + pr_b[off + x];
                float b2 = Y + pb_b[off + x];
                float g2 = (Y - 0.299f * r2 - 0.114f * b2) * inv_w1;
                d[0] = clampf(r2, 0.0f, 1.0f);
                d[1] = clampf(g2, 0.0f, 1.0f);
                d[2] = clampf(b2, 0.0f, 1.0f);
                d += 3;
            }
        }
    });
    free(luma); free(pr); free(pb); free(tmp); free(pr_b); free(pb_b);
    return 0;
}

void decast_vignette(
    const float *src, float *dst, int h, int w,
    float cx, float cy, float inv_rx, float inv_ry, float a07
) {
    const float inv_s2 = 0.7071067811865475f;
    const float inv_span = 1.0f / 0.65f;
    const int chunk = 64;
    const int nchunks = (h + chunk - 1) / chunk;
    PARALLEL_FOR(nchunks, {
        int y0 = idx * chunk;
        int y1 = y0 + chunk; if (y1 > h) y1 = h;
        for (int y = y0; y < y1; ++y) {
            float dy = ((float)y - cy) * inv_ry;
            float dy2 = dy * dy;
            const float *s = src + (size_t)y * (size_t)w * 3;
            float *d = dst + (size_t)y * (size_t)w * 3;
            for (int x = 0; x < w; ++x) {
                float dx = ((float)x - cx) * inv_rx;
                float r = sqrtf(dy2 + dx * dx) * inv_s2;
                float t = clampf((r - 0.35f) * inv_span, 0.0f, 1.0f);
                float gain = 1.0f + a07 * t * t * (3.0f - 2.0f * t);
                d[0] = clampf(s[0] * gain, 0.0f, 1.0f);
                d[1] = clampf(s[1] * gain, 0.0f, 1.0f);
                d[2] = clampf(s[2] * gain, 0.0f, 1.0f);
                s += 3; d += 3;
            }
        }
    });
}

/* --------------------------------------------------------------------------
 * 7. Multi-Core Exact Slope Voting for _detect_outer_edge
 *    Matches decast.py's exact 145-angle NMS candidate selection.
 * -------------------------------------------------------------------------- */
int decast_vote_edges(
    const float *grad, int h, int n_ts, int limit,
    const float *tx, const float *threshold,
    const float *slopes, int n_slopes,
    float *out_scores, float *out_ds, float *out_slopes
) {
    const int max_per_slope = 8;
    int *counts = (int *)calloc((size_t)n_slopes, sizeof(int));
    if (!counts) return 0;

    PARALLEL_FOR(n_slopes, {
        int si = idx;
        float slope = slopes[si];
        int nd = limit - 1;
        if (nd <= 0) return;
        float *scores = (float *)malloc((size_t)nd * sizeof(float));
        float *supports = (float *)malloc((size_t)nd * sizeof(float));
        if (!scores || !supports) {
            free(scores); free(supports);
            return;
        }
        const float inv_nts = 1.0f / (float)n_ts;
        for (int di = 0; di < nd; ++di) {
            float dval = (float)(di + 1);
            int sup_cnt = 0;
            float sum_ratio = 0.0f;
            for (int c = 0; c < n_ts; ++c) {
                int y = (int)lrintf(dval + slope * tx[c]);
                if (y >= 1 && y < limit) {
                    int yc = y < (h - 2) ? y : (h - 2);
                    float g = grad[(size_t)yc * (size_t)n_ts + (size_t)c];
                    float thr = threshold[c];
                    if (g > thr) sup_cnt++;
                    float rat = g / thr;
                    if (rat > 5.0f) rat = 5.0f;
                    sum_ratio += rat;
                }
            }
            float sup = (float)sup_cnt * inv_nts;
            supports[di] = sup;
            scores[di] = (sum_ratio * inv_nts) * sup * sup;
        }
        int found = 0;
        int base = si * max_per_slope;
        for (int k = 0; k < max_per_slope; ++k) {
            int best_j = 0;
            float best_s = scores[0];
            for (int di = 1; di < nd; ++di) {
                if (scores[di] > best_s) {
                    best_s = scores[di];
                    best_j = di;
                }
            }
            if (best_s <= 0.0f) break;
            if (supports[best_j] >= 0.50f) {
                out_scores[base + found] = best_s;
                out_ds[base + found] = (float)(best_j + 1);
                out_slopes[base + found] = slope;
                found++;
            }
            int lo = best_j - 3; if (lo < 0) lo = 0;
            int hi = best_j + 4; if (hi > nd) hi = nd;
            for (int di = lo; di < hi; ++di) scores[di] = 0.0f;
        }
        counts[si] = found;
        free(scores);
        free(supports);
    });

    /* Compact results in deterministic slope order */
    int total = 0;
    for (int si = 0; si < n_slopes; ++si) {
        int base = si * max_per_slope;
        for (int k = 0; k < counts[si]; ++k) {
            out_scores[total] = out_scores[base + k];
            out_ds[total] = out_ds[base + k];
            out_slopes[total] = out_slopes[base + k];
            total++;
        }
    }
    free(counts);
    return total;
}

/* --------------------------------------------------------------------------
 * 8. Fast float32 RGB -> uint8 RGBA packing for zero-JPEG native preview
 * -------------------------------------------------------------------------- */
void decast_pack_rgba8(const float *src, uint8_t *dst, int h, int w) {
    const int chunk = 64;
    const int nchunks = (h + chunk - 1) / chunk;
    PARALLEL_FOR(nchunks, {
        int y0 = idx * chunk;
        int y1 = y0 + chunk; if (y1 > h) y1 = h;
        size_t n = (size_t)(y1 - y0) * (size_t)w;
        const float *s = src + (size_t)y0 * (size_t)w * 3;
        uint8_t *d = dst + (size_t)y0 * (size_t)w * 4;
        for (size_t i = 0; i < n; ++i) {
            d[0] = (uint8_t)(clampf(s[0], 0.0f, 1.0f) * 255.0f + 0.5f);
            d[1] = (uint8_t)(clampf(s[1], 0.0f, 1.0f) * 255.0f + 0.5f);
            d[2] = (uint8_t)(clampf(s[2], 0.0f, 1.0f) * 255.0f + 0.5f);
            d[3] = 255;
            s += 3;
            d += 4;
        }
    });
}
