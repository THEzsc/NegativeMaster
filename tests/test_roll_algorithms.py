"""Unit tests for Roll Gate Consensus, 120/positive-slide crop, adaptive darkroom tone, and batch HDR QC."""
from pathlib import Path
import sys
import tempfile
import unittest
import numpy as np
import tifffile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "FilmDecastSwift/Support"))

import conversion_advisor
import decast
import gui
import hdr_batch


class RollAlgorithmsTests(unittest.TestCase):
    def test_roll_crop_consensus_snaps_outlier_edges_and_locks_aspect(self):
        items = [
            dict(rect=[0.05, 0.05, 0.95, 0.95], angle=0.2, detected_edges=4, status="detected", leveled=True, analysis_shape=[400, 600]),
            dict(rect=[0.052, 0.048, 0.948, 0.952], angle=0.3, detected_edges=4, status="detected", leveled=True, analysis_shape=[400, 600]),
            dict(rect=[0.049, 0.051, 0.951, 0.949], angle=0.25, detected_edges=4, status="detected", leveled=True, analysis_shape=[400, 600]),
            # Outlier frame where a dark roof fooled y0 to 0.21!
            dict(rect=[0.051, 0.210, 0.949, 0.950], angle=0.2, detected_edges=4, status="detected", leveled=True, analysis_shape=[400, 600]),
            # Uncertain frame with no edges found
            dict(rect=[0.0, 0.0, 1.0, 1.0], angle=0.0, detected_edges=0, status="uncertain", leveled=False, analysis_shape=[400, 600]),
        ]
        refined = decast.refine_roll_crop_consensus(items, max_edge_deviation=0.035)
        self.assertAlmostEqual(refined[3]["rect"][1], 0.05, delta=0.005)
        self.assertIn("top", refined[3].get("consensus_edges", []))
        self.assertEqual(refined[4]["status"], "consensus")
        self.assertAlmostEqual(refined[4]["rect"][0], 0.05, delta=0.005)

        # Aspect lock 1:1 on 600x400 canvas should produce equal pixel width & height
        locked = decast.refine_roll_crop_consensus(items[:3], aspect_lock="1:1")
        r = locked[0]["rect"]
        pw = (r[2] - r[0]) * 600.0
        ph = (r[3] - r[1]) * 400.0
        self.assertAlmostEqual(pw, ph, delta=1.5)

    def test_positive_slide_and_medium_120_border_modes(self):
        # 1) Positive 6x6 slide on dark carrier mask
        h, w = 400, 600
        slide = np.full((h, w, 3), 0.001, dtype=np.float32)
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        tex = 0.25 + 0.35 * np.sin(xx * 0.08) * np.cos(yy * 0.08) + 0.2 * (yy / h)
        slide[20:380, 120:480] = np.clip(tex[20:380, 120:480, None], 0.05, 0.9)
        res = decast.detect_film_alignment(slide, auto_level=False, border_mode="positive_slide", aspect_lock="1:1")
        self.assertEqual(res["status"], "detected")
        r = res["rect"]
        self.assertAlmostEqual(r[0], 0.20, delta=0.03)
        self.assertAlmostEqual(r[2], 0.80, delta=0.03)
        self.assertAlmostEqual((r[2] - r[0]) * w, (r[3] - r[1]) * h, delta=4.0)

        # 2) 120 medium-format negative: outer white light table (0.95) + unexposed film border (0.30) + inner image
        med = np.full((600, 400, 3), 0.95, dtype=np.float32)
        med[110:490, 20:380] = 0.30  # 120 film strip clear base
        iy, ix = np.mgrid[0:280, 0:340].astype(np.float32)
        inner = 0.08 + 0.06 * np.sin(ix * 0.12) * np.cos(iy * 0.12)
        med[160:440, 30:370] = np.clip(inner[..., None], 0.02, 0.20)
        res120 = decast.detect_film_alignment(med, auto_level=False, border_mode="medium_120")
        self.assertEqual(res120["status"], "detected")
        r120 = res120["rect"]
        self.assertGreater(r120[1], 0.24)
        self.assertLess(r120[3], 0.76)

    def test_darkroom_auto_tone_bw_and_positive_reversal(self):
        rng = np.random.default_rng(42)
        h, w = 160, 240
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        # 1) Hazy/veiled B&W negative (compressed density range -> lifted blacks in positive)
        density = 0.25 + 0.55 * (xx / w) + 0.15 * np.sin(yy * 0.1)
        lin_bw = np.repeat(np.power(10.0, -density)[..., None], 3, axis=-1).astype(np.float32)
        p_bw = dict(gui.DEFAULTS, mode="bw", input_gamma="linear")
        out_bw = conversion_advisor.analyze_darkroom_tone(lin_bw, p_bw)
        self.assertTrue(out_bw["ok"])
        self.assertIn("filmic_rolloff", out_bw["patch"])
        self.assertLessEqual(out_bw["patch"]["blacks"], 0.0)
        self.assertGreater(out_bw["patch"]["contrast"], 0.10)

        # 2) High-DR positive reversal slide (warm backlight tint + wide EV span)
        lin_pos = np.clip(0.002 + 0.85 * ((xx / w) ** 2.6), 1e-4, 0.95).astype(np.float32)
        rgb_pos = np.stack([lin_pos * 1.05, lin_pos * 1.0, lin_pos * 0.90], axis=-1)
        p_pos = dict(gui.DEFAULTS, mode="positive", input_gamma="linear")
        out_pos = conversion_advisor.analyze_darkroom_tone(rgb_pos, p_pos, neutral_bw_positive=True)
        self.assertTrue(out_pos["ok"])
        self.assertEqual(out_pos["patch"]["wb"], "none")
        self.assertEqual(out_pos["patch"]["saturation"], 0.0)
        self.assertGreater(out_pos["patch"]["shadows"], 20.0)
        self.assertLess(out_pos["patch"]["highlights"], -20.0)

    def test_qc_contact_sheet_renders_clean_jpeg(self):
        with tempfile.TemporaryDirectory() as td:
            paths = []
            for i in range(3):
                p = Path(td) / f"f{i}.tif"
                arr = np.full((120, 160, 3), 0.2 + 0.2 * i, dtype=np.float32)
                tifffile.imwrite(p, arr, photometric="rgb")
                paths.append(str(p))
            out = Path(td) / "qc.jpg"
            res = hdr_batch.generate_qc_contact_sheet(
                paths, str(out), lambda _: dict(gui.DEFAULTS, mode="positive", input_gamma="linear"), cols=3
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["count"], 3)
            self.assertTrue(out.is_file())
            self.assertGreater(out.stat().st_size, 1500)

    def test_tone_adjust_blacks_smooth_toe_preserves_shadow_gradations(self):
        # Negative blacks must deepen deep shadows smoothly without hard-clipping 0.02..0.10 to 0.
        ramp = np.array([[[0.0, 0.0, 0.0], [0.02, 0.02, 0.02], [0.05, 0.05, 0.05],
                          [0.10, 0.10, 0.10], [0.50, 0.50, 0.50], [1.0, 1.0, 1.0]]], dtype=np.float32)
        out = decast.tone_adjust(ramp, blacks=-40.0)[0, :, 0]
        self.assertAlmostEqual(float(out[0]), 0.0, places=6)
        self.assertAlmostEqual(float(out[5]), 1.0, places=6)
        # Strictly preserves all dark shadow gradations (> 0 and strictly monotonic)
        self.assertGreater(float(out[1]), 0.0001)
        self.assertGreater(float(out[2]), 0.003)
        self.assertLess(float(out[1]), float(out[2]))
        self.assertLess(float(out[2]), float(out[3]))
        self.assertLess(float(out[3]), 0.10)  # actually darkened


if __name__ == "__main__":
    unittest.main()
