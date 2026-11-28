"""Cross-brand USB camera tethering & automatic dual-exposure bracketing via gphoto2.

Supports Sony Alpha (PC Remote), Nikon, Canon, Fujifilm, Panasonic, etc.
Automatically releases macOS's PTPCamera/ptpcamerad lock before connecting,
reads the camera's real shutter-speed table, shoots normal + overexposed RAW
frames, always restores the original shutter speed in a finally block, and can
automatically trigger 32-bit float linear HDR fusion.
"""

from __future__ import annotations

from fractions import Fraction
import os
from pathlib import Path
import re
import shutil
import subprocess
import time


def find_gphoto2():
    for candidate in ("/opt/homebrew/bin/gphoto2", "/usr/local/bin/gphoto2", shutil.which("gphoto2")):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def release_macos_ptp():
    """Release Apple's PTPCamera / ptpcamerad daemons that lock USB cameras on macOS."""
    for name in ("PTPCamera", "ptpcamerad", "mscamerad-xpc"):
        try:
            subprocess.run(["/usr/bin/killall", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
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
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    return proc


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
            message="未安装 gphoto2。在终端运行 brew install gphoto2 后即可直接通过 USB 操控相机双曝光翻拍；也可直接导入已拍好的两张包围 RAW 进行融合。",
        )
    if release_lock:
        release_macos_ptp()
        time.sleep(0.2)
    proc = _run_gphoto(["--auto-detect"], timeout=10, gphoto2_bin=exe)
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
        message=f"已检测到 {len(cameras)} 台相机" if cameras else "未检测到 USB 相机。请确认：1) USB 线已连接且支持数据传输；2) 索尼机身已将 USB 连接设为「电脑遥控 (PC Remote)」。",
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


def parse_shutter_seconds(label):
    """Parse camera shutter string ('1/250', '0.5', '2.5s', '1.3\"', '10/600') to seconds."""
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
        return v if v > 0 and v < 3600 else None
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
        err = abs(float(np.log2(sec / target))) if "np" in globals() else abs(__import__("math").log2(sec / target))
        if err < best_err:
            best_err = err
            best_label = ch
            best_sec = sec
    if best_label is None:
        raise ValueError("相机未返回可用快门档位列表。")
    actual_ev = __import__("math").log2(best_sec / base_sec)
    return best_label, round(actual_ev, 2)


def get_camera_status(port=None):
    """Query current shutter speed, shutter table, ISO, and aperture from connected camera."""
    info = detect_cameras(release_lock=True)
    if not info["gphoto2_available"]:
        return dict(ok=False, error=info["message"], gphoto2_available=False)
    if not info["cameras"]:
        return dict(ok=False, error=info["message"], gphoto2_available=True, cameras=[])
    use_port = port or info["cameras"][0]["port"]
    model = next((c["model"] for c in info["cameras"] if c["port"] == use_port), info["cameras"][0]["model"])

    shutter_key = None
    shutter_cur = None
    shutter_choices = []
    for key in ("shutterspeed", "/main/capturesettings/shutterspeed", "shutterspeed2"):
        proc = _run_gphoto(["--get-config", key], port=use_port, timeout=10)
        if proc.returncode == 0 and "Current:" in proc.stdout:
            shutter_key = key
            shutter_cur, shutter_choices = _parse_gphoto_config(proc.stdout)
            break

    iso_cur = None
    for key in ("iso", "/main/imgsettings/iso"):
        proc = _run_gphoto(["--get-config", key], port=use_port, timeout=8)
        if proc.returncode == 0 and "Current:" in proc.stdout:
            iso_cur, _ = _parse_gphoto_config(proc.stdout)
            break

    ap_cur = None
    for key in ("f-number", "aperture", "/main/capturesettings/f-number"):
        proc = _run_gphoto(["--get-config", key], port=use_port, timeout=8)
        if proc.returncode == 0 and "Current:" in proc.stdout:
            ap_cur, _ = _parse_gphoto_config(proc.stdout)
            break

    return dict(
        ok=True,
        gphoto2_available=True,
        model=model,
        port=use_port,
        shutter_key=shutter_key,
        shutter=shutter_cur,
        shutter_choices=[c for c in shutter_choices if parse_shutter_seconds(c) is not None],
        iso=iso_cur,
        aperture=ap_cur,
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


def _find_downloaded_file(folder: Path, stem_prefix: str, before: set[str]) -> Path | None:
    after = [p for p in folder.iterdir() if p.is_file() and p.name not in before and p.name.startswith(stem_prefix)]
    if not after:
        return None
    # Prefer RAW over JPEG if camera is set to RAW+JPEG
    import decast
    raws = [p for p in after if p.suffix.lower() in decast.RAW_EXTS]
    return sorted(raws or after)[0]


def capture_dual_bracket(
    output_dir,
    prefix="Scan",
    base_shutter=None,
    delta_ev=3.0,
    settle_sec=0.35,
    auto_merge=True,
    align=True,
    port=None,
):
    """Shoot normal + (+delta_ev) bracketed pair via USB, restore shutter, optionally merge to 32-bit HDR TIFF."""
    folder = Path(output_dir).expanduser().resolve()
    folder.mkdir(parents=True, exist_ok=True)
    status = get_camera_status(port=port)
    if not status.get("ok"):
        raise RuntimeError(status.get("error") or "无法连接相机")
    if not status.get("shutter_key") or not status.get("shutter_choices"):
        raise RuntimeError("无法读取相机快门档位。请确认相机处于 M 手动曝光档，且 USB 模式为电脑遥控 (PC Remote)。")

    use_port = status["port"]
    shutter_key = status["shutter_key"]
    orig_shutter = base_shutter or status["shutter"]
    over_shutter, actual_ev = choose_bracket_shutter(status["shutter_choices"], orig_shutter, delta_ev)

    idx = _next_frame_index(folder, prefix)
    tag = f"{prefix}_{idx:03d}"
    normal_stem = f"{tag}_normal"
    over_stem = f"{tag}_over"

    try:
        # 1) Set base shutter if explicitly specified and differs from current
        if base_shutter and base_shutter != status["shutter"]:
            p_set = _run_gphoto(["--set-config-value", f"{shutter_key}={orig_shutter}"], port=use_port, timeout=10)
            if p_set.returncode != 0:
                raise RuntimeError(f"设置基准快门 {orig_shutter} 失败：{p_set.stderr.strip()}")
            time.sleep(max(0.1, float(settle_sec)))

        # 2) Capture Shot 1 (Normal exposure)
        before_1 = {p.name for p in folder.iterdir()}
        pattern_1 = str(folder / f"{normal_stem}.%C")
        p1 = _run_gphoto(["--capture-image-and-download", "--force-overwrite", "--filename", pattern_1], port=use_port, timeout=45)
        if p1.returncode != 0:
            raise RuntimeError(f"第 1 张（正常曝光 {orig_shutter}）拍摄失败：{p1.stderr.strip() or p1.stdout.strip()}")
        normal_file = _find_downloaded_file(folder, normal_stem, before_1)
        if normal_file is None:
            raise RuntimeError("第 1 张拍摄完成但未找到下载文件，请检查相机存储设置（PC 保存）。")

        # 3) Switch shutter to +delta_ev
        p_over = _run_gphoto(["--set-config-value", f"{shutter_key}={over_shutter}"], port=use_port, timeout=10)
        if p_over.returncode != 0:
            raise RuntimeError(f"切换包围快门 {over_shutter} 失败：{p_over.stderr.strip()}")
        time.sleep(max(0.15, float(settle_sec)))

        # 4) Capture Shot 2 (Overexposed high-density capture)
        before_2 = {p.name for p in folder.iterdir()}
        pattern_2 = str(folder / f"{over_stem}.%C")
        p2 = _run_gphoto(["--capture-image-and-download", "--force-overwrite", "--filename", pattern_2], port=use_port, timeout=45)
        if p2.returncode != 0:
            raise RuntimeError(f"第 2 张（过曝高光 {over_shutter}）拍摄失败：{p2.stderr.strip() or p2.stdout.strip()}")
        over_file = _find_downloaded_file(folder, over_stem, before_2)
        if over_file is None:
            raise RuntimeError("第 2 张拍摄完成但未找到下载文件。")
    finally:
        # Always restore original shutter speed
        try:
            _run_gphoto(["--set-config-value", f"{shutter_key}={orig_shutter}"], port=use_port, timeout=10)
        except Exception:
            pass

    result = dict(
        ok=True,
        model=status["model"],
        base_shutter=orig_shutter,
        over_shutter=over_shutter,
        actual_ev=actual_ev,
        normal_path=str(normal_file),
        over_path=str(over_file),
        merged_path=None,
    )

    if auto_merge:
        import hdr_merge
        merged_out = folder / f"{tag}_hdr.tif"
        mstats = hdr_merge.merge_dual_exposure_files(normal_file, over_file, merged_out, align=align)
        result["merged_path"] = mstats["out"]
        result["merge_stats"] = mstats

    return result
