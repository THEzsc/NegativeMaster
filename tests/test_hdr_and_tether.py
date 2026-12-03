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
            if "--capture-image-and-download" in args:
                pattern = args[args.index("--filename") + 1]
                fn1 = pattern.replace("%n", "1").replace(".%C", ".tif")
                fn2 = pattern.replace("%n", "2").replace(".%C", ".tif")
                tifffile.imwrite(fn1, (np.clip(true_lin, 1e-5, 1.0) * 65535.0).astype(np.uint16), photometric="rgb")
                tifffile.imwrite(fn2, (np.clip(true_lin * 8.0, 1e-5, 1.0) * 65535.0).astype(np.uint16), photometric="rgb")
            return subprocess.CompletedProcess(["gphoto2"] + args, 0, stdout="", stderr="")

        fake_status = dict(
            ok=True, gphoto2_available=True, model="Sony ILCE-7RM3A (PC Control)", port="usb:000,001",
            shutter_key="/main/capturesettings/shutterspeed", shutter="1/60",
            shutter_choices=["1/250", "1/125", "1/60", "1/30", "1/15", "1/8", "1/4"],
            iso="100", aperture="f/8", warnings=[],
        )
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(camera_tether, "get_camera_status", return_value=fake_status), \
                 patch.object(camera_tether, "release_macos_ptp"), \
                 patch.object(camera_tether, "_run_gphoto", side_effect=fake_gphoto):
                res = camera_tether.capture_dual_bracket(
                    folder, prefix="Roll01", delta_ev=3.0, settle_sec=0.01, auto_merge=True, align=False
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["base_shutter"], "1/60")
            self.assertEqual(res["over_shutter"], "1/8")
            self.assertTrue(Path(res["normal_path"]).is_file())
            self.assertTrue(Path(res["over_path"]).is_file())
            self.assertTrue(Path(res["merged_path"]).is_file())
            # Single uninterrupted session that switches to 1/8 and restores 1/60
            self.assertEqual(len(calls), 1)
            self.assertIn("/main/capturesettings/shutterspeed=1/8", calls[0])
            self.assertEqual(calls[0][-3:-1], ["--set-config-value", "/main/capturesettings/shutterspeed=1/60"])

    def test_capture_pro_four_mode_matrix_and_liveview_ettr(self):
        import io
        from PIL import Image
        import pixel_shift

        # 1) Live View histogram, ETTR math & 32x24 stillness fingerprint
        import base64
        buf = io.BytesIO()
        dark_img = np.full((120, 180, 3), 110, dtype=np.uint8)
        Image.fromarray(dark_img).save(buf, format="JPEG")
        an = camera_tether.analyze_liveview_jpeg(buf.getvalue(), target_p98=0.86)
        self.assertEqual(len(an["histogram"]["r"]), 256)
        self.assertGreater(an["metrics"]["ev_offset_to_ettr"], 1.0)
        grid_a = base64.b64decode(an["roi_grid_b64"])
        self.assertEqual(len(grid_a), 32 * 24)

        buf2 = io.BytesIO()
        bright_img = np.full((120, 180, 3), 190, dtype=np.uint8)
        Image.fromarray(bright_img).save(buf2, format="JPEG")
        an2 = camera_tether.analyze_liveview_jpeg(buf2.getvalue(), target_p98=0.86)
        grid_b = base64.b64decode(an2["roi_grid_b64"])
        mean_diff = sum(abs(x - y) for x, y in zip(grid_a, grid_b)) / len(grid_a)
        self.assertGreater(mean_diff, 60.0)

        # 2) Card-only single capture sends card+sdram and trigger-capture without download
        fake_status = dict(
            ok=True, gphoto2_available=True, model="Sony ILCE-7RM3A (PC Control)", port="usb:000,001",
            shutter_key="/main/capturesettings/shutterspeed", shutter="1/60",
            shutter_choices=["1/250", "1/125", "1/60", "1/30", "1/15", "1/8", "1/4"],
            iso="100", iso_choices=["100", "200"], aperture="f/0", exp_program="M",
            capture_target="card+sdram", capture_target_choices=["sdram", "card+sdram"],
            pixel_shift_supported=True, pixel_shift_mode=False, pixel_shift_number=4,
            warnings=[],
        )
        calls = []
        true_lin = _make_high_dr_negative(64, 96)

        def fake_gp(args, port=None, timeout=30, gphoto2_bin=None):
            calls.append(list(args))
            if "--filename" in args:
                pattern = args[args.index("--filename") + 1]
                # Emit 4 frames for pixel shift trigger, or 1 for single
                count = 4 if "_ps" in pattern else 1
                scale = 8.0 if "_over_" in pattern else 1.0
                for k in range(1, count + 1):
                    fn = pattern.replace("%n", str(k)).replace(".%C", ".tif")
                    tifffile.imwrite(fn, (np.clip(true_lin * scale, 1e-5, 1.0) * 65535.0).astype(np.uint16), photometric="rgb")
            return subprocess.CompletedProcess(["gphoto2"] + args, 0, stdout="", stderr="")

        def fake_ps_merge(raw_paths, out_path, engine="jsr", work_dir=None, write_sidecar=True):
            # Write a valid 16-bit LINEAR_RAW DNG so rawpy/decast.load_image decodes it end-to-end
            arr = tifffile.imread(str(raw_paths[0]))
            h_i, w_i = arr.shape[:2]
            mat = (10000, 10000, 0, 10000, 0, 10000, 0, 10000, 10000, 10000, 0, 10000, 0, 10000, 0, 10000, 10000, 10000)
            tags = [
                (271, "s", 0, "SONY", False), (272, "s", 0, "ILCE-7RM3A", False), (274, "H", 1, 1, False),
                (50706, "B", 4, (1, 4, 0, 0), False), (50707, "B", 4, (1, 1, 0, 0), False),
                (50714, "H", 1, 0, False), (50717, "I", 1, 65535, False),
                (50719, "I", 2, (0, 0), False), (50720, "I", 2, (w_i, h_i), False),
                (50721, "2i", 9, mat, False), (50728, "2I", 3, (10000, 10000, 10000, 10000, 10000, 10000), False),
                (50778, "H", 1, 21, False), (50829, "I", 4, (0, 0, h_i, w_i), False),
            ]
            tifffile.imwrite(str(out_path), arr, photometric="LINEAR_RAW", planarconfig="CONTIG", metadata=None, extratags=tags)
            return dict(ok=True, out=str(out_path), engine=engine, engine_label=f"Mock {engine}", width=w_i, height=h_i, input_count=4)

        with tempfile.TemporaryDirectory() as folder:
            with patch.object(camera_tether, "get_camera_status", return_value=fake_status), \
                 patch.object(camera_tether, "release_macos_ptp"), \
                 patch.object(camera_tether, "_run_gphoto", side_effect=fake_gp), \
                 patch.object(pixel_shift, "merge_pixel_shift", side_effect=fake_ps_merge):
                # Mode A: Card-only single shot
                r_card = camera_tether.capture_pro(folder, save_target="card", hdr_enabled=False, pixel_shift_enabled=False)
                self.assertEqual(r_card["mode"], "single_card")
                self.assertIn("/main/settings/capturetarget=card+sdram", calls[-1])
                self.assertIn("/main/other/d239=0", calls[-1])

                # Mode B: Pixel Shift + HDR simultaneously (2x4 frames -> JSR -> 32-bit HDR TIFF)
                r_both = camera_tether.capture_pro(
                    folder, prefix="Ult", save_target="pc",
                    hdr_enabled=True, pixel_shift_enabled=True, pixel_shift_engine="jsr",
                    delta_ev=3.0, settle_sec=0.01, align=False,
                )
                self.assertEqual(r_both["mode"], "pixel_shift_hdr")
                self.assertEqual(len(r_both["raw_paths"]), 8)
                self.assertTrue(Path(r_both["primary_path"]).is_file())
                self.assertIn("/main/settings/capturetarget=sdram", calls[-3])
                self.assertIn("/main/other/d239=1", calls[-3])
                self.assertIn("/main/capturesettings/shutterspeed=1/8", calls[-2])
                self.assertIn("/main/capturesettings/shutterspeed=1/60", calls[-1])

    def test_in_session_card_only_dual_exposure_zero_download(self):
        sess = camera_tether._LiveSession()
        sent = []
        sess._status_cache = dict(
            ok=True, gphoto2_available=True, model="Sony ILCE-7RM3A", port="usb:000,001",
            shutter_key="/main/capturesettings/shutterspeed", shutter="1/125",
            shutter_choices=["1/250", "1/125", "1/60", "1/30", "1/15", "1/8"],
            iso="100", iso_choices=["100"], aperture="f/0", exp_program="M",
            capture_target="card+sdram", capture_target_choices=["sdram", "card+sdram"],
            pixel_shift_supported=True, pixel_shift_mode=False, pixel_shift_number=4,
        )
        with tempfile.TemporaryDirectory() as td:
            with patch.object(sess, "_ensure_unlocked"), \
                 patch.object(sess, "_send_and_wait", side_effect=lambda cmd, timeout=8.0: (sent.append(cmd), ["/> "])[1]):
                r = sess.capture_in_session(
                    td, save_target="card", hdr_enabled=True, hdr_method="sw_2shot", pixel_shift_enabled=False,
                    delta_ev=3.0, settle_sec=0.2, auto_process=False,
                )
        self.assertTrue(r["ok"])
        self.assertEqual(r["mode"], "hdr_card")
        self.assertEqual(r["base_shutter"], "1/125")
        self.assertEqual(r["over_shutter"], "1/15")
        self.assertEqual(r["raw_paths"], [])
        self.assertEqual(sum(1 for c in sent if c == "trigger-capture"), 2)
        self.assertFalse(any("download" in c for c in sent))
        self.assertEqual(sent[-1], "set-config-value /main/capturesettings/shutterspeed=1/125")

    def test_in_session_hw_brk3_card_only_and_three_frame_merge(self):
        sess = camera_tether._LiveSession()
        sent = []
        sess._status_cache = dict(
            ok=True, gphoto2_available=True, model="Sony ILCE-7RM3A", port="usb:000,001",
            shutter_key="/main/capturesettings/shutterspeed", shutter="1/125",
            shutter_choices=["1/250", "1/125", "1/60", "1/30", "1/15", "1/8"],
            iso="100", iso_choices=["100"], aperture="f/0", exp_program="M",
            capture_target="card+sdram", capture_target_choices=["sdram", "card+sdram"],
            capture_mode="Single Shot",
            capture_mode_choices=["Single Shot", "Bracketing C 3.0 Steps 3 Pictures"],
            pixel_shift_supported=True, pixel_shift_mode=False, pixel_shift_number=4,
        )
        with tempfile.TemporaryDirectory() as td:
            with patch.object(sess, "_ensure_unlocked"), \
                 patch.object(camera_tether.time, "sleep") as mock_sleep, \
                 patch.object(sess, "_send_and_wait", side_effect=lambda cmd, timeout=8.0: (sent.append(cmd), ["/> "])[1]):
                r = sess.capture_in_session(
                    td, save_target="card", hdr_enabled=True, hdr_method="hw_brk3", pixel_shift_enabled=False,
                    delta_ev=3.0, settle_sec=0.15, brk_hold_margin=0.36, auto_process=False,
                )
        self.assertTrue(r["ok"])
        self.assertEqual(r["mode"], "hdr_brk3_card")
        self.assertAlmostEqual(r["actual_ev"], 3.0, places=2)
        self.assertEqual(r["raw_paths"], [])
        self.assertIn("set-config-value /main/capturesettings/capturemode=Bracketing C 3.0 Steps 3 Pictures", sent)
        self.assertIn("set-config /main/actions/bulb=1", sent)
        self.assertIn("set-config /main/actions/bulb=0", sent)
        self.assertLess(sent.index("set-config /main/actions/bulb=1"), sent.index("set-config /main/actions/bulb=0"))
        self.assertFalse(any("download" in c for c in sent))
        self.assertFalse(any(c.startswith("wait-event") for c in sent))
        self.assertTrue(mock_sleep.called)

        # Safety: bulb=0 must still be released if an exception happens mid-burst during hold
        sent_err = []
        with tempfile.TemporaryDirectory() as td:
            with patch.object(sess, "_ensure_unlocked"), \
                 patch.object(camera_tether.time, "sleep", side_effect=RuntimeError("simulated mid-burst interruption")), \
                 patch.object(sess, "_send_and_wait", side_effect=lambda cmd, timeout=8.0: (sent_err.append(cmd), ["/> "])[1]):
                with self.assertRaises(RuntimeError):
                    sess.capture_in_session(
                        td, save_target="card", hdr_enabled=True, hdr_method="hw_brk3",
                        delta_ev=3.0, settle_sec=0.15, brk_hold_margin=0.36, auto_process=False,
                    )
        self.assertIn("set-config /main/actions/bulb=0", sent_err)

        # 3-frame simultaneous HDR fusion (-3 / 0 / +3 EV -> 6 EV span, including >50% clipped mid/bright)
        true_lin = _make_high_dr_negative(128, 160)
        with tempfile.TemporaryDirectory() as td:
            p_dark = Path(td) / "brk_1.tif"
            p_mid = Path(td) / "brk_2.tif"
            p_bright = Path(td) / "brk_3.tif"
            out_tif = Path(td) / "brk_hdr.tif"
            tifffile.imwrite(p_dark, (np.clip(true_lin * 0.125, 1e-5, 1.0) * 65535.0).astype(np.uint16), photometric="rgb")
            tifffile.imwrite(p_mid, (np.clip(true_lin, 1e-5, 1.0) * 65535.0).astype(np.uint16), photometric="rgb")
            tifffile.imwrite(p_bright, (np.clip(true_lin * 8.0, 1e-5, 1.0) * 65535.0).astype(np.uint16), photometric="rgb")
            stats = hdr_merge.merge_multi_exposure_files(
                [p_bright, p_dark, p_mid], out_tif, align=False, input_gamma="linear", compress=True, mode="bw"
            )
            self.assertTrue(out_tif.is_file())
            self.assertEqual(stats["input_count"], 3)
            self.assertAlmostEqual(stats["measured_ev"], 6.0, delta=0.25)
            loaded = tifffile.imread(out_tif)
            self.assertEqual(loaded.dtype, np.float32)
            sc_data = gui._xml_to_data(Path(gui.sidecar_path(str(out_tif))).read_text())
            self.assertEqual(sc_data["P"]["input_gamma"], "linear")
            self.assertEqual(sc_data["P"]["mode"], "bw")

        # Equal-exposure noise averaging stack (0 EV delta, no artificial 1.05x bias)
        rng = np.random.default_rng(11)
        eq_a = np.clip(true_lin + rng.normal(0.0, 0.01, true_lin.shape), 1e-5, 1.0).astype(np.float32)
        eq_b = np.clip(true_lin + rng.normal(0.0, 0.01, true_lin.shape), 1e-5, 1.0).astype(np.float32)
        eq_merged, eq_stats = hdr_merge.fuse_linear_stack([eq_a, eq_b], align=False)
        self.assertAlmostEqual(eq_stats["measured_ev"], 0.0, delta=0.05)
        self.assertLess(
            float(np.sqrt(np.mean((eq_merged - true_lin) ** 2))),
            float(np.sqrt(np.mean((eq_a - true_lin) ** 2))) * 0.8,
        )

    def test_fusion_handles_glare_color_negative_and_dark_lowkey_fallback(self):
        # 1) Veiling-glare rejection: +3 EV with local +45% additive glare near seam must not leave step error
        true_lin = _make_high_dr_negative(160, 200)
        dark = np.clip(true_lin * 0.125, 1e-5, 1.0).astype(np.float32)
        mid = np.clip(true_lin, 1e-5, 1.0).astype(np.float32)
        bright = np.clip(true_lin * 8.0, 1e-5, 1.0).astype(np.float32)
        # Inject strong localized veiling glare in bright frame on upper half where mid is already clean (~0.05..0.10)
        h_g = mid.shape[0]
        glare_zone = (mid[..., 1] > 0.05) & (mid[..., 1] < 0.10)
        glare_zone[h_g // 3 :, :] = False
        bright_glare = bright.copy()
        bright_glare[glare_zone] = np.clip(bright_glare[glare_zone] * 1.45, 1e-5, 1.0)
        merged, st = hdr_merge.fuse_linear_stack([dark, mid, bright_glare], align=False)
        self.assertAlmostEqual(st["measured_ev"], 6.0, delta=0.25)
        # In the glare zone, merged must stay close to true_lin * 0.125 (rejecting the +45% glare bump)
        rel_err = float(np.median(np.abs(merged[glare_zone] - dark[glare_zone]) / np.maximum(dark[glare_zone], 1e-4)))
        self.assertLess(rel_err, 0.08)

        # 2) Dark low-key fallback (no pixels in [0.30, 0.80] seam band)
        low_base = np.clip(true_lin * 0.04, 1e-5, 1.0).astype(np.float32)
        low_over = np.clip(true_lin * 0.24, 1e-5, 1.0).astype(np.float32)  # exact 6x = 2.585 EV
        low_merged, low_st = hdr_merge.fuse_linear_stack([low_base, low_over], align=False)
        self.assertAlmostEqual(low_st["measured_ev"], np.log2(6.0), delta=0.15)
        self.assertTrue(np.isfinite(low_merged).all())

        # 3) Micro-vibration sub-pixel alignment (e.g. 4px vertical + 3px horizontal shutter slap)
        rng_s = np.random.default_rng(99)
        h_s, w_s = 256, 256
        yy, xx = np.mgrid[0:h_s, 0:w_s].astype(np.float32)
        # Sharp high-contrast bright hand/circle + rich non-periodic midtone texture (unsaturated in +3 EV)
        circle = (((xx - 128) ** 2 + (yy - 128) ** 2) < 42 ** 2).astype(np.float32)
        tex = rng_s.uniform(0.02, 0.09, (h_s // 4, w_s // 4)).astype(np.float32)
        tex = np.repeat(np.repeat(tex, 4, axis=0), 4, axis=1)
        sharp = np.clip(tex * (1.0 - circle) + 0.55 * circle, 0.015, 0.70)
        sharp_rgb = np.repeat(sharp[..., None], 3, axis=-1).astype(np.float32)
        over_shifted = np.clip(hdr_merge._shift_image(sharp_rgb * 8.0, 4, 3), 1e-5, 1.0)
        al_merged, al_st = hdr_merge.fuse_linear_stack([sharp_rgb, over_shifted], align=True)
        dy_m, dx_m = al_st["align_shifts"][1]
        self.assertAlmostEqual(dy_m, -4.0, delta=0.4)
        self.assertAlmostEqual(dx_m, -3.0, delta=0.4)
        interior_err = float(np.mean(np.abs(al_merged[20:-20, 20:-20] - sharp_rgb[20:-20, 20:-20])))
        self.assertLess(interior_err, 0.012)

        # 4) 6-DOF affine copy-stand flex (translation + micro-rotation across corners!)
        h_a, w_a = 480, 640
        rng_a = np.random.default_rng(123)
        tex_a = rng_a.uniform(0.02, 0.10, (h_a // 4, w_a // 4)).astype(np.float32)
        tex_a = np.repeat(np.repeat(tex_a, 4, axis=0), 4, axis=1)
        yy_a, xx_a = np.mgrid[0:h_a, 0:w_a].astype(np.float32)
        bright_a = (((xx_a - 320) ** 2 + (yy_a - 240) ** 2) < 70 ** 2).astype(np.float32)
        ref_a = np.repeat(np.clip(tex_a * (1.0 - bright_a) + 0.55 * bright_a, 0.015, 0.70)[..., None], 3, axis=-1).astype(np.float32)
        # Apply synthetic forward warp: ~3px shift + 0.25 deg tilt (~2.5px corner difference!)
        theta = np.radians(0.25)
        cos_t, sin_t = float(np.cos(theta)), float(np.sin(theta))
        cx_a, cy_a = w_a * 0.5, h_a * 0.5
        # Inverse coeffs to generate distorted overexposed frame
        inv_coeffs = (
            cos_t, -sin_t, cx_a - cos_t * cx_a + sin_t * cy_a - 3.2,
            sin_t, cos_t, cy_a - sin_t * cx_a - cos_t * cy_a - 2.4,
        )
        over_aff = np.clip(hdr_merge._warp_affine_subpixel(ref_a * 8.0, inv_coeffs), 1e-5, 1.0)
        aff_merged, aff_st = hdr_merge.fuse_linear_stack([ref_a, over_aff], align=True)
        self.assertEqual(aff_st["align_models"][1], "affine")
        aff_err = float(np.mean(np.abs(aff_merged[30:-30, 30:-30] - ref_a[30:-30, 30:-30])))
        self.assertLess(aff_err, 0.010)


if __name__ == "__main__":
    unittest.main()
