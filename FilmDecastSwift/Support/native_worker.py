"""Local JSON-lines transport for the native SwiftUI workbench. No web server."""
import base64
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import traceback
import tempfile
import argparse
from html.parser import HTMLParser
from native_runtime import configure_threads

configure_threads()

ROOT = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(ROOT))
DATA_ROOT = Path(os.environ.get('NM_DATA_ROOT', ROOT))
os.environ.setdefault('NEGATIVEMASTER_ARCHIVE_DIR', str(DATA_ROOT / 'archive_data'))
with contextlib.redirect_stdout(sys.stderr):
    import gui
    import decast
    import numpy as np

gui.SETTINGS_DIR = str(DATA_ROOT / 'settings')
decast.PRESET_DIR = str(DATA_ROOT / 'presets')
from native_preview import PreviewCache
_preview_cache = PreviewCache()
_preview_mode = False
_preview_side = 1500
_preview_key = None
_full_shape = None
_decode_params = {}
_shared_load = gui.load_full

def native_load(path, raw_denoise=False, decode_params=None):
    global _preview_key, _full_shape
    params = _decode_params if decode_params is None else decode_params
    if not _preview_mode:
        _preview_key = None
        return _shared_load(path, raw_denoise, params)
    opts = argparse.Namespace(**dict(gui.DEFAULTS, **params))
    opts.raw_denoise = raw_denoise
    key = (_preview_cache.key(path, opts), _preview_side)
    if key == _preview_key and gui.CACHE['path'] == path:
        return
    image, shape = _preview_cache.load(path, opts)
    step = max(1, int(np.ceil(max(image.shape[:2]) / _preview_side)))
    # Fine previews can share the immutable decode; interactive previews own a small buffer.
    prev = image if step == 1 else image[::step, ::step].copy()
    gui.CACHE.update(path=path, full=image, prev=prev, lastP=None,
                     base=None, base_key=None, base_vrect=None,
                     raw_dn=raw_denoise, decode=None, scale=max(prev.shape[:2])/max(shape))
    _full_shape = shape
    _preview_key = key

gui.load_full = native_load
client = gui.app.test_client()

class Controls(HTMLParser):
    """Keep native controls aligned with the shipped sheet editor's options."""
    def __init__(self):
        super().__init__()
        self.pane = ""
        self.label = None
        self.control = None
        self.option = None
        self.fields = []
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "section" and a.get("id", "").startswith("pane-"):
            self.pane = a["id"][5:]
        if tag == "label":
            self.label = []
            self.control = None
        if tag in ("input", "select", "textarea") and a.get("data-config"):
            self.control = dict(key=a["data-config"], pane=self.pane,
                kind="color" if "data-color" in a else ("select" if tag == "select" else a.get("type", "text")),
                min=float(a.get("min", 0)), max=float(a.get("max", 100)), step=float(a.get("step", 1)),
                options=[], boolean=a.get("data-kind") == "boolean")
        if tag == "option" and self.control is not None:
            self.option = dict(value=a.get("value", ""), label="")
    def handle_data(self, data):
        if self.option is not None:
            self.option["label"] += data
        elif self.label is not None:
            self.label.append(data)
    def handle_endtag(self, tag):
        if tag == "option" and self.option is not None:
            self.control["options"].append(self.option)
            self.option = None
        if tag == "label":
            if self.control is not None:
                self.control["title"] = " ".join("".join(self.label or []).split()).replace("自定义", "").strip()
                self.fields.append(self.control)
            self.label = None
            self.control = None

# Cache controls once; no HTML is shown by the native app.
parser = Controls()
parser.feed(client.get('/sheet').get_data(as_text=True))
for f in parser.fields:
    if f['kind'] == 'color':
        f['title'] = {'strip.edgeColor':'边字颜色','strip.color':'片条颜色','background.color':'背景颜色',
                      'background.color2':'第二种颜色','header.color':'横幅底色','header.textColor':'文字颜色'}.get(f['key'],f['key'])


def response_data(response, output=None):
    try:
        if response.is_json:
            data = response.get_json()
            if response.status_code >= 400 or data.get('ok') is False:
                raise ValueError(data.get('error') or data.get('err') or str(data))
            return data
        if response.status_code >= 400:
            raise ValueError('处理失败：' + str(response.status_code))
        if output:
            with open(output, 'wb') as handle:
                for chunk in response.response:
                    handle.write(chunk)
            return {'ok':True,'out':output}
        return {'ok':True,'bytes':base64.b64encode(response.get_data()).decode(),
                'width':response.headers.get('X-Sheet-Width',''),
                'height':response.headers.get('X-Sheet-Height','')}
    finally:
        response.close()


def request(path, body=None, method='POST'):
    return response_data(client.open(path, method=method, json=body))


def adjustments(path):
    for file, xml in ((gui.sidecar_path(path),True),(gui.settings_file(path),False)):
        if os.path.isfile(file):
            text = Path(file).read_text()
            data = gui._xml_to_data(text) if xml else json.loads(text)
            p = dict(gui.DEFAULTS)
            p.update(data.get('P',{}))
            if data.get('geometrySource') == 'auto':
                p['geometry_source'] = 'auto'
            if data.get('cropN'):
                p['crop_rect'] = [data['cropN'][k] for k in ('x0','y0','x1','y1')]
            return dict(params=p, data=data)
    from native_film import fresh_params
    return dict(params=fresh_params(gui.DEFAULTS), data={})


def save_adjustments(path, p, sidecar=False):
    current = adjustments(path)
    if current['data'] and current['params'] == p and (not sidecar or Path(gui.sidecar_path(path)).is_file()):
        return dict(ok=True)
    cr = p.get('crop_rect')
    data = dict(current['data']) if current['data'] else dict(curFmt='free', orient='land')
    data.update(P=p, geometrySource=p.get('geometry_source', 'manual'), cropN=dict(zip(('x0','y0','x1','y1'),cr)) if cr else {})
    target = Path(gui.settings_file(path))
    target.parent.mkdir(parents=True,exist_ok=True)
    tmp = target.with_suffix('.tmp')
    tmp.write_text(json.dumps(data,ensure_ascii=False))
    tmp.replace(target)
    if sidecar:
        target = Path(gui.sidecar_path(path))
        tmp = target.with_suffix('.tmp')
        tmp.write_text(gui._data_to_xml(data,path))
        tmp.replace(target)
    return dict(ok=True)


def restore_reference(params):
    path = params.get('reference_path')
    if params.get('use_match') and path and gui.REF['path'] != path:
        request('/api/loadref',dict(path=path))
    if params.get('use_match') and gui.REF['cdfs'] is None:
        raise ValueError('此照片启用了参照匹配，请先选择原来的参照成片。')


def _render_direct_rgba(params, raw_out):
    """Fast zero-JPEG, zero-Base64 preview path for the native SwiftUI workbench."""
    import decast_accel
    p = dict(params)
    cr = p.get('crop_rect')
    if p.get('denoise'):
        p['denoise'] = max(0.0, round(float(p['denoise']) * gui.CACHE['scale']))
    if p.get('sharpen_radius'):
        p['sharpen_radius'] = max(1.0, float(p['sharpen_radius']) * gui.CACHE['scale'])
    opts = gui.make_opts(p)
    opts.detail_scale = gui.CACHE['scale']
    opts.crop = 0.0
    opts.crop_rect = None
    opts.stats_rect = cr
    bkey = gui._base_cache_key(p, cr)
    if gui.CACHE.get('base') is not None and gui.CACHE.get('base_key') == bkey:
        Pb, vrect = gui.CACHE['base'], gui.CACHE['base_vrect']
    else:
        Pb, vrect = decast.convert_base(gui.CACHE['prev'], opts)
        gui.CACHE.update(base=Pb, base_key=bkey, base_vrect=vrect)
    P = decast.apply_finishing(Pb, opts, vrect)
    step = max(1, int(np.ceil(max(P.shape[:2]) / 500)))
    lastP = P[::step, ::step]
    gui.CACHE['lastP'] = lastP.copy()
    hist = {'ok': True}
    for i, k in enumerate('rgb'):
        h_arr, _ = np.histogram(lastP[..., i].ravel(), bins=gui.HIST_BINS, range=(0.0, 1.0))
        m = float(h_arr.max())
        hist[k] = [round(float(v) / m, 4) if m > 0 else 0.0 for v in h_arr]
    rgba = decast_accel.pack_rgba8(P)
    h, w = rgba.shape[:2]
    target = Path(raw_out)
    tmp = target.with_suffix('.tmp')
    with tmp.open('wb') as stream:
        stream.write(memoryview(rgba))
    os.replace(tmp, target)
    return dict(ok=True, rawOut=str(target), width=int(w), height=int(h),
                histogram=hist, fullWidth=int(_full_shape[1]), fullHeight=int(_full_shape[0]))


def handle(message):
    global _decode_params, _preview_mode, _preview_side
    action = message.get('action','api')
    body = message.get('body',{})
    _preview_mode = action in ('render', 'negative', 'autocrop', 'wbtemp', 'analyze_gamma', 'sample_roll_frame')
    _preview_side = 720 if body.get('interactive') and action == 'render' else 1500
    if action == 'bootstrap':
        from native_sync import catalog
        from native_film import fresh_params
        import camera_tether
        return dict(ok=True, defaults=fresh_params(gui.DEFAULTS), fields=parser.fields,
                    syncGroups=catalog(),
                    rawExtensions=sorted(ext.lstrip(".") for ext in decast.RAW_EXTS),
                    ultrahdrAvailable=bool(decast.find_ultrahdr_app()),
                    gphoto2Available=bool(camera_tether.find_gphoto2()),
                    sheetDefaults=json.loads((Path(__file__).parent/'sheet-defaults.json').read_text()),
                    presets=decast.list_presets(), stocks=request('/api/sheet/catalog',method='GET')['stocks'])
    if action == 'adjustments':
        return adjustments(body['path'])
    if action == 'detail':
        from native_detail import render_detail
        restore_reference(body['params'])
        return render_detail(body, gui)
    if action == 'save':
        return save_adjustments(body['path'],body['params'],body.get('sidecar',False))
    if action == 'batch_snapshot':
        from native_batch import snapshot
        token = snapshot(gui, body['path'])[2]
        result = adjustments(body['path'])
        if snapshot(gui, body['path'])[2] != token:
            raise ValueError('读取时照片参数已改变，请重试')
        result['token'] = token
        return result
    if action == 'batch_apply':
        from native_batch import apply
        return apply(gui, DATA_ROOT, body['path'], body['patch'], body['token'], adjustments)
    if action == 'film_apply':
        from native_batch import apply
        if 'emulsion' in body:
            from native_film import emulsion_patch
            patch = emulsion_patch(adjustments(body['path'])['params'], body['emulsion'])
            return apply(gui, DATA_ROOT, body['path'], patch, body['token'], adjustments, emulsion=True)
        if body.get('preset'):
            if gui.bad_preset_name(body['preset']):
                raise ValueError('预设名称无效')
            patch = decast.load_preset(body['preset'])
        else:
            patch = {'mode': body.get('mode')}
        return apply(gui, DATA_ROOT, body['path'], patch, body['token'], adjustments, film=True)
    if action == 'sync_apply':
        from native_batch import apply
        from native_sync import patch_for, fields_patch, orientation_patch
        patch = ({'geometry_source':'manual'} if 'operation' in body else (fields_patch(body['fields'], body['source'], adjustments(body['path'])['params'], gui.DEFAULTS)
                 if body.get('fields') else patch_for(body.get('groups'), body.get('source'), gui.DEFAULTS)))
        if 'operation' in body:
            patch = orientation_patch(adjustments(body['path'])['params'], body['operation'])
        return apply(gui, DATA_ROOT, body['path'], patch, body['token'], adjustments, sync=True)
    if action == 'batch_restore':
        from native_batch import restore
        return restore(gui, DATA_ROOT, body['undo_id'], adjustments)
    if action == 'analyze_gamma':
        import conversion_advisor
        p = body['params']
        _decode_params = p
        gui.load_full(body['path'], p.get('raw_denoise', False))
        # Use the same decode and film-base coordinates as the displayed preview.
        opts = dict(vars(gui.make_opts(p)))
        if opts.get('base_rect'):
            opts['base_rect'] = [v * gui.CACHE['scale'] for v in opts['base_rect']]
        report = conversion_advisor.analyze_frame(gui.CACHE['prev'], opts, respect_finishing=True)
        return dict(ok=True, report=report)
    if action == 'sample_roll_frame':
        import conversion_advisor
        p = body.get('params') or {}
        _decode_params = p
        gui.load_full(body['path'], p.get('raw_denoise', False))
        opts = dict(vars(gui.make_opts(p)))
        return conversion_advisor.sample_roll_frame(gui.CACHE['prev'], opts)
    if action == 'calibrate_roll_base':
        import conversion_advisor
        return conversion_advisor.calibrate_roll_base(body.get('samples') or [])
    if action == 'prefetch':
        paths = body.get('paths') or []
        p = body.get('params') or {}
        opts = argparse.Namespace(**dict(gui.DEFAULTS, **p))
        warmed = 0
        for path in paths[:3]:
            try:
                if os.path.isfile(path):
                    _preview_cache.load(path, opts)
                    warmed += 1
            except Exception:
                pass
        return dict(ok=True, warmed=warmed)
    if action == 'render':
        p = body['params']
        _decode_params = p
        restore_reference(p)
        gui.load_full(body['path'],p.get('raw_denoise',False))
        raw_out = body.get('raw_out')
        if raw_out:
            return _render_direct_rgba(p, raw_out)
        result = request('/api/render',p)
        result['histogram'] = request('/api/hist',method='GET')
        result['fullWidth'] = int(_full_shape[1])
        result['fullHeight'] = int(_full_shape[0])
        if body.get('include_negative', True):
            result['negative'] = request('/api/render',dict(p,negative_preview=True))['bytes']
        return result
    if action == 'negative':
        p = body['params']
        _decode_params = p
        gui.load_full(body['path'], p.get('raw_denoise', False))
        return request('/api/render', dict(p, negative_preview=True))
    if action == 'thumbnail':
        from PIL import Image
        with client.get('/api/sheet/thumb/'+body['job']+'/'+str(body['id'])) as response:
            if response.status_code != 200:
                raise ValueError('排版缩略图已失效，请重新载入项目。')
            with Image.open(io.BytesIO(response.get_data())) as image:
                image.thumbnail((160,160),Image.Resampling.LANCZOS)
                buf=io.BytesIO();image.convert('RGB').save(buf,'JPEG',quality=85)
        return dict(bytes=base64.b64encode(buf.getvalue()).decode())
    if action == 'autocrop':
        _decode_params = body
        gui.load_full(body['path'],body.get('raw_denoise',False))
        return request('/api/autocrop',body)
    if action == 'wbtemp':
        _decode_params = body
        gui.load_full(body['path'],body.get('raw_denoise',False))
        return request('/api/wbtemp',body)
    if action == 'frame':
        from PIL import Image
        from contact_sheet import _cover
        image = Image.open(io.BytesIO(client.get('/api/sheet/thumb/'+body['job']+'/'+str(body['id'])).get_data()))
        ratio = {'3:2':1.5,'4:3':4/3,'1:1':1,'original':1.5}.get(body.get('ratio'),1.5)
        result = _cover(image,(1200,round(1200/ratio)),body.get('override'),body.get('fit','contain'))
        buf=io.BytesIO();result.save(buf,'PNG')
        return dict(ok=True,bytes=base64.b64encode(buf.getvalue()).decode())
    if action == 'export_log':
        from archive_index import write_export_log
        log = write_export_log(body['items'], body['directory'], gui.settings_file)
        return dict(ok=True, log=str(log))
    if action == 'camera_detect':
        import camera_tether
        return camera_tether.detect_cameras(release_lock=bool(body.get('release_lock', True)))
    if action == 'camera_status':
        import camera_tether
        return camera_tether.get_camera_status(port=body.get('port'))
    if action == 'camera_capture_bracket':
        import camera_tether
        return camera_tether.capture_dual_bracket(
            output_dir=body['output_dir'],
            prefix=str(body.get('prefix') or 'Scan'),
            base_shutter=body.get('base_shutter') or None,
            delta_ev=float(body.get('delta_ev', 3.0)),
            settle_sec=float(body.get('settle_sec', 0.35)),
            auto_merge=bool(body.get('auto_merge', True)),
            align=bool(body.get('align', True)),
            port=body.get('port') or None,
        )
    if action == 'merge_dual_exposure':
        import hdr_merge
        return hdr_merge.merge_dual_exposure_files(
            body['path_a'],
            body['path_b'],
            body['out'],
            align=bool(body.get('align', True)),
            raw_denoise=bool(body.get('raw_denoise', False)),
            no_camera_wb=bool(body.get('no_camera_wb', False)),
            no_autorotate=bool(body.get('no_autorotate', False)),
            input_gamma=str(body.get('input_gamma', 'srgb')),
        )
    if action == 'export':
        p = body['params']
        restore_reference(p)
        out = Path(body['out'])
        if out.resolve() == Path(body['path']).resolve():
            raise ValueError('导出位置不能覆盖原始照片。')
        opts = gui.make_opts(p)
        image,_ = decast.load_image(body['path'],opts)
        opts.stats_rect = None
        is_hdr = bool(body.get('hdr', False))
        # A failed encoder must not leave a partial image or overwrite another export.
        fd, temp_path = tempfile.mkstemp(prefix='.nm-export-', suffix=out.suffix, dir=out.parent)
        os.close(fd)
        try:
            if is_hdr:
                sdr, hdr_lin = decast.convert_negative_hdr(image, opts, headroom_ev=float(body.get('hdr_headroom', 2.0)))
                decast.save_ultrahdr_jpeg(sdr, hdr_lin, temp_path, quality=int(body.get('quality', 92)), resize=int(body.get('resize', 0)))
            else:
                result = decast.convert_negative(image,opts)
                decast.save_image(result,temp_path,int(body.get('bits',16)),quality=int(body.get('quality',92)),resize=int(body.get('resize',0)))
            if out.suffix.lower() in ('.jpg','.jpeg'):
                decast.copy_exif_best_effort(body['path'],temp_path)
            if body.get('overwrite', True):
                os.replace(temp_path, out)
            else:
                os.link(temp_path, out)  # Atomic no-clobber publish, even if the name was taken during encoding.
        finally:
            Path(temp_path).unlink(missing_ok=True)
        return dict(ok=True,out=str(out),hdr=is_hdr)
    if action == 'api':
        path = message['path']
        if not path.startswith('/api/'):
            raise ValueError('不支持的处理操作')
        with contextlib.ExitStack() as stack:
            headers = {'X-NegativeMaster-Archive':'1'} if path.startswith('/api/archive/') else {}
            files = message.get('files')
            if files:
                data = dict(body)
                for key,path_on_disk in files.items():
                    data[key] = (stack.enter_context(open(path_on_disk,'rb')),Path(path_on_disk).name)
                response = client.open(path,method=message.get('method','POST'),data=data,headers=headers)
            else:
                response = client.open(path,method=message.get('method','POST'),json=body if message.get('method','POST')!='GET' else None,headers=headers)
            result = response_data(response,message.get('output'))
            if path.startswith('/api/sheet/job/'):
                job = gui.app.blueprints['sheet'].sheet_jobs.get(path.rsplit('/',1)[-1],{})
                result['backgroundFile'] = job.get('background') or ''
            return result
    raise ValueError('未知操作：'+action)

if __name__ == '__main__':
    for line in sys.stdin:
        try:
            with contextlib.redirect_stdout(sys.stderr):
                result = handle(json.loads(line))
            reply = dict(ok=True,result=result)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            reply = dict(ok=False,error=str(exc))
        try:
            sys.stdout.write(json.dumps(reply,ensure_ascii=False,allow_nan=False)+'\n')
            sys.stdout.flush()
        except BrokenPipeError:
            # The native window closed while a preview was finishing.
            sys.stdout = open(os.devnull, 'w')
            break
