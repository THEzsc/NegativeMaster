"""Regression tests for native C acceleration parity and advanced auto algorithms."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import conversion_advisor
import decast
import decast_accel
import gui


def _synthetic_negative(h=240, w=320, mask=(0.82, 0.42, 0.22)):
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    scene = np.stack([
        0.18 + 0.64 * (xx / w),
        0.14 + 0.68 * (yy / h),
        0.12 + 0.56 * ((xx + yy) / (w + h)),
    ], axis=-1)
    m = np.asarray(mask, dtype=np.float32)
    return np.clip(m * np.power(10.0, -scene * 1.1), 1e-4, 1.0).astype(np.float32)


class AccelAndAutoAlgorithmTests(unittest.TestCase):
    def test_c_accelerator_parity_with_numpy_reference(self):
        if not decast_accel.AVAILABLE:
            self.skipTest("libdecast_fast.dylib not built")
        neg = _synthetic_negative(240, 320)
        opts = gui.make_opts(dict(
            gui.DEFAULTS,
            exposure=0.25, highlights=-20, shadows=25, whites=8, blacks=-8,
            curve=[[0, 0], [0.25, 0.22], [0.75, 0.80], [1, 1]],
            hsl={"orange": {"h": -8, "s": 12, "l": 5}, "blue": {"s": -15}},
            vibrance=18, saturation=1.12,
            sharpen=0.7, sharpen_radius=2.0,
            denoise=2, luma_denoise=15, vignette=-18,
            dye_unmix=0.4, auto_crossover=0.45, filmic_rolloff=0.35,
            wb="smart",
        ))
        out_c = decast.convert_negative(neg, opts)
        decast_accel.AVAILABLE = False
        try:
            out_py = decast.convert_negative(neg, opts)
        finally:
            decast_accel.AVAILABLE = True
        self.assertLess(float(np.mean(np.abs(out_c - out_py))), 1e-4)
        self.assertLess(float(np.max(np.abs(out_c - out_py))), 3e-3)

        opts_nd = gui.make_opts(dict(gui.DEFAULTS, negadoctor=True, nd_gamma=2.8))
        nd_c = decast.convert_negative(neg, opts_nd)
        decast_accel.AVAILABLE = False
        try:
            nd_py = decast.convert_negative(neg, opts_nd)
        finally:
            decast_accel.AVAILABLE = True
        self.assertLess(float(np.max(np.abs(nd_c - nd_py))), 1e-4)

    def test_dye_unmix_preserves_neutral_gray_and_separates_colors(self):
        gray = np.full((16, 16, 3), 0.5, dtype=np.float32)
        out_gray = decast.apply_dye_unmix(gray, 0.6)
        np.testing.assert_allclose(out_gray, gray, atol=1e-6)
        red_patch = np.array([[[0.9, 0.3, 0.2]]], dtype=np.float32)
        out_red = decast.apply_dye_unmix(red_patch, 0.5)
        self.assertGreater(float(out_red[0, 0, 0] - out_red[0, 0, 1]),
                           float(red_patch[0, 0, 0] - red_patch[0, 0, 1]))

    def test_smart_grey_edge_wb_resists_dominant_blue_sky(self):
        # 80% flat blue sky + 20% textured neutral gray checkerboard with warm cast
        img = np.empty((200, 200, 3), dtype=np.float32)
        img[:] = [0.22, 0.45, 0.85]  # dominant blue sky (zero gradient inside)
        # Neutral checkerboard in lower region (strong edges!)
        yy, xx = np.mgrid[140:200, 0:200]
        checker = ((yy // 6 + xx // 6) % 2).astype(np.float32)
        neutral = (0.30 + 0.40 * checker)[..., None] * np.array([1.0, 1.0, 1.0], dtype=np.float32)
        img[140:200, :] = neutral
        # Apply a slight warm cast across the whole image
        cast = np.array([1.12, 1.0, 0.88], dtype=np.float32)
        biased = np.clip(img * cast, 0.0, 1.0)

        out_smart = decast.wb_smart_grey_edge(biased)
        # Naive gray world on the same image
        flat = biased.reshape(-1, 3)
        mean = flat.mean(axis=0)
        out_gray = np.clip(biased * (mean.mean() / mean), 0.0, 1.0)

        # Measure how close the neutral checkerboard stays to neutral (R==G==B)
        patch_smart = out_smart[150:190, 20:180].mean(axis=(0, 1))
        patch_gray = out_gray[150:190, 20:180].mean(axis=(0, 1))
        err_smart = float(patch_smart.max() - patch_smart.min())
        err_gray = float(patch_gray.max() - patch_gray.min())
        self.assertLess(err_smart, err_gray)

    def test_crossover_suppression_reduces_shadow_and_highlight_casts(self):
        h, w = 120, 120
        img = np.zeros((h, w, 3), dtype=np.float32)
        img[:40] = [0.14, 0.10, 0.14]    # shadow with magenta cast
        img[40:80] = [0.50, 0.50, 0.50]  # neutral midtone
        img[80:] = [0.85, 0.90, 0.85]    # highlight with green cast
        out = decast.suppress_crossover(img, strength=0.8)
        sh_before = float(np.ptp(img[:40].mean(axis=(0, 1))))
        sh_after = float(np.ptp(out[:40].mean(axis=(0, 1))))
        hl_before = float(np.ptp(img[80:].mean(axis=(0, 1))))
        hl_after = float(np.ptp(out[80:].mean(axis=(0, 1))))
        mid_diff = float(np.max(np.abs(out[40:80] - img[40:80])))
        self.assertLess(sh_after, sh_before)
        self.assertLess(hl_after, hl_before)
        self.assertLess(mid_diff, 0.01)

    def test_filmic_rolloff_preserves_midtones_and_softens_highlights(self):
        img = np.linspace(0.0, 1.0, 256, dtype=np.float32).reshape(16, 16, 1)
        rgb = np.repeat(img, 3, axis=-1)
        out = decast.apply_filmic_rolloff(rgb, 0.5)
        self.assertTrue(np.all((out >= 0.0) & (out <= 1.0)))
        np.testing.assert_allclose(out[rgb <= 0.60], rgb[rgb <= 0.60], atol=1e-4)

    def test_roll_base_calibration_rejects_outlier_frame(self):
        true_mask = (0.82, 0.42, 0.22)
        samples = []
        for delta in (-0.01, 0.0, 0.01, 0.005, -0.005):
            m = tuple(v + delta for v in true_mask)
            neg = _synthetic_negative(160, 200, mask=m)
            neg[:12, :] = np.asarray(m, dtype=np.float32)  # unexposed film-base border
            samples.append(conversion_advisor.sample_roll_frame(neg, gui.DEFAULTS))
        # Inject one bad/corrupted outlier frame with totally different base
        bad = _synthetic_negative(160, 200, mask=(0.20, 0.20, 0.20))
        bad[:12, :] = np.asarray((0.20, 0.20, 0.20), dtype=np.float32)
        samples.append(conversion_advisor.sample_roll_frame(bad, gui.DEFAULTS))
        cal = conversion_advisor.calibrate_roll_base(samples)
        self.assertTrue(cal["ok"])
        self.assertEqual(cal["accepted_count"], 5)
        self.assertEqual(cal["rejected_count"], 1)
        np.testing.assert_allclose(cal["roll_dmin"], true_mask, atol=0.02)

    def test_worker_fast_raw_rgba_preview_prefetch_and_smart_color_undo(self):
        with tempfile.TemporaryDirectory() as folder:
            img_path = Path(folder) / "neg01.png"
            neg = (_synthetic_negative(240, 320) * 255).astype(np.uint8)
            Image.fromarray(neg, "RGB").save(img_path)
            raw_out = Path(folder) / "preview.rgba"
            worker = ROOT / "FilmDecastSwift/Support/native_worker.py"
            env = dict(
                PATH="/usr/bin:/bin",
                NM_DATA_ROOT=str(Path(folder) / "data"),
                NM_PREVIEW_CACHE=str(Path(folder) / "cache"),
            )
            proc = subprocess.Popen(
                [sys.executable, "-u", str(worker), str(ROOT)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, env=env,
            )
            try:
                def call(msg):
                    proc.stdin.write(json.dumps(msg) + "\n")
                    proc.stdin.flush()
                    line = proc.stdout.readline()
                    resp = json.loads(line)
                    self.assertTrue(resp["ok"], resp.get("error"))
                    return resp["result"]

                boot = call({"action": "bootstrap"})
                defaults = boot["defaults"]
                r = call({"action": "render", "body": {
                    "path": str(img_path), "params": defaults,
                    "interactive": False, "raw_out": str(raw_out),
                }})
                self.assertEqual(r["width"], 320)
                self.assertEqual(r["height"], 240)
                self.assertEqual(raw_out.stat().st_size, 320 * 240 * 4)
                self.assertTrue(r["histogram"]["ok"])

                pf = call({"action": "prefetch", "body": {"paths": [str(img_path)], "params": defaults}})
                self.assertEqual(pf["warmed"], 1)

                snap = call({"action": "batch_snapshot", "body": {"path": str(img_path)}})
                sample = call({"action": "sample_roll_frame", "body": {"path": str(img_path), "params": snap["params"]}})
                self.assertTrue(sample["ok"])
                cal = call({"action": "calibrate_roll_base", "body": {"samples": [sample]}})
                self.assertTrue(cal["ok"])
                patch = {
                    "roll_dmin": cal["roll_dmin"],
                    "wb": "smart",
                    "dye_unmix": 0.35,
                    "auto_crossover": 0.4,
                    "filmic_rolloff": 0.3,
                }
                applied = call({"action": "batch_apply", "body": {
                    "path": str(img_path), "token": snap["token"], "patch": patch,
                }})
                self.assertEqual(applied["params"]["wb"], "smart")
                self.assertEqual(applied["params"]["roll_dmin"], cal["roll_dmin"])
                restored = call({"action": "batch_restore", "body": {"undo_id": applied["undo_id"]}})
                self.assertIsNone(restored["params"]["roll_dmin"])
            finally:
                proc.stdin.close()
                proc.stdout.close()
                proc.stderr.close()
                proc.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
