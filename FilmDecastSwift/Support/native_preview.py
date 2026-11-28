"""Bounded linear RAW previews. Never used to produce final exports."""
from collections import OrderedDict
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import numpy as np
from PIL import Image
import decast

class PreviewCache:
    def __init__(self, directory=None, limit=8, byte_limit=128*1024*1024):
        self.directory = Path(directory or os.environ.get('NM_PREVIEW_CACHE', Path.home() / 'Library/Caches/NegativeMaster/linear-v2'))
        self.limit = limit
        self.byte_limit = byte_limit
        self.bytes = 0
        self._last_trim = None
        self._written_since_trim = 0
        self.memory = OrderedDict()

    def key(self, path, opts):
        stat = Path(path).stat()
        options = [getattr(opts, k, None) for k in ('raw_denoise','no_camera_wb','no_autorotate','input_gamma')]
        return hashlib.sha256(json.dumps([str(Path(path).resolve()), stat.st_size, stat.st_mtime_ns, options, 2]).encode()).hexdigest()

    def load(self, path, opts):
        key = self.key(path, opts)
        if key in self.memory:
            self.memory.move_to_end(key)
            return self.memory[key]
        cached_npy = self.directory / (key + '.npy')
        cached_meta = self.directory / (key + '.json')
        value = None
        try:
            if cached_npy.is_file() and cached_meta.is_file():
                meta = json.loads(cached_meta.read_text(encoding='utf-8'))
                shape = tuple(int(n) for n in meta['shape'])
                a = np.load(cached_npy, allow_pickle=False)
                if a.dtype == np.float32 and a.ndim == 3 and a.shape[2] == 3 and max(a.shape[:2]) <= 1500:
                    value = (a, shape)
        except (OSError, ValueError, KeyError, EOFError, TypeError):
            pass
        if value is None:
            if Path(path).suffix.lower() in decast.RAW_EXTS:
                with decast.rawpy.imread(path) as raw:
                    shape = (raw.sizes.height, raw.sizes.width)
                    if not opts.no_autorotate and raw.sizes.flip in (5, 6):
                        shape = shape[::-1]
                    pp = dict(gamma=(1,1), no_auto_bright=True, output_bps=16,
                              use_camera_wb=not opts.no_camera_wb, use_auto_wb=False,
                              output_color=decast.rawpy.ColorSpace.sRGB,
                              user_flip=0 if opts.no_autorotate else -1, half_size=True)
                    if opts.raw_denoise:
                        pp['fbdd_noise_reduction'] = decast.rawpy.FBDDNoiseReductionMode.Full
                    a = raw.postprocess(**pp).astype(np.float32)
                    a /= 65535
            else:
                a, _ = decast.load_image(path, opts)
                shape = a.shape[:2]
            scale = min(1, 1500 / max(a.shape[:2]))
            if scale < 1:
                size = (round(a.shape[1]*scale), round(a.shape[0]*scale))
                a = np.stack([np.asarray(Image.fromarray(a[...,c]).resize(size, Image.Resampling.BOX)) for c in range(3)], axis=-1)
            value = (np.ascontiguousarray(a, dtype=np.float32), shape)
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=self.directory, suffix='.tmp.npy', delete=False) as f:
                    temp_npy = Path(f.name)
                    try:
                        np.save(f, value[0])
                        os.replace(temp_npy, cached_npy)
                    finally:
                        temp_npy.unlink(missing_ok=True)
                with tempfile.NamedTemporaryFile(dir=self.directory, suffix='.tmp.json', mode='w', encoding='utf-8', delete=False) as mf:
                    temp_meta = Path(mf.name)
                    try:
                        json.dump({'shape': list(shape)}, mf)
                        mf.flush()
                        os.replace(temp_meta, cached_meta)
                    finally:
                        temp_meta.unlink(missing_ok=True)
                # Avoid rescanning the entire disk cache on every photo change.
                now = time.monotonic()
                self._written_since_trim += cached_npy.stat().st_size
                if (self._last_trim is None or now - self._last_trim >= 60
                        or self._written_since_trim >= 64*1024*1024):
                    self.trim()
                    self._last_trim = now
                    self._written_since_trim = 0
            except OSError:
                pass  # A read-only or full cache must not prevent editing.
        if value[0].nbytes <= self.byte_limit and self.limit > 0:
            self.memory[key] = value
            self.bytes += value[0].nbytes
            while len(self.memory) > self.limit or self.bytes > self.byte_limit:
                _, removed = self.memory.popitem(last=False)
                self.bytes -= removed[0].nbytes
        return value

    def trim(self):
        files = sorted(self.directory.glob('*.npy'), key=lambda p: p.stat().st_mtime, reverse=True)
        size = 0
        for f in files:
            size += f.stat().st_size
            if size > 512*1024*1024:
                f.unlink(missing_ok=True)
                f.with_suffix('.json').unlink(missing_ok=True)
