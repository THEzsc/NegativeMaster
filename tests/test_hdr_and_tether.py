"""Tests for 32-bit dual-exposure HDR RAW merging, Ultra HDR Gain Map export, and USB camera tether."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import numpy as np
import tifffile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "FilmDecastSwift/Support"))

import camera_tether
import decast
import gui
import hdr_merge


def _make_high_dr_negative(h=192, w=256):
    """Synthetic 14-stop scene negative with bright sky/sun (very dense negative) + normal midtones + clear base."""
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    # Scene log-exposure from 0 (film base) to 2.8 density (extreme highlight sun)
    density = 0.05 + 1.4 * (xx / w) + 0.4 * (yy / h)
    # Bright sun spot at top-right: very dense negative (low transmittance ~ 0.004)
    sun = np.exp(-(((xx - w * 0.82) / 24.0) ** 2 + ((yy - h * 0.22) / 24.0) ** 2))
    density = density + 1.3 * sun
    mask = np.array([0.88, 0.48, 0.28], dtype=np.float32)
    trans = mask * np.power(10.0, -density[..., None])
    return np.clip(trans, 1e-4, 1.0).astype(np.float32)


class HDRAndTetherTests(unittest.TestCase):
    def test_dual_exposure_fusion_reduces_highlight_noise_and_measures_ev(self):
        rng = np.random.default_rng(7)
        true_lin = _make_high_dr_negative(192, 256)
        k_true = 8.0  # +3.0 EV
        # Simulate camera readout noise on both captures
        base = np.clip(true_lin + rng.normal(0.0, 0.002, true_lin.shape), 1e-5, 1.0).astype(np.float32)
        over = np.clip(true_lin * k_true + rng.normal(0.0, 0.002, true_lin.shape), 1e-5, 1.0).astype(np.float32)

        # Pass in swapped order (over first, base second) to verify auto-detection
        merged, stats = hdr_merge.fuse_linear_brackets(over, base, align=False)
        self.assertTrue(stats["swapped_order"])
        self.assertAlmostEqual(stats["measured_ev"], 3.0, delta=0.12)
        self.assertGreater(stats["over_coverage"], 0.2)

        # In dense negative highlights (true_lin < 0.03), merged SNR must be far cleaner than base alone
        dense_mask = true_lin < 0.03
        err_base = float(np.sqrt(np.mean((base[dense_mask] - true_lin[dense_mask]) ** 2)))
        err_merged = float(np.sqrt(np.mean((merged[dense_mask] - true_lin[dense_mask]) ** 2)))
        self.assertLess(err_merged, err_base * 0.35)

        # In bright film base (true_lin > 0.4, where over clipped to 1.0), merged must stay unclipped
        bright_mask = true_lin > 0.4
        err_bright = float(np.mean(np.abs(merged[bright_mask] - true_lin[bright_mask])))
        self.assertLess(err_bright, 0.01)

    def test_dual_exposure_file_merge_writes_float32_tiff_and_linear_sidecar(self):
        true_lin = _make_high_dr_negative(128, 160)
        base = np.clip(true_lin, 1e-5, 1.0).astype(np.float32)
        over = np.clip(true_lin * 4.0, 1e-5, 1.0).astype(np.float32)
        with tempfile.TemporaryDirectory() as folder:
            pa = Path(folder) / "shot_normal.tif"
            pb = Path(folder) / "shot_over.tif"
            out = Path(folder) / "shot_hdr.tif"
            tifffile.imwrite(pa, (base * 65535.0).astype(np.uint16), photometric="rgb")
            tifffile.imwrite(pb, (over * 65535.0).astype(np.uint16), photometric="rgb")
            stats = hdr_merge.merge_dual_exposure_files(pa, pb, out, align=False, input_gamma="linear")
            self.assertTrue(out.is_file())
            self.assertAlmostEqual(stats["measured_ev"], 2.0, delta=0.12)
            loaded = tifffile.imread(out)
            self.assertEqual(loaded.dtype, np.float32)
            sidecar = Path(gui.sidecar_path(str(out)))
            self.assertTrue(sidecar.is_file())
            self.assertEqual(gui._xml_to_data(sidecar.read_text())["P"]["input_gamma"], "linear")

    def test_ultrahdr_gainmap_jpeg_export_and_probe(self):
        exe = decast.find_ultrahdr_app()
        if not exe:
            self.skipTest("ultrahdr_app not installed")
        neg = _make_high_dr_negative(192, 256)
        opts = gui.make_opts(dict(gui.DEFAULTS, wb="smart", filmic_rolloff=0.3))
        sdr, hdr_lin = decast.convert_negative_hdr(neg, opts, headroom_ev=2.0)
        self.assertGreater(float(hdr_lin.max()), 1.5)
        self.assertLessEqual(float(sdr.max()), 1.001)
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "test_uhdr.jpg"
            decast.save_ultrahdr_jpeg(sdr, hdr_lin, str(out), quality=94)
            self.assertTrue(out.is_file())
            self.assertGreater(out.stat().st_size, 2000)
            # Probe with ultrahdr_app -m 1 -P to verify genuine Gain Map metadata
            probe = subprocess.run([exe, "-m", "1", "-P", "-j", str(out)], capture_output=True, text=True, timeout=15)
            self.assertEqual(probe.returncode, 0, probe.stderr)
            combined = (probe.stdout + probe.stderr).lower()
            self.assertIn("gainmap", combined)

    def test_shutter_parsing_and_bracket_selection(self):
        self.assertAlmostEqual(camera_tether.parse_shutter_seconds("1/250"), 1.0 / 250.0, places=6)
        self.assertAlmostEqual(camera_tether.parse_shutter_seconds("1/60s"), 1.0 / 60.0, places=6)
        self.assertAlmostEqual(camera_tether.parse_shutter_seconds("2.5\""), 2.5, places=6)
        self.assertIsNone(camera_tether.parse_shutter_seconds("Bulb"))
        choices = ["1/500", "1/250", "1/125", "1/60", "1/30", "1/15", "1/8", "1/4", "1/2", "1"]
        over, ev = camera_tether.choose_bracket_shutter(choices, "1/60", 3.0)
        self.assertEqual(over, "1/8")
        self.assertAlmostEqual(ev, 2.91, delta=0.15)

    def test_capture_dual_bracket_restores_shutter_and_merges(self):
        true_lin = _make_high_dr_negative(96, 128)
        calls = []

        def fake_gphoto(args, port=None, timeout=30, gphoto2_bin=None):
            calls.append(list(args))
            if args[0] == "--capture-image-and-download":
                fn = args[args.index("--filename") + 1].replace(".%C", ".tif")
                is_over = "_over" in fn
                arr = np.clip(true_lin * (8.0 if is_over else 1.0), 1e-5, 1.0)
                tifffile.imwrite(fn, (arr * 65535.0).astype(np.uint16), photometric="rgb")
            return subprocess.CompletedProcess(["gphoto2"] + args, 0, stdout="", stderr="")

        fake_status = dict(
            ok=True, gphoto2_available=True, model="Sony ILCE-7M4", port="usb:001,004",
            shutter_key="shutterspeed", shutter="1/60",
            shutter_choices=["1/250", "1/125", "1/60", "1/30", "1/15", "1/8", "1/4"],
            iso="100", aperture="f/8",
        )
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(camera_tether, "get_camera_status", return_value=fake_status), \
                 patch.object(camera_tether, "_run_gphoto", side_effect=fake_gphoto):
                res = camera_tether.capture_dual_bracket(
                    folder, prefix="Roll01", delta_ev=3.0, settle_sec=0.01, auto_merge=True, align=False
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["base_shutter"], "1/60")
            self.assertEqual(res["over_shutter"], "1/8")
            self.assertTrue(Path(res["merged_path"]).is_file())
            # Verify final call restored original 1/60 shutter speed
            self.assertEqual(calls[-1], ["--set-config-value", "shutterspeed=1/60"])


if __name__ == "__main__":
    unittest.main()
