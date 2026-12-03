"""Cross-brand USB camera tethering, persistent Live View + Histogram, ETTR auto-metering,
Sony 4-Frame Pixel Shift (JSR v9.8 / Fast CFA), and Dual-Exposure HDR bracketing via gphoto2.

Supports Sony Alpha (PC Remote, incl. ILCE-7RM3A Pixel Shift & Capture Target), Nikon, Canon,
Fujifilm, Panasonic, etc. Keeps persistent gphoto2 --shell sessions for smooth Live View and
instant parameter updates, and executes multi-shot captures in uninterrupted single sessions.
"""

from __future__ import annotations

import base64
from fractions import Fraction
import io
import math
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import tempfile
import threading
import time
import numpy as np
from PIL import Image


def find_gphoto2():
    for candidate in ("/opt/homebrew/bin/gphoto2", "/usr/local/bin/gphoto2", shutil.which("gphoto2")):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def release_macos_ptp():
    """Force-release Apple's PTPCamera / ptpcamerad daemons that lock USB cameras on macOS."""
    for name in ("PTPCamera", "ptpcamerad", "mscamerad-xpc"):
        try:
            subprocess.run(["/usr/bin/killall", "-9", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
        except Exception:
            pass


def _run_gphoto(args, port=None, timeout=30, gphoto2_bin=None):
    exe = gphoto2_bin or find_gphoto2()
    if not exe:
        raise RuntimeError("未检测到 gphoto2。请在终端运行：brew install gphoto2（安装后即可 USB 直控相机拍摄）。")
    cmd = [exe]
    if port:
        cmd.extend(["--port", port])
    cmd.extend(args)
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)


def detect_cameras(release_lock=True):
    """Detect connected USB PTP cameras."""
    exe = find_gphoto2()
    if not exe:
        return dict(
            ok=True,
            gphoto2_available=False,
            gphoto2_path=None,
            cameras=[],
            install_hint="brew install gphoto2",
            message="未安装 gphoto2。在终端运行 brew install gphoto2 后即可直接通过 USB 操控相机。",
        )
    if release_lock:
        release_macos_ptp()
        time.sleep(0.15)
    proc = _run_gphoto(["--auto-detect"], timeout=20, gphoto2_bin=exe)
    cameras = []
    for line in proc.stdout.splitlines():
        m = re.match(r"^\s*(.+?)\s{2,}(usb:\S+|ptpip:\S+)\s*$", line)
        if m:
            cameras.append(dict(model=m.group(1).strip(), port=m.group(2).strip()))
    return dict(
        ok=True,
        gphoto2_available=True,
        gphoto2_path=exe,
        cameras=cameras,
        install_hint="",
        message=f"已检测到 {len(cameras)} 台相机" if cameras else "未检测到 USB 相机。请确认：1) USB 数据线已接好且相机已开机唤醒；2) 索尼机身 USB 连接已设为「电脑遥控 (PC Remote)」。",
    )


def _parse_gphoto_config(output):
    current = None
    choices = []
    for line in output.splitlines():
        if line.startswith("Current:"):
            current = line.split(":", 1)[1].strip()
        elif line.startswith("Choice:"):
            parts = line.split(None, 2)
            if len(parts) >= 3:
                choices.append(parts[2].strip())
    return current, choices


def _parse_multi_gphoto_config(output):
    """Parse concatenated output of multiple --get-config calls from a single gphoto2 session."""
    sections = []
    cur = None
    for line in output.splitlines():
        if line.startswith("Label:"):
            if cur is not None:
                sections.append(cur)
            cur = dict(label=line.split(":", 1)[1].strip(), current=None, choices=[], readonly=False)
        elif cur is not None:
            if line.startswith("Readonly:"):
                cur["readonly"] = line.split(":", 1)[1].strip() == "1"
            elif line.startswith("Current:"):
                cur["current"] = line.split(":", 1)[1].strip()
            elif line.startswith("Choice:"):
                parts = line.split(None, 2)
                if len(parts) >= 3:
                    cur["choices"].append(parts[2].strip())
    if cur is not None:
        sections.append(cur)
    return sections


def parse_shutter_seconds(label):
    """Parse camera shutter string ('1/250', '0.5', '2.5s', '1.3\"', '16/10') to seconds."""
    if not label:
        return None
    s = str(label).strip().lower()
    if s in ("bulb", "auto", "time", "x250"):
        return None
    s = s.replace("sec", "").replace("s", "").replace('"', "").strip()
    try:
        if "/" in s:
            num, den = s.split("/", 1)
            v = float(Fraction(num.strip()) / Fraction(den.strip()))
        else:
            v = float(s)
        return v if 0 < v < 3600 else None
    except Exception:
        return None


def choose_bracket_shutter(choices, base_label, delta_ev):
    """Select the supported shutter speed closest to base_seconds * 2^delta_ev."""
    base_sec = parse_shutter_seconds(base_label)
    if base_sec is None:
        raise ValueError(f"当前快门「{base_label}」不是固定数值（请将相机切到 M 手动档，避免 Auto/Bulb）。")
    target = base_sec * (2.0 ** float(delta_ev))
    best_label = None
    best_sec = None
    best_err = float("inf")
    for ch in choices:
        sec = parse_shutter_seconds(ch)
        if sec is None:
            continue
        err = abs(math.log2(sec / target))
        if err < best_err:
            best_err = err
            best_label = ch
            best_sec = sec
    if best_label is None:
        raise ValueError("相机未返回可用快门档位列表。")
    actual_ev = math.log2(best_sec / base_sec)
    return best_label, round(actual_ev, 2)


def hw_brk3_label(ev: float) -> tuple[str, float]:
    """Map requested delta_ev to Sony's hardware Continuous Bracketing 3-shot drive mode."""
    if ev >= 2.5:
        return "Bracketing C 3.0 Steps 3 Pictures", 3.0
    if ev >= 1.5:
        return "Bracketing C 2.0 Steps 3 Pictures", 2.0
    if ev >= 0.85:
        return "Bracketing C 1.0 Steps 3 Pictures", 1.0
    return "Bracketing C 0.7 Steps 3 Pictures", 0.7


def analyze_liveview_jpeg(jpeg_bytes: bytes, target_p98: float = 0.86) -> dict:
    """Decode Live View JPEG -> 256-bin RGB histogram + ETTR exposure metrics (~1.5ms via O(256) CDF)."""
    im = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
    w, h = im.size
    arr = np.asarray(im, dtype=np.uint8)
    # 2x2 stride subsample keeps ~174K pixels for 1024x680 (identical histogram, 4x faster)
    sub = arr[::2, ::2] if (w >= 480 and h >= 320) else arr

    # 256-bin normalized RGB histogram (matches Swift HistogramView schema)
    hist = {}
    for ch_idx, ch_name in enumerate(("r", "g", "b")):
        counts = np.bincount(sub[..., ch_idx].ravel(), minlength=256).astype(np.float32)
        peak = float(counts.max()) if counts.size else 1.0
        if peak > 0:
            counts /= peak
        hist[ch_name] = [round(float(v), 4) for v in counts]

    # Measure ETTR on center 80% region to ignore black film-holder borders using O(256) CDF lookup
    sh, sw = sub.shape[:2]
    y0, y1 = int(sh * 0.10), max(int(sh * 0.90), int(sh * 0.10) + 1)
    x0, x1 = int(sw * 0.10), max(int(sw * 0.90), int(sw * 0.10) + 1)
    roi = sub[y0:y1, x0:x1]
    peak_u8 = np.maximum(np.maximum(roi[..., 0], roi[..., 1]), roi[..., 2])
    lum_u8 = (
        (roi[..., 0].astype(np.uint16) * 77 + roi[..., 1].astype(np.uint16) * 150 + roi[..., 2].astype(np.uint16) * 29)
        >> 8
    ).astype(np.uint8)

    lum_cdf = np.cumsum(np.bincount(lum_u8.ravel(), minlength=256))
    peak_cdf = np.cumsum(np.bincount(peak_u8.ravel(), minlength=256))
    total = max(int(peak_cdf[-1]), 1)
    p50 = float(np.searchsorted(lum_cdf, total * 0.50)) / 255.0
    p98 = float(np.searchsorted(peak_cdf, total * 0.98)) / 255.0
    p995 = float(np.searchsorted(peak_cdf, total * 0.995)) / 255.0
    clip_hi = float(total - int(peak_cdf[251])) * (100.0 / total)
    clip_lo = float(int(lum_cdf[4])) * (100.0 / total)

    # Box-averaged 32x24 grayscale fingerprint of center 80% ROI (<0.1ms) for stillness/motion detection
    roi_grid_bytes = Image.fromarray(lum_u8).resize((32, 24), Image.Resampling.BOX).tobytes()
    roi_grid_b64 = base64.b64encode(roi_grid_bytes).decode("ascii")

    # Estimate EV shift needed so p98 lands at target_p98 (~0.86 sRGB ≈ 0.71 linear ETTR)
    if p98 >= 0.985:
        ev_offset = -1.3 if clip_hi > 5.0 else -0.7
    elif p98 <= 0.05:
        ev_offset = +2.5
    else:
        cur_lin = max(p98 ** 2.2, 1e-4)
        tgt_lin = max(float(target_p98) ** 2.2, 1e-4)
        ev_offset = float(np.clip(math.log2(tgt_lin / cur_lin), -4.0, 4.0))

    return dict(
        width=w,
        height=h,
        histogram=hist,
        roi_grid_b64=roi_grid_b64,
        metrics=dict(
            p50=round(p50, 3),
            p98=round(p98, 3),
            p995=round(p995, 3),
            clip_hi_pct=round(clip_hi, 2),
            clip_lo_pct=round(clip_lo, 2),
            ev_offset_to_ettr=round(ev_offset, 2),
        ),
    )


class _LiveSession:
    """Thread-safe persistent gphoto2 --shell session for zero-reconnect Live View,
    instant settings, and fast in-session single / dual-exposure / pixel-shift capture."""

    def __init__(self):
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._tmp_dir: tempfile.TemporaryDirectory | None = None
        self._port: str | None = None
        self._model: str = ""
        self._status_cache: dict | None = None

    @property
    def is_open(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _close_unlocked(self):
        if self._proc is not None:
            try:
                if self._proc.poll() is None and self._proc.stdin:
                    self._proc.stdin.write(b"quit\n")
                    self._proc.stdin.flush()
                    self._proc.wait(timeout=2.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        if self._tmp_dir is not None:
            try:
                self._tmp_dir.cleanup()
            except Exception:
                pass
            self._tmp_dir = None
        self._port = None
        self._status_cache = None

    def close(self):
        with self._lock:
            self._close_unlocked()

    def _read_until_prompt(self, timeout=8.0, abort_on_error=False):
        """Read from gphoto2 --shell until the real interactive prompt `gphoto2: {...} /> `
        appears at the end of the stream (never falsely matching readline's echoed command lines)."""
        assert self._proc is not None and self._proc.stdout is not None
        fd = self._proc.stdout.fileno()
        buf = b""
        lines = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                break
            wait = max(0.01, min(0.15, deadline - time.monotonic()))
            r, _, _ = select.select([fd], [], [], wait)
            if not r:
                continue
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                raw_line, buf = buf.split(b"\n", 1)
                text = raw_line.decode("utf-8", errors="replace")
                lines.append(text)
                if abort_on_error and "*** Error" in text:
                    return lines, True
            tail = buf.decode("utf-8", errors="replace")
            if tail.endswith("/> ") and "gphoto2:" in tail:
                lines.append(tail)
                return lines, True
        if buf:
            lines.append(buf.decode("utf-8", errors="replace"))
        return lines, False

    def _ensure_unlocked(self, port=None):
        if self._proc is not None and self._proc.poll() is None:
            if not port or port == self._port:
                return
            self._close_unlocked()
        exe = find_gphoto2()
        if not exe:
            raise RuntimeError("未检测到 gphoto2，请先运行 brew install gphoto2。")
        release_macos_ptp()
        time.sleep(0.10)
        self._tmp_dir = tempfile.TemporaryDirectory(prefix="nm-liveview-")
        cmd = [exe]
        if port:
            cmd.extend(["--port", port])
        # Never pass --filename with %C here (breaks capture-preview because 'capture_preview' has no suffix).
        # Instead pass --force-overwrite and move each downloaded RAW out immediately after FILEADDED!
        cmd.extend(["--force-overwrite", "--shell"])
        env = dict(os.environ)
        env["LC_ALL"] = "C"
        env["TERM"] = "dumb"
        env["COLUMNS"] = "512"
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=self._tmp_dir.name,
            env=env,
            bufsize=0,
        )
        self._port = port
        lines, ok = self._read_until_prompt(timeout=10.0, abort_on_error=True)
        joined = "\n".join(lines)
        if not ok or "*** Error" in joined or self._proc.poll() is not None:
            self._close_unlocked()
            raise RuntimeError("无法建立相机实时会话，请确认相机已开机且处于「电脑遥控 (PC Remote)」模式。")
        self._send_and_wait("wait-event 1s", timeout=5.0)

    def _send_and_wait(self, cmd: str, timeout: float = 8.0) -> list[str]:
        assert self._proc is not None and self._proc.stdin is not None
        self._proc.stdin.write((cmd + "\n").encode("utf-8"))
        self._proc.stdin.flush()
        lines, ok = self._read_until_prompt(timeout=timeout, abort_on_error=False)
        if not ok:
            raise TimeoutError(f"相机指令超时：{cmd}")
        return lines

    def _query_status_unlocked(self, port=None, model="", jsr_info=None) -> dict:
        self._ensure_unlocked(port=port)
        keys = [
            "/main/capturesettings/shutterspeed",
            "/main/imgsettings/iso",
            "/main/capturesettings/f-number",
            "/main/capturesettings/expprogram",
            "/main/capturesettings/capturemode",
            "/main/settings/capturetarget",
            "/main/other/d239",
            "/main/other/d23a",
            "/main/status/cameramodel",
        ]
        all_lines = []
        for k in keys:
            all_lines.extend(self._send_and_wait(f"get-config {k}", timeout=6.0))
        sections = _parse_multi_gphoto_config("\n".join(all_lines))

        shutter_key = None
        shutter_cur = None
        shutter_choices = []
        iso_key = None
        iso_cur = None
        iso_choices = []
        ap_cur = None
        exp_program = None
        capture_mode = None
        capture_mode_choices = []
        capture_target = None
        capture_target_choices = []
        ps_supported = False
        ps_mode = False
        ps_number = 4
        cam_model = model or self._model

        for sec in sections:
            lbl = sec["label"].lower()
            if "shutter" in lbl and shutter_cur is None:
                shutter_key = "/main/capturesettings/shutterspeed"
                shutter_cur = sec["current"]
                shutter_choices = sec["choices"]
            elif "iso" in lbl and iso_cur is None:
                iso_key = "/main/imgsettings/iso"
                iso_cur = sec["current"]
                iso_choices = sec["choices"]
            elif ("f-number" in lbl or "aperture" in lbl) and ap_cur is None:
                ap_cur = sec["current"]
            elif "exposure program" in lbl and exp_program is None:
                exp_program = sec["current"]
            elif "still capture mode" in lbl and capture_mode is None:
                capture_mode = sec["current"]
                capture_mode_choices = sec["choices"]
            elif "capture target" in lbl and capture_target is None:
                capture_target = sec["current"]
                capture_target_choices = sec["choices"]
            elif "pixel shift shooting mode" in lbl:
                ps_supported = True
                ps_mode = str(sec["current"]).strip() == "1"
            elif "pixel shift shooting number" in lbl:
                try:
                    ps_number = int(str(sec["current"]).strip())
                except Exception:
                    pass
            elif "camera model" in lbl and sec["current"] and not cam_model:
                cam_model = sec["current"]

        if cam_model:
            self._model = cam_model
        clean_isos = [ch.strip() for ch in iso_choices if ch.strip().lower() == "auto iso" or ch.strip().isdigit()]
        warnings = []
        if iso_cur and "auto" in iso_cur.lower():
            warnings.append("相机当前为 Auto ISO，建议点「自动测光设参」或手动固定为 ISO 100。")
        if exp_program and exp_program.strip().upper() not in ("M", "MANUAL"):
            warnings.append(f"相机当前为 {exp_program} 档，建议切到 M 手动档以锁定快门与光圈。")

        st = dict(
            ok=True,
            gphoto2_available=True,
            model=cam_model or "USB Camera",
            port=self._port or port or "",
            shutter_key=shutter_key or "/main/capturesettings/shutterspeed",
            shutter=shutter_cur,
            shutter_choices=[c for c in shutter_choices if parse_shutter_seconds(c) is not None],
            iso_key=iso_key or "/main/imgsettings/iso",
            iso=iso_cur,
            iso_choices=clean_isos,
            aperture=ap_cur,
            exp_program=exp_program,
            capture_mode=capture_mode,
            capture_mode_choices=capture_mode_choices,
            capture_target=capture_target,
            capture_target_choices=capture_target_choices,
            pixel_shift_supported=ps_supported,
            pixel_shift_mode=ps_mode,
            pixel_shift_number=ps_number,
            jsr=jsr_info,
            warnings=warnings,
        )
        self._status_cache = st
        return st

    def get_status(self, port=None, model="", jsr_info=None) -> dict:
        with self._lock:
            try:
                return self._query_status_unlocked(port=port, model=model, jsr_info=jsr_info)
            except Exception as exc:
                self._close_unlocked()
                return dict(ok=False, error=str(exc), gphoto2_available=True, jsr=jsr_info)

    def grab_preview(self, port=None) -> dict:
        with self._lock:
            try:
                self._ensure_unlocked(port=port)
                assert self._tmp_dir is not None
                for old in Path(self._tmp_dir.name).glob("*.jpg"):
                    old.unlink(missing_ok=True)
                lines = self._send_and_wait("capture-preview", timeout=6.0)
                saved = None
                for ln in lines:
                    if "Saving file as " in ln:
                        saved = ln.split("Saving file as ", 1)[1].strip()
                        break
                fp = Path(self._tmp_dir.name) / (saved or "capture_preview.jpg")
                if not fp.is_file():
                    jpgs = sorted(Path(self._tmp_dir.name).glob("*.jpg"))
                    fp = jpgs[0] if jpgs else fp
                if not fp.is_file():
                    err_lines = [l for l in lines if "Error" in l or "***" in l]
                    raise RuntimeError("; ".join(err_lines) or "未能获取相机实时预览画面")
                raw_bytes = fp.read_bytes()
                fp.unlink(missing_ok=True)
                analysis = analyze_liveview_jpeg(raw_bytes)
                return dict(
                    ok=True,
                    jpeg_b64=base64.b64encode(raw_bytes).decode("ascii"),
                    width=analysis["width"],
                    height=analysis["height"],
                    histogram=analysis["histogram"],
                    roi_grid_b64=analysis["roi_grid_b64"],
                    metrics=analysis["metrics"],
                )
            except Exception as exc:
                self._close_unlocked()
                return dict(ok=False, error=str(exc))

    def _verify_capture_target_unlocked(self, desired: str) -> tuple[str | None, str | None]:
        """Read back /main/settings/capturetarget after writing so we never lie about camera state.
        If set-config-value didn't stick, retry with set-config-index using cached choices."""
        def _read_cur():
            lines = self._send_and_wait("get-config /main/settings/capturetarget", timeout=6.0)
            cur, choices = _parse_gphoto_config("\n".join(lines))
            if self._status_cache is not None:
                if cur is not None:
                    self._status_cache["capture_target"] = cur
                if choices:
                    self._status_cache["capture_target_choices"] = choices
            return cur, choices

        cur, choices = _read_cur()
        if cur != desired and desired in choices:
            idx = choices.index(desired)
            self._send_and_wait(f"set-config-index /main/settings/capturetarget={idx}", timeout=6.0)
            time.sleep(0.15)
            cur, _ = _read_cur()

        warning = None
        if cur is not None and cur != desired:
            if desired == "sdram" and "card" in cur.lower():
                warning = (
                    "相机未通过 USB 切换到「仅电脑」（当前仍为卡+电脑）。"
                    "请在索尼机身菜单【设置 → 电脑遥控设置 → 静止图像保存目的地】手动设为「仅电脑」即可不再写卡。"
                )
            elif desired == "card+sdram" and cur.lower() == "sdram":
                warning = (
                    "相机当前锁定为「仅电脑」（未写卡）。"
                    "如需写卡，请在机身菜单【设置 → 电脑遥控设置 → 静止图像保存目的地】设为「PC+相机」。"
                )
        return cur, warning

    def set_configs(self, pairs: list[tuple[str, str]], port=None, settle_ms: int = 120) -> dict:
        with self._lock:
            try:
                self._ensure_unlocked(port=port)
                desired_target = None
                for key, val in pairs:
                    lines = self._send_and_wait(f"set-config-value {key}={val}", timeout=6.0)
                    joined = "\n".join(lines)
                    if "*** Error" in joined:
                        raise RuntimeError(f"设置 {key}={val} 失败：{joined.strip()}")
                    if key.endswith("capturetarget"):
                        desired_target = val
                    if self._status_cache is not None:
                        if key.endswith("shutterspeed"):
                            self._status_cache["shutter"] = val
                        elif key.endswith("iso"):
                            self._status_cache["iso"] = val
                        elif key.endswith("capturetarget"):
                            self._status_cache["capture_target"] = val
                        elif key.endswith("capturemode"):
                            self._status_cache["capture_mode"] = val
                        elif key.endswith("d239"):
                            self._status_cache["pixel_shift_mode"] = (str(val) == "1")
                    # Brief beat after toggling Pixel Shift so Sony unlocks/locks drive mode table
                    if key.endswith("d239") and len(pairs) > 1:
                        time.sleep(0.25)
                if settle_ms > 0:
                    time.sleep(float(settle_ms) / 1000.0)
                actual_target = None
                warning = None
                if desired_target is not None:
                    actual_target, warning = self._verify_capture_target_unlocked(desired_target)
                return dict(ok=True, actual_capture_target=actual_target, warning=warning)
            except Exception as exc:
                self._close_unlocked()
                return dict(ok=False, error=str(exc))

    def capture_in_session(
        self,
        output_dir,
        prefix="Scan",
        save_target="card",
        hdr_enabled=False,
        hdr_method="hw_brk3",
        pixel_shift_enabled=False,
        pixel_shift_engine="jsr",
        jsr_work_dir=None,
        base_shutter=None,
        iso=None,
        delta_ev=3.0,
        settle_sec=0.15,
        brk_hold_margin=0.36,
        auto_process=False,
        align=True,
        port=None,
    ) -> dict:
        """Zero-reconnect capture directly inside the open gphoto2 --shell session!
        Supports:
          - Sony hardware continuous 3-shot bracketing (BRK C 3.0/2.0/1.0 EV: hold shutter -> 3 shots in ~0.55s!)
          - Software 2-shot bracketing (0 / +ΔEV, compatible with Pixel Shift)
          - True zero-download Card-Only mode and PC / Card+PC modes
        """
        import pixel_shift as ps_mod
        t_start = time.perf_counter()
        st_mode = str(save_target or "card").strip().lower()
        if st_mode not in ("pc", "both", "card"):
            st_mode = "card"
        use_hw_brk3 = bool(hdr_enabled and not pixel_shift_enabled and str(hdr_method or "hw_brk3").strip().lower() == "hw_brk3")
        card_only_fast = (st_mode == "card") and (not auto_process)
        folder = Path(output_dir).expanduser().resolve()
        if not card_only_fast:
            folder.mkdir(parents=True, exist_ok=True)

        target_warning = None
        with self._lock:
            self._ensure_unlocked(port=port)
            if self._status_cache is None:
                self._query_status_unlocked(port=port, jsr_info=ps_mod.jsr_status(jsr_work_dir))
            status = dict(self._status_cache)
            target_choices = status.get("capture_target_choices") or []
            if st_mode == "pc":
                gphoto_target = "sdram"
            elif st_mode == "card" and "card" in target_choices:
                gphoto_target = "card"
            else:
                gphoto_target = "card+sdram"
            shutter_key = status.get("shutter_key") or "/main/capturesettings/shutterspeed"
            orig_shutter = base_shutter or status.get("shutter")
            settle_s = max(0.08, float(settle_sec))
            hold_margin_s = max(0.18, min(1.50, float(brk_hold_margin)))

            if pixel_shift_enabled and not status.get("pixel_shift_supported"):
                raise RuntimeError("当前相机未上报像素转换多重拍摄（Pixel Shift）控制接口。")
            if hdr_enabled and not use_hw_brk3:
                if not orig_shutter or not status.get("shutter_choices"):
                    raise RuntimeError("开启软件双曝光需要固定快门，请将相机切到 M 手动档。")
                over_shutter, actual_ev = choose_bracket_shutter(status["shutter_choices"], orig_shutter, delta_ev)
            else:
                over_shutter, actual_ev = None, 0.0

            def _set_if_diff(key: str, val: str, cur_val=None):
                if cur_val is not None and str(cur_val) == str(val):
                    return False
                lines = self._send_and_wait(f"set-config-value {key}={val}", timeout=6.0)
                joined = "\n".join(lines)
                if "*** Error" in joined:
                    raise RuntimeError(f"设置 {key}={val} 失败：{joined.strip()}")
                if self._status_cache is not None:
                    if key.endswith("shutterspeed"):
                        self._status_cache["shutter"] = val
                    elif key.endswith("iso"):
                        self._status_cache["iso"] = val
                    elif key.endswith("capturetarget"):
                        self._status_cache["capture_target"] = val
                    elif key.endswith("capturemode"):
                        self._status_cache["capture_mode"] = val
                    elif key.endswith("d239"):
                        self._status_cache["pixel_shift_mode"] = (str(val) == "1")
                return True

            # Only write camera configs that actually changed (0ms if already pre-armed!)
            changed = False
            if target_choices:
                if _set_if_diff("/main/settings/capturetarget", gphoto_target, status.get("capture_target")):
                    changed = True
                    time.sleep(0.12)
                    _, target_warning = self._verify_capture_target_unlocked(gphoto_target)
            if iso and iso != status.get("iso"):
                changed |= _set_if_diff("/main/imgsettings/iso", str(iso), status.get("iso"))
            if status.get("pixel_shift_supported"):
                want_ps = "1" if pixel_shift_enabled else "0"
                cur_ps = "1" if status.get("pixel_shift_mode") else "0"
                if _set_if_diff("/main/other/d239", want_ps, cur_ps):
                    changed = True
                    # Give Sony firmware a brief beat to unlock/lock drive mode choices when toggling Pixel Shift
                    time.sleep(0.28)
                if pixel_shift_enabled:
                    _set_if_diff("/main/other/d23a", "4")
                    _set_if_diff("/main/other/d23b", "0")
            # Configure Sony Drive Mode: hardware BRK C 3-shot vs Single Shot
            brk_label, brk_step = hw_brk3_label(float(delta_ev))
            if use_hw_brk3:
                changed |= _set_if_diff("/main/capturesettings/capturemode", brk_label, status.get("capture_mode"))
            elif status.get("capture_mode") and "bracketing" in str(status.get("capture_mode")).lower():
                changed |= _set_if_diff("/main/capturesettings/capturemode", "Single Shot", status.get("capture_mode"))

            if orig_shutter:
                changed |= _set_if_diff(shutter_key, orig_shutter, status.get("shutter"))
            if changed:
                time.sleep(settle_s)

            def _download_expected_raws(expected: int, dst_prefix: str, per_file_timeout: float) -> list[Path]:
                """Pull exactly `expected` RAW files via event-driven FILEADDED, moving each file
                out of tmp immediately so Sony's reused `capt0000.arw` never collides across frames."""
                import decast
                assert self._tmp_dir is not None
                tmp = Path(self._tmp_dir.name)
                collected: list[Path] = []
                max_events = max(expected * 2, expected + 2)
                for _ in range(max_events):
                    # Harvest any files already dropped into tmp
                    for p in sorted([f for f in tmp.iterdir() if f.is_file()], key=lambda x: (x.stat().st_mtime, x.name)):
                        if p.suffix.lower() in decast.RAW_EXTS:
                            dst = folder / f"{dst_prefix}{len(collected) + 1}{p.suffix}"
                            shutil.move(str(p), str(dst))
                            collected.append(dst)
                            if len(collected) >= expected:
                                break
                        else:
                            p.unlink(missing_ok=True)
                    if len(collected) >= expected:
                        break
                    try:
                        self._send_and_wait("wait-event-and-download FILEADDED", timeout=per_file_timeout)
                    except TimeoutError:
                        break
                # Final harvest pass after last FILEADDED
                for p in sorted([f for f in tmp.iterdir() if f.is_file()], key=lambda x: (x.stat().st_mtime, x.name)):
                    if len(collected) < expected and p.suffix.lower() in decast.RAW_EXTS:
                        dst = folder / f"{dst_prefix}{len(collected) + 1}{p.suffix}"
                        shutil.move(str(p), str(dst))
                        collected.append(dst)
                    else:
                        p.unlink(missing_ok=True)
                return collected

            def _trigger_hw_brk3(download: bool, burst_stem: str = "") -> list[Path]:
                """Hold Sony shutter via /main/actions/bulb=1 with precise Python timing (zero USB polling
                overhead during the burst) so BRK C fires all 3 shots at full 8-10fps speed, then ALWAYS
                release /main/actions/bulb=0 in finally."""
                s0 = parse_shutter_seconds(orig_shutter) or 0.05
                total_exp = s0 + s0 / (2.0 ** brk_step) + s0 * (2.0 ** brk_step)
                hold_sec = max(0.32, total_exp + hold_margin_s)
                if download:
                    assert self._tmp_dir is not None
                    tmp = Path(self._tmp_dir.name)
                    for old in tmp.iterdir():
                        if old.is_file():
                            old.unlink(missing_ok=True)
                held = False
                try:
                    lines = self._send_and_wait("set-config /main/actions/bulb=1", timeout=8.0)
                    if "*** Error" in "\n".join(lines):
                        raise RuntimeError("按住连拍快门失败：" + "\n".join(lines[-5:]))
                    held = True
                    time.sleep(hold_sec)
                finally:
                    if held:
                        try:
                            self._send_and_wait("set-config /main/actions/bulb=0", timeout=8.0)
                        except Exception:
                            self._close_unlocked()
                if not download:
                    return []
                out_list = _download_expected_raws(3, f"{burst_stem}_brk", per_file_timeout=max(12.0, total_exp + 10.0))
                if len(out_list) < 3:
                    raise RuntimeError(f"机身 3 张连续包围仅收到 {len(out_list)}/3 张 RAW，请确认机身未处于像素位移模式且 USB 传输正常。")
                return out_list

            def _trigger_card_shot(shutter_label: str | None, ps4: bool = False):
                s_sec = parse_shutter_seconds(shutter_label) or 0.05
                lines = self._send_and_wait("trigger-capture", timeout=15.0)
                if "*** Error" in "\n".join(lines):
                    raise RuntimeError("快门触发失败：" + "\n".join(lines[-5:]))
                if ps4:
                    wait_s = max(2.8, 4 * (s_sec + 0.72) + 0.8)
                    time.sleep(wait_s)
                else:
                    time.sleep(max(0.16, s_sec + 0.14))

            def _capture_download_one(dst_stem: str) -> Path:
                assert self._tmp_dir is not None
                tmp = Path(self._tmp_dir.name)
                # Clear stale temp files so gphoto2 shell never prompts for overwrite
                for old in tmp.iterdir():
                    if old.is_file():
                        old.unlink(missing_ok=True)
                lines = self._send_and_wait("capture-image-and-download", timeout=45.0)
                if "*** Error" in "\n".join(lines):
                    raise RuntimeError("拍摄下载失败：" + "\n".join(lines[-5:]))
                import decast
                got = [p for p in tmp.iterdir() if p.is_file()]
                raws = [p for p in got if p.suffix.lower() in decast.RAW_EXTS]
                chosen = sorted(raws or got)[0] if got else None
                if chosen is None:
                    raise RuntimeError("拍摄完成但未收到下载文件，请确认相机 PC 遥控存储设置。")
                dst = folder / f"{dst_stem}{chosen.suffix}"
                shutil.move(str(chosen), str(dst))
                return dst

            def _capture_download_ps4(burst_stem: str, shutter_label: str | None) -> list[Path]:
                assert self._tmp_dir is not None
                tmp = Path(self._tmp_dir.name)
                for old in tmp.iterdir():
                    if old.is_file():
                        old.unlink(missing_ok=True)
                s_sec = parse_shutter_seconds(shutter_label) or 0.1
                lines = self._send_and_wait("trigger-capture", timeout=15.0)
                if "*** Error" in "\n".join(lines):
                    raise RuntimeError("四帧像素位移触发失败：" + "\n".join(lines[-5:]))
                out_list = _download_expected_raws(4, f"{burst_stem}_", per_file_timeout=max(14.0, s_sec + 12.0))
                if len(out_list) < 4:
                    raise RuntimeError(f"四帧像素位移仅收到 {len(out_list)}/4 张 RAW。")
                return out_list

            # ---- FAST ZERO-DOWNLOAD CARD-ONLY PATH ----
            if card_only_fast:
                try:
                    if not hdr_enabled and not pixel_shift_enabled:
                        _trigger_card_shot(orig_shutter, ps4=False)
                        elapsed = time.perf_counter() - t_start
                        return dict(
                            ok=True, mode="single_card", model=status["model"], save_target="card",
                            base_shutter=orig_shutter, primary_path=None, raw_paths=[], elapsed_sec=round(elapsed, 2),
                            message=f"已直写卡（单张 {orig_shutter} · {elapsed:.1f}s）",
                        )
                    elif hdr_enabled and not pixel_shift_enabled:
                        if use_hw_brk3:
                            _trigger_hw_brk3(download=False)
                            elapsed = time.perf_counter() - t_start
                            return dict(
                                ok=True, mode="hdr_brk3_card", model=status["model"], save_target="card",
                                base_shutter=orig_shutter, actual_ev=brk_step,
                                primary_path=None, raw_paths=[], elapsed_sec=round(elapsed, 2),
                                message=f"已直写卡：机身 3 张连续包围 ±{brk_step:.1f} EV（基准 {orig_shutter} · {elapsed:.1f}s）",
                            )
                        _trigger_card_shot(orig_shutter, ps4=False)
                        _set_if_diff(shutter_key, over_shutter)
                        time.sleep(settle_s)
                        _trigger_card_shot(over_shutter, ps4=False)
                        _set_if_diff(shutter_key, orig_shutter)
                        elapsed = time.perf_counter() - t_start
                        return dict(
                            ok=True, mode="hdr_card", model=status["model"], save_target="card",
                            base_shutter=orig_shutter, over_shutter=over_shutter, actual_ev=actual_ev,
                            primary_path=None, raw_paths=[], elapsed_sec=round(elapsed, 2),
                            message=f"已直写卡：双曝光 {orig_shutter} & {over_shutter}（+{actual_ev} EV · {elapsed:.1f}s）",
                        )
                    elif pixel_shift_enabled and not hdr_enabled:
                        _trigger_card_shot(orig_shutter, ps4=True)
                        elapsed = time.perf_counter() - t_start
                        return dict(
                            ok=True, mode="pixel_shift_card", model=status["model"], save_target="card",
                            base_shutter=orig_shutter, primary_path=None, raw_paths=[], elapsed_sec=round(elapsed, 2),
                            message=f"已直写卡：4 帧像素位移（{orig_shutter} · {elapsed:.1f}s）",
                        )
                    else:
                        _trigger_card_shot(orig_shutter, ps4=True)
                        _set_if_diff(shutter_key, over_shutter)
                        time.sleep(settle_s)
                        _trigger_card_shot(over_shutter, ps4=True)
                        _set_if_diff(shutter_key, orig_shutter)
                        elapsed = time.perf_counter() - t_start
                        return dict(
                            ok=True, mode="pixel_shift_hdr_card", model=status["model"], save_target="card",
                            base_shutter=orig_shutter, over_shutter=over_shutter, actual_ev=actual_ev,
                            primary_path=None, raw_paths=[], elapsed_sec=round(elapsed, 2),
                            message=f"已直写卡：2×4 帧像素位移 + 双曝光 {orig_shutter} & {over_shutter}（{elapsed:.1f}s）",
                        )
                except Exception:
                    if hdr_enabled and orig_shutter:
                        try:
                            _set_if_diff(shutter_key, orig_shutter)
                        except Exception:
                            self._close_unlocked()
                    raise

            # ---- PC / CARD+PC DOWNLOAD PATH (IN-SESSION, ZERO RECONNECT) ----
            idx = _next_frame_index(folder, prefix)
            tag = f"{prefix}_{idx:03d}"
            raw_paths_out: list[Path] = []
            normal_files: list[Path] = []
            over_files: list[Path] = []
            try:
                if not hdr_enabled and not pixel_shift_enabled:
                    f1 = _capture_download_one(tag)
                    raw_paths_out = [f1]
                elif hdr_enabled and not pixel_shift_enabled:
                    if use_hw_brk3:
                        raw_paths_out = _trigger_hw_brk3(download=True, burst_stem=tag)
                        normal_files = list(raw_paths_out)
                    else:
                        f1 = _capture_download_one(f"{tag}_normal")
                        _set_if_diff(shutter_key, over_shutter)
                        time.sleep(settle_s)
                        f2 = _capture_download_one(f"{tag}_over")
                        _set_if_diff(shutter_key, orig_shutter)
                        normal_files = [f1]
                        over_files = [f2]
                        raw_paths_out = [f1, f2]
                elif pixel_shift_enabled and not hdr_enabled:
                    normal_files = _capture_download_ps4(f"{tag}_ps", orig_shutter)
                    raw_paths_out = list(normal_files)
                else:
                    normal_files = _capture_download_ps4(f"{tag}_normal_ps", orig_shutter)
                    _set_if_diff(shutter_key, over_shutter)
                    time.sleep(settle_s)
                    over_files = _capture_download_ps4(f"{tag}_over_ps", over_shutter)
                    _set_if_diff(shutter_key, orig_shutter)
                    raw_paths_out = normal_files + over_files
            except Exception:
                if hdr_enabled and orig_shutter:
                    try:
                        _set_if_diff(shutter_key, orig_shutter)
                    except Exception:
                        self._close_unlocked()
                raise

        # Released USB lock! Camera is immediately ready for Live View or next shot.
        shoot_sec = time.perf_counter() - t_start

        if not hdr_enabled and not pixel_shift_enabled:
            f1 = raw_paths_out[0]
            return dict(
                ok=True, mode="single", model=status["model"], save_target=st_mode,
                base_shutter=orig_shutter, primary_path=str(f1), raw_paths=[str(f1)],
                elapsed_sec=round(shoot_sec, 2),
                message=f"拍摄完成：{f1.name}（{shoot_sec:.1f}s）",
            )

        # If caller disabled immediate post-processing (or handles it asynchronously in background), return NOW!
        if not auto_process:
            mode_tag = (
                "pixel_shift_hdr" if (hdr_enabled and pixel_shift_enabled)
                else ("hdr_brk3" if use_hw_brk3 else ("hdr" if hdr_enabled else "pixel_shift"))
            )
            return dict(
                ok=True,
                mode=mode_tag,
                model=status["model"],
                save_target=st_mode,
                base_shutter=orig_shutter,
                over_shutter=over_shutter,
                actual_ev=brk_step if use_hw_brk3 else actual_ev,
                normal_paths=[str(p) for p in normal_files],
                over_paths=[str(p) for p in over_files],
                primary_path=str(raw_paths_out[0]),
                raw_paths=[str(p) for p in raw_paths_out],
                tag=tag,
                output_dir=str(folder),
                elapsed_sec=round(shoot_sec, 2),
                post_processed=False,
                message=f"已拍完 {len(raw_paths_out)} 张 RAW（{shoot_sec:.1f}s，未阻塞后处理）",
            )

        # Synchronous post-processing when auto_process=True
        if hdr_enabled and not pixel_shift_enabled:
            import hdr_merge
            merged_out = folder / f"{tag}_hdr.tif"
            if use_hw_brk3:
                mstats = hdr_merge.merge_multi_exposure_files(raw_paths_out, merged_out, align=align)
                return dict(
                    ok=True, mode="hdr_brk3", model=status["model"], save_target=st_mode,
                    base_shutter=orig_shutter, actual_ev=brk_step,
                    merged_path=mstats["out"], primary_path=mstats["out"],
                    raw_paths=[str(p) for p in raw_paths_out], merge_stats=mstats,
                    elapsed_sec=round(time.perf_counter() - t_start, 2),
                    message=f"3 张连续包围 HDR 完成（±{brk_step:.1f} EV，实测跨度 {mstats['measured_ev']} EV）",
                )
            mstats = hdr_merge.merge_dual_exposure_files(normal_files[0], over_files[0], merged_out, align=align)
            return dict(
                ok=True, mode="hdr", model=status["model"], save_target=st_mode,
                base_shutter=orig_shutter, over_shutter=over_shutter, actual_ev=actual_ev,
                normal_path=str(normal_files[0]), over_path=str(over_files[0]),
                merged_path=mstats["out"], primary_path=mstats["out"],
                raw_paths=[str(p) for p in raw_paths_out], merge_stats=mstats,
                elapsed_sec=round(time.perf_counter() - t_start, 2),
                message=f"双曝光 HDR 完成（{orig_shutter} & {over_shutter}，+{mstats['measured_ev']} EV）",
            )

        if pixel_shift_enabled and not hdr_enabled:
            ps_out = folder / f"{tag}_{'jsr' if pixel_shift_engine == 'jsr' else 'ps'}.dng"
            ps_stats = ps_mod.merge_pixel_shift(normal_files, ps_out, engine=pixel_shift_engine, work_dir=jsr_work_dir)
            return dict(
                ok=True, mode="pixel_shift", model=status["model"], save_target=st_mode,
                base_shutter=orig_shutter, merged_path=ps_stats["out"], primary_path=ps_stats["out"],
                raw_paths=[str(p) for p in raw_paths_out], pixel_shift_stats=ps_stats,
                elapsed_sec=round(time.perf_counter() - t_start, 2),
                message=f"多重像素转换完成：{ps_stats['engine_label']}",
            )

        suffix_tag = "jsr" if pixel_shift_engine == "jsr" else "ps"
        normal_dng = folder / f"{tag}_normal_{suffix_tag}.dng"
        over_dng = folder / f"{tag}_over_{suffix_tag}.dng"
        ps1 = ps_mod.merge_pixel_shift(normal_files, normal_dng, engine=pixel_shift_engine, work_dir=jsr_work_dir, write_sidecar=False)
        ps2 = ps_mod.merge_pixel_shift(over_files, over_dng, engine=pixel_shift_engine, work_dir=jsr_work_dir, write_sidecar=False)
        import hdr_merge
        final_hdr = folder / f"{tag}_{suffix_tag}_hdr.tif"
        mstats = hdr_merge.merge_dual_exposure_files(normal_dng, over_dng, final_hdr, align=align, input_gamma="linear")
        return dict(
            ok=True, mode="pixel_shift_hdr", model=status["model"], save_target=st_mode,
            base_shutter=orig_shutter, over_shutter=over_shutter, actual_ev=actual_ev,
            normal_path=str(normal_dng), over_path=str(over_dng),
            merged_path=mstats["out"], primary_path=mstats["out"],
            raw_paths=[str(p) for p in raw_paths_out], pixel_shift_stats=ps1, merge_stats=mstats,
            elapsed_sec=round(time.perf_counter() - t_start, 2),
            message=f"双重终极合成完成：{ps1['engine_label']} + 双曝光 HDR",
        )


_LIVE_SESSION = _LiveSession()


def stop_live_view():
    """Close persistent gphoto2 Live View session cleanly."""
    _LIVE_SESSION.close()
    return dict(ok=True)


def get_live_view_frame(port=None):
    """Grab one Live View JPEG frame + 256-bin RGB histogram + ETTR metrics."""
    return _LIVE_SESSION.grab_preview(port=port)


def get_camera_status(port=None, jsr_work_dir=None, use_session=True):
    """Query shutter speed, shutter table, ISO, ISO table, aperture, save target,
    Sony Pixel Shift capability, and local JSR v9.8 readiness.

    When use_session=True, opens/reuses the persistent gphoto2 --shell session so
    subsequent Live View, parameter changes, and shooting have ZERO reconnect delay!
    """
    import pixel_shift
    jsr_info = pixel_shift.jsr_status(jsr_work_dir)

    if use_session and _LIVE_SESSION.is_open:
        st = _LIVE_SESSION.get_status(port=port, jsr_info=jsr_info)
        if st.get("ok"):
            return st

    _LIVE_SESSION.close()
    info = detect_cameras(release_lock=True)
    if not info["gphoto2_available"]:
        return dict(ok=False, error=info["message"], gphoto2_available=False, jsr=jsr_info)
    if not info["cameras"]:
        return dict(ok=False, error=info["message"], gphoto2_available=True, cameras=[], jsr=jsr_info)
    use_port = port or info["cameras"][0]["port"]
    model = next((c["model"] for c in info["cameras"] if c["port"] == use_port), info["cameras"][0]["model"])

    if use_session:
        st = _LIVE_SESSION.get_status(port=use_port, model=model, jsr_info=jsr_info)
        if st.get("ok") and st.get("shutter_choices"):
            return st
        _LIVE_SESSION.close()

    shutter_key = None
    shutter_cur = None
    shutter_choices = []
    iso_key = None
    iso_cur = None
    iso_choices = []
    ap_cur = None
    exp_program = None
    capture_target = None
    capture_target_choices = []
    ps_supported = False
    ps_mode = False
    ps_number = 4

    release_macos_ptp()
    batch_args = [
        "--wait-event=1s",
        "--get-config", "/main/capturesettings/shutterspeed",
        "--get-config", "/main/imgsettings/iso",
        "--get-config", "/main/capturesettings/f-number",
        "--get-config", "/main/capturesettings/expprogram",
        "--get-config", "/main/settings/capturetarget",
        "--get-config", "/main/other/d239",
        "--get-config", "/main/other/d23a",
    ]
    proc = _run_gphoto(batch_args, port=use_port, timeout=18)
    for sec in _parse_multi_gphoto_config(proc.stdout):
        lbl = sec["label"].lower()
        if "shutter" in lbl and shutter_cur is None:
            shutter_key = "/main/capturesettings/shutterspeed"
            shutter_cur = sec["current"]
            shutter_choices = sec["choices"]
        elif "iso" in lbl and iso_cur is None:
            iso_key = "/main/imgsettings/iso"
            iso_cur = sec["current"]
            iso_choices = sec["choices"]
        elif ("f-number" in lbl or "aperture" in lbl) and ap_cur is None:
            ap_cur = sec["current"]
        elif "exposure program" in lbl and exp_program is None:
            exp_program = sec["current"]
        elif "capture target" in lbl and capture_target is None:
            capture_target = sec["current"]
            capture_target_choices = sec["choices"]
        elif "pixel shift shooting mode" in lbl:
            ps_supported = True
            ps_mode = str(sec["current"]).strip() == "1"
        elif "pixel shift shooting number" in lbl:
            try:
                ps_number = int(str(sec["current"]).strip())
            except Exception:
                pass

    if shutter_key is None or not shutter_choices:
        release_macos_ptp()
        for key in ("shutterspeed", "shutterspeed2"):
            p = _run_gphoto(["--wait-event=500ms", "--get-config", key], port=use_port, timeout=12)
            if p.returncode == 0 and "Current:" in p.stdout:
                shutter_key = key
                shutter_cur, shutter_choices = _parse_gphoto_config(p.stdout)
                break
    if iso_cur is None:
        p = _run_gphoto(["--get-config", "iso"], port=use_port, timeout=8)
        if p.returncode == 0 and "Current:" in p.stdout:
            iso_key = "iso"
            iso_cur, iso_choices = _parse_gphoto_config(p.stdout)

    # Filter ISO choices to clean human-readable list (keep Auto + standard numeric ISOs)
    clean_isos = []
    for ch in iso_choices:
        s = ch.strip()
        if s.lower() == "auto iso" or s.isdigit():
            clean_isos.append(s)

    warnings = []
    if iso_cur and "auto" in iso_cur.lower():
        warnings.append("相机当前为 Auto ISO，建议点「自动测光设参」或手动固定为 ISO 100。")
    if exp_program and exp_program.strip().upper() not in ("M", "MANUAL"):
        warnings.append(f"相机当前为 {exp_program} 档，建议切到 M 手动档以锁定快门与光圈。")

    return dict(
        ok=True,
        gphoto2_available=True,
        model=model,
        port=use_port,
        shutter_key=shutter_key,
        shutter=shutter_cur,
        shutter_choices=[c for c in shutter_choices if parse_shutter_seconds(c) is not None],
        iso_key=iso_key,
        iso=iso_cur,
        iso_choices=clean_isos,
        aperture=ap_cur,
        exp_program=exp_program,
        capture_target=capture_target,
        capture_target_choices=capture_target_choices,
        pixel_shift_supported=ps_supported,
        pixel_shift_mode=ps_mode,
        pixel_shift_number=ps_number,
        jsr=jsr_info,
        warnings=warnings,
    )


def set_camera_settings(
    port=None,
    shutter=None,
    iso=None,
    save_target=None,
    pixel_shift=None,
    capture_mode=None,
    live_view_effect=None,
):
    """Apply camera settings instantly inside the live session (or open a session)."""
    pairs: list[tuple[str, str]] = []
    if shutter:
        pairs.append(("/main/capturesettings/shutterspeed", str(shutter)))
    if iso:
        pairs.append(("/main/imgsettings/iso", str(iso)))
    if save_target is not None:
        st = str(save_target).strip().lower()
        cached_choices = (_LIVE_SESSION._status_cache or {}).get("capture_target_choices") or []
        if st == "pc":
            target_val = "sdram"
        elif st == "card" and "card" in cached_choices:
            target_val = "card"
        else:
            target_val = "card+sdram"
        pairs.append(("/main/settings/capturetarget", target_val))
    if pixel_shift is not None:
        pairs.append(("/main/other/d239", "1" if pixel_shift else "0"))
        if pixel_shift:
            pairs.append(("/main/other/d23a", "4"))
            pairs.append(("/main/other/d23b", "0"))
    if capture_mode:
        pairs.append(("/main/capturesettings/capturemode", str(capture_mode)))
    if live_view_effect is not None:
        pairs.append(("/main/capturesettings/liveviewsettingeffect", "1" if live_view_effect else "0"))
    if not pairs:
        return dict(ok=True)
    return _LIVE_SESSION.set_configs(pairs, port=port, settle_ms=100)


def auto_meter_exposure(
    port=None,
    target_iso: str = "100",
    target_p98: float = 0.86,
    max_iters: int = 2,
):
    """Automatically configure base ISO (default 100), enable Live View exposure simulation,
    meter the film frame via Live View histogram, and dial in optimal ETTR shutter speed."""
    status = get_camera_status(port=port)
    if not status.get("ok"):
        raise RuntimeError(status.get("error") or "无法连接相机")
    use_port = status["port"]
    shutter_choices = status.get("shutter_choices") or []
    cur_shutter = status.get("shutter")
    if not shutter_choices or not cur_shutter:
        raise RuntimeError("无法读取相机快门表，请确认相机处于 M 手动档。")

    # 1) Lock ISO to target_iso (e.g. 100) and turn on Live View Exposure Simulation
    iso_to_set = target_iso if target_iso in (status.get("iso_choices") or []) else None
    init_pairs: list[tuple[str, str]] = [("/main/capturesettings/liveviewsettingeffect", "1")]
    if iso_to_set and status.get("iso") != iso_to_set:
        init_pairs.append(("/main/imgsettings/iso", iso_to_set))
    res_init = _LIVE_SESSION.set_configs(init_pairs, port=use_port, settle_ms=450)
    if not res_init.get("ok"):
        raise RuntimeError(res_init.get("error") or "初始化自动测光参数失败")

    orig_shutter = cur_shutter
    total_ev = 0.0
    last_frame = None
    for _ in range(max(1, int(max_iters))):
        frame = _LIVE_SESSION.grab_preview(port=use_port)
        if not frame.get("ok"):
            raise RuntimeError(frame.get("error") or "无法读取实时画面以测光")
        last_frame = frame
        ev_shift = float(frame["metrics"]["ev_offset_to_ettr"])
        if abs(ev_shift) < 0.22:
            break
        next_shutter, actual_ev = choose_bracket_shutter(shutter_choices, cur_shutter, ev_shift)
        if next_shutter == cur_shutter:
            break
        r_set = _LIVE_SESSION.set_configs(
            [("/main/capturesettings/shutterspeed", next_shutter)],
            port=use_port,
            settle_ms=450,
        )
        if not r_set.get("ok"):
            raise RuntimeError(r_set.get("error") or f"设置快门 {next_shutter} 失败")
        cur_shutter = next_shutter
        total_ev += actual_ev
        # Grab updated frame to verify exposure
        last_frame = _LIVE_SESSION.grab_preview(port=use_port)

    return dict(
        ok=True,
        old_shutter=orig_shutter,
        new_shutter=cur_shutter,
        iso=iso_to_set or status.get("iso"),
        delta_ev=round(total_ev, 2),
        jpeg_b64=last_frame.get("jpeg_b64") if last_frame and last_frame.get("ok") else None,
        histogram=last_frame.get("histogram") if last_frame and last_frame.get("ok") else None,
        metrics=last_frame.get("metrics") if last_frame and last_frame.get("ok") else None,
        message=f"自动设参完成：ISO {iso_to_set or status.get('iso')} · 快门 {orig_shutter} → {cur_shutter}（{total_ev:+.2f} EV）",
    )


def _next_frame_index(folder: Path, prefix: str) -> int:
    existing = 0
    if folder.is_dir():
        pat = re.compile(rf"^{re.escape(prefix)}_(\d+)(?:_|\.|$)")
        for item in folder.iterdir():
            m = pat.match(item.name)
            if m:
                existing = max(existing, int(m.group(1)))
    return existing + 1


def _collect_new_raws(folder: Path, stem_prefix: str, before: set[str]) -> list[Path]:
    after = [p for p in folder.iterdir() if p.is_file() and p.name not in before and p.name.startswith(stem_prefix)]
    if not after:
        return []
    import decast
    raws = [p for p in after if p.suffix.lower() in decast.RAW_EXTS]
    pool = raws if raws else after

    def _sort_key(p: Path):
        m = re.search(r"_(\d+)$", p.stem)
        return (int(m.group(1)) if m else 0, p.stat().st_mtime)

    pool.sort(key=_sort_key)
    return pool


def _find_downloaded_pair(folder: Path, stem_prefix: str, before: set[str]) -> tuple[Path | None, Path | None]:
    pool = _collect_new_raws(folder, stem_prefix, before)
    if len(pool) >= 2:
        return pool[0], pool[1]
    if len(pool) == 1:
        return pool[0], None
    return None, None


def capture_pro(
    output_dir,
    prefix="Scan",
    save_target="both",
    hdr_enabled=False,
    hdr_method="hw_brk3",
    pixel_shift_enabled=False,
    pixel_shift_engine="jsr",
    jsr_work_dir=None,
    base_shutter=None,
    iso=None,
    delta_ev=3.0,
    settle_sec=0.15,
    brk_hold_margin=0.36,
    align=True,
    port=None,
    auto_process=True,
    prefer_session=False,
):
    """Unified professional capture matrix supporting all 4 combinations:
      1) Single RAW (hdr=False, pixel_shift=False) — supports pc / both / card-only
      2) HDR (hdr=True, pixel_shift=False) -> Sony BRK C 3-shot hardware burst OR software 2-shot
      3) 4-Frame Pixel Shift (hdr=False, pixel_shift=True) -> card-only fast burst OR JSR v9.8 / fast CFA DNG
      4) Pixel Shift + Dual-Exposure HDR (hdr=True, pixel_shift=True) -> card-only OR 2x4 JSR + 32-bit HDR TIFF
    """
    if prefer_session or _LIVE_SESSION.is_open:
        return _LIVE_SESSION.capture_in_session(
            output_dir=output_dir,
            prefix=prefix,
            save_target=save_target,
            hdr_enabled=hdr_enabled,
            hdr_method=hdr_method,
            pixel_shift_enabled=pixel_shift_enabled,
            pixel_shift_engine=pixel_shift_engine,
            jsr_work_dir=jsr_work_dir,
            base_shutter=base_shutter,
            iso=iso,
            delta_ev=delta_ev,
            settle_sec=settle_sec,
            brk_hold_margin=brk_hold_margin,
            auto_process=auto_process,
            align=align,
            port=port,
        )

    _LIVE_SESSION.close()
    st_mode = str(save_target or "both").strip().lower()
    if st_mode not in ("pc", "both", "card"):
        st_mode = "both"
    needs_pc_files = bool(hdr_enabled or pixel_shift_enabled or st_mode in ("pc", "both"))
    gphoto_target = "sdram" if st_mode == "pc" else "card+sdram"

    folder = Path(output_dir).expanduser().resolve()
    if needs_pc_files:
        folder.mkdir(parents=True, exist_ok=True)

    status = get_camera_status(port=port, jsr_work_dir=jsr_work_dir)
    if not status.get("ok"):
        raise RuntimeError(status.get("error") or "无法连接相机")
    use_port = status["port"]
    shutter_key = status.get("shutter_key") or "/main/capturesettings/shutterspeed"
    orig_shutter = base_shutter or status.get("shutter")
    settle_ms = max(250, int(round(float(settle_sec) * 1000)))

    if pixel_shift_enabled and not status.get("pixel_shift_supported"):
        raise RuntimeError("当前相机未上报像素转换多重拍摄（Pixel Shift）控制接口，请确认已连接支持的索尼机身。")
    if hdr_enabled:
        if not orig_shutter or not status.get("shutter_choices"):
            raise RuntimeError("开启 HDR 双曝光需要读取固定快门档位，请将相机切到 M 手动档。")
        over_shutter, actual_ev = choose_bracket_shutter(status["shutter_choices"], orig_shutter, delta_ev)
    else:
        over_shutter, actual_ev = None, 0.0

    idx = _next_frame_index(folder, prefix) if needs_pc_files else 1
    tag = f"{prefix}_{idx:03d}"

    # Common preamble settings inside single uninterrupted gphoto2 session
    preamble = ["--wait-event=1s"]
    if status.get("capture_target_choices"):
        preamble.extend(["--set-config-value", f"/main/settings/capturetarget={gphoto_target}"])
    if iso and iso != status.get("iso"):
        preamble.extend(["--set-config-value", f"/main/imgsettings/iso={iso}"])
    if status.get("pixel_shift_supported"):
        preamble.extend(["--set-config-value", f"/main/other/d239={'1' if pixel_shift_enabled else '0'}"])
        if pixel_shift_enabled:
            preamble.extend(["--set-config-value", "/main/other/d23a=4", "--set-config-value", "/main/other/d23b=0"])
    if base_shutter and orig_shutter and base_shutter != status.get("shutter"):
        preamble.extend(["--set-config-value", f"{shutter_key}={orig_shutter}"])
    preamble.append(f"--wait-event={settle_ms}ms")

    # ---- MODE 1: Single frame, Card-Only (no PC download) ----
    if not hdr_enabled and not pixel_shift_enabled and st_mode == "card":
        release_macos_ptp()
        proc = _run_gphoto(preamble + ["--trigger-capture", "--wait-event=2s"], port=use_port, timeout=45)
        if proc.returncode != 0:
            raise RuntimeError(f"相机写卡拍摄失败：{proc.stderr.strip() or proc.stdout.strip()}")
        return dict(
            ok=True,
            mode="single_card",
            model=status["model"],
            save_target="card",
            base_shutter=orig_shutter,
            primary_path=None,
            raw_paths=[],
            message="已触发相机拍摄并写入相机存储卡",
        )

    # ---- MODE 1B: Single frame to PC / PC+Card ----
    if not hdr_enabled and not pixel_shift_enabled:
        tmp_stem = f"{tag}_single"
        before = {p.name for p in folder.iterdir()}
        cmd = preamble + [
            "--force-overwrite",
            "--filename", str(folder / f"{tmp_stem}_%n.%C"),
            "--capture-image-and-download",
        ]
        release_macos_ptp()
        proc = _run_gphoto(cmd, port=use_port, timeout=60)
        if proc.returncode != 0:
            raise RuntimeError(f"单张拍摄失败：{proc.stderr.strip() or proc.stdout.strip()}")
        got = _collect_new_raws(folder, tmp_stem, before)
        if not got:
            raise RuntimeError("拍摄完成但未找到下载文件，请检查相机 PC 遥控存储设置。")
        final_file = folder / f"{tag}{got[0].suffix}"
        got[0].replace(final_file)
        return dict(
            ok=True,
            mode="single",
            model=status["model"],
            save_target=st_mode,
            base_shutter=orig_shutter,
            primary_path=str(final_file),
            raw_paths=[str(final_file)],
            message=f"拍摄完成：{final_file.name}",
        )

    # ---- MODE 2: Dual-Exposure HDR only (no Pixel Shift) ----
    if hdr_enabled and not pixel_shift_enabled:
        tmp_stem = f"{tag}_shot"
        before = {p.name for p in folder.iterdir()}
        cmd = preamble + [
            "--force-overwrite",
            "--filename", str(folder / f"{tmp_stem}_%n.%C"),
            "--capture-image-and-download",
            "--set-config-value", f"{shutter_key}={over_shutter}",
            f"--wait-event={settle_ms}ms",
            "--capture-image-and-download",
            "--set-config-value", f"{shutter_key}={orig_shutter}",
            "--wait-event=300ms",
        ]
        session_ok = False
        try:
            release_macos_ptp()
            proc = _run_gphoto(cmd, port=use_port, timeout=110)
            if proc.returncode != 0:
                raise RuntimeError(f"双曝光连拍失败：{proc.stderr.strip() or proc.stdout.strip()}")
            raw_1, raw_2 = _find_downloaded_pair(folder, tmp_stem, before)
            if raw_1 is None or raw_2 is None:
                raise RuntimeError("双曝光拍摄完成但未下载完整两张 RAW。")
            normal_file = folder / f"{tag}_normal{raw_1.suffix}"
            over_file = folder / f"{tag}_over{raw_2.suffix}"
            raw_1.replace(normal_file)
            raw_2.replace(over_file)
            session_ok = True
        finally:
            if not session_ok and orig_shutter:
                try:
                    release_macos_ptp()
                    _run_gphoto(["--wait-event=500ms", "--set-config-value", f"{shutter_key}={orig_shutter}"], port=use_port, timeout=12)
                except Exception:
                    pass

        import hdr_merge
        merged_out = folder / f"{tag}_hdr.tif"
        mstats = hdr_merge.merge_dual_exposure_files(normal_file, over_file, merged_out, align=align)
        return dict(
            ok=True,
            mode="hdr",
            model=status["model"],
            save_target=st_mode,
            base_shutter=orig_shutter,
            over_shutter=over_shutter,
            actual_ev=actual_ev,
            normal_path=str(normal_file),
            over_path=str(over_file),
            merged_path=mstats["out"],
            primary_path=mstats["out"],
            raw_paths=[str(normal_file), str(over_file)],
            merge_stats=mstats,
            message=f"双曝光 HDR 完成（{orig_shutter} & {over_shutter}，实测 +{mstats['measured_ev']} EV）",
        )

    # Helper: capture a 4-frame Sony Pixel Shift burst in one trigger
    def _shoot_ps4_burst(burst_stem: str, shutter_to_set: str | None = None, extra_preamble: list[str] | None = None) -> list[Path]:
        before_b = {p.name for p in folder.iterdir()}
        cmd_b = list(extra_preamble or ["--wait-event=1s"])
        if shutter_to_set:
            cmd_b.extend(["--set-config-value", f"{shutter_key}={shutter_to_set}", f"--wait-event={settle_ms}ms"])
        # Estimate wait duration: 4 frames * (shutter + ~1.8s Sony shift/transfer overhead)
        s_sec = parse_shutter_seconds(shutter_to_set or orig_shutter) or 0.1
        wait_s = max(10, int(math.ceil(4 * (s_sec + 2.2) + 4)))
        cmd_b.extend([
            "--force-overwrite",
            "--filename", str(folder / f"{burst_stem}_%n.%C"),
            "--trigger-capture",
            f"--wait-event-and-download={wait_s}s",
        ])
        release_macos_ptp()
        proc_b = _run_gphoto(cmd_b, port=use_port, timeout=max(90, wait_s + 45))
        if proc_b.returncode != 0:
            raise RuntimeError(f"四帧像素位移拍摄失败：{proc_b.stderr.strip() or proc_b.stdout.strip()}")
        raws_b = _collect_new_raws(folder, burst_stem, before_b)
        if len(raws_b) < 4:
            raise RuntimeError(
                f"像素位移连拍仅收到 {len(raws_b)}/4 张 RAW。请确认机身处于 M 档且电子快门/像素转换多重拍摄已就绪。"
            )
        renamed = []
        for k, src in enumerate(raws_b[:4], start=1):
            dst = folder / f"{burst_stem}_{k}{src.suffix}"
            if src != dst:
                src.replace(dst)
            renamed.append(dst)
        return renamed

    import pixel_shift

    # ---- MODE 3: 4-Frame Pixel Shift only (JSR v9.8 / Fast CFA) ----
    if pixel_shift_enabled and not hdr_enabled:
        burst_files = _shoot_ps4_burst(f"{tag}_ps", extra_preamble=preamble)
        ps_out = folder / f"{tag}_{'jsr' if pixel_shift_engine == 'jsr' else 'ps'}.dng"
        ps_stats = pixel_shift.merge_pixel_shift(
            burst_files, ps_out, engine=pixel_shift_engine, work_dir=jsr_work_dir
        )
        return dict(
            ok=True,
            mode="pixel_shift",
            model=status["model"],
            save_target=st_mode,
            base_shutter=orig_shutter,
            merged_path=ps_stats["out"],
            primary_path=ps_stats["out"],
            raw_paths=[str(p) for p in burst_files],
            pixel_shift_stats=ps_stats,
            message=f"多重像素转换完成：{ps_stats['engine_label']}（{ps_stats['width']}×{ps_stats['height']}）",
        )

    # ---- MODE 4: Dual-Exposure HDR + 4-Frame Pixel Shift (Ultimate 2×4 JSR + HDR) ----
    normal_ps_files: list[Path] = []
    over_ps_files: list[Path] = []
    try:
        normal_ps_files = _shoot_ps4_burst(f"{tag}_normal_ps", extra_preamble=preamble)
        over_ps_files = _shoot_ps4_burst(
            f"{tag}_over_ps",
            shutter_to_set=over_shutter,
            extra_preamble=["--wait-event=800ms"],
        )
    finally:
        if orig_shutter:
            try:
                release_macos_ptp()
                _run_gphoto(["--wait-event=500ms", "--set-config-value", f"{shutter_key}={orig_shutter}"], port=use_port, timeout=12)
            except Exception:
                pass

    suffix_tag = "jsr" if pixel_shift_engine == "jsr" else "ps"
    normal_dng = folder / f"{tag}_normal_{suffix_tag}.dng"
    over_dng = folder / f"{tag}_over_{suffix_tag}.dng"
    ps1 = pixel_shift.merge_pixel_shift(normal_ps_files, normal_dng, engine=pixel_shift_engine, work_dir=jsr_work_dir, write_sidecar=False)
    ps2 = pixel_shift.merge_pixel_shift(over_ps_files, over_dng, engine=pixel_shift_engine, work_dir=jsr_work_dir, write_sidecar=False)

    import hdr_merge
    final_hdr = folder / f"{tag}_{suffix_tag}_hdr.tif"
    mstats = hdr_merge.merge_dual_exposure_files(normal_dng, over_dng, final_hdr, align=align, input_gamma="linear")
    return dict(
        ok=True,
        mode="pixel_shift_hdr",
        model=status["model"],
        save_target=st_mode,
        base_shutter=orig_shutter,
        over_shutter=over_shutter,
        actual_ev=actual_ev,
        normal_path=str(normal_dng),
        over_path=str(over_dng),
        merged_path=mstats["out"],
        primary_path=mstats["out"],
        raw_paths=[str(p) for p in (normal_ps_files + over_ps_files)],
        pixel_shift_stats=ps1,
        merge_stats=mstats,
        message=f"双重终极合成完成：{ps1['engine_label']} + 双曝光 HDR（+{mstats['measured_ev']} EV，{mstats['width']}×{mstats['height']}）",
    )


def capture_dual_bracket(
    output_dir,
    prefix="Scan",
    base_shutter=None,
    delta_ev=3.0,
    settle_sec=0.45,
    auto_merge=True,
    align=True,
    port=None,
):
    """Backwards-compatible wrapper for dual-exposure HDR capture."""
    if not auto_merge:
        # Shoot two raw files without HDR merge
        folder = Path(output_dir).expanduser().resolve()
        folder.mkdir(parents=True, exist_ok=True)
        _LIVE_SESSION.close()
        status = get_camera_status(port=port)
        if not status.get("ok"):
            raise RuntimeError(status.get("error") or "无法连接相机")
        use_port = status["port"]
        shutter_key = status["shutter_key"]
        orig_shutter = base_shutter or status["shutter"]
        over_shutter, actual_ev = choose_bracket_shutter(status["shutter_choices"], orig_shutter, delta_ev)
        idx = _next_frame_index(folder, prefix)
        tag = f"{prefix}_{idx:03d}"
        tmp_stem = f"{tag}_shot"
        settle_ms = max(250, int(round(float(settle_sec) * 1000)))
        before = {p.name for p in folder.iterdir()}
        cmd = [
            "--wait-event=1s", "--force-overwrite",
            "--filename", str(folder / f"{tmp_stem}_%n.%C"),
            "--capture-image-and-download",
            "--set-config-value", f"{shutter_key}={over_shutter}",
            f"--wait-event={settle_ms}ms",
            "--capture-image-and-download",
            "--set-config-value", f"{shutter_key}={orig_shutter}",
            "--wait-event=300ms",
        ]
        release_macos_ptp()
        proc = _run_gphoto(cmd, port=use_port, timeout=90)
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or proc.stdout.strip())
        r1, r2 = _find_downloaded_pair(folder, tmp_stem, before)
        if r1 is None or r2 is None:
            raise RuntimeError("未下载完整两张 RAW")
        n_f = folder / f"{tag}_normal{r1.suffix}"
        o_f = folder / f"{tag}_over{r2.suffix}"
        r1.replace(n_f)
        r2.replace(o_f)
        return dict(ok=True, model=status["model"], base_shutter=orig_shutter, over_shutter=over_shutter,
                    actual_ev=actual_ev, normal_path=str(n_f), over_path=str(o_f), merged_path=None)

    return capture_pro(
        output_dir=output_dir,
        prefix=prefix,
        save_target="both",
        hdr_enabled=True,
        pixel_shift_enabled=False,
        base_shutter=base_shutter,
        delta_ev=delta_ev,
        settle_sec=settle_sec,
        align=align,
        port=port,
    )
