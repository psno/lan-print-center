"""
Hermes 8082 打印中心 API (rebuilt 2026-12-28)
- 上传即用 PyMuPDF/LibreOffice/Pillow 可靠转换为规范 PDF，失败返回明确错误
- Arch 侧完成所有版面预处理（A4/A3、单双面、方向、缩放、页码、小册子、海报、黑白）
- 最终 PDF 渲染为 PNG 页并封装为 HERMES-GDI-PAGES-v1 容器，经 CUPS raw 队列 -> 18081 /print -> Windows GDI 打印
- 不包括客户端传入的 file_path，一律按服务端 file_id 查表
- CUPS 任务状态使用 IPP 正确映射与 requested_attributes=['all']
"""
import fcntl
import json
import os
import re
import subprocess
import time
import uuid
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, UploadFile, File, Form, HTTPException, Body
from fastapi.responses import FileResponse, Response

router = APIRouter(prefix='/api', tags=['printing'])

BASE = Path(os.environ.get('PRINT_CENTER_BASE', str(Path(__file__).resolve().parent)))
UPLOAD_DIR = Path(os.environ.get('PRINT_UPLOAD_DIR', str(BASE / 'data' / 'uploads')))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
REGISTRY_FILE = UPLOAD_DIR / 'registry.json'
JOBS_FILE = UPLOAD_DIR / 'jobs.json'
WORKER_PY = Path(os.environ.get('PRINT_WORKER_PY', str(BASE / 'pdf_worker.py')))
PYTHON_SYS = os.environ.get('PRINT_WORKER_PYTHON', '/usr/bin/python3')
HERMES_TOKEN = os.environ.get('HERMES_USB_BRIDGE_TOKEN', 'CHANGE_ME_INTERNAL_TOKEN')
A3_CAPABLE = set(x.strip() for x in os.environ.get('PRINT_A3_QUEUES', 'PRINTER_A3').split(',') if x.strip())
A4_CAPABLE = set(x.strip() for x in os.environ.get('PRINT_A4_QUEUES', 'PRINTER_A4').split(',') if x.strip())
HOST_A = os.environ.get('PRINT_HOST_A', 'CLIENT_HOST_A')
HOST_B = os.environ.get('PRINT_HOST_B', 'CLIENT_HOST_B')
WINDOWS_PRINTER_NAMES = {
    k.strip(): v.strip()
    for k, v in (x.split('=', 1) for x in os.environ.get(
        'PRINT_WINDOWS_NAMES', 'PRINTER_A4=YOUR_PRINTER_B,PRINTER_A3=YOUR_PRINTER_A'
    ).split(',') if '=' in x)
}
MAX_UPLOAD_BYTES = 50 * 1024 * 1024

PAPER_SIZES = {'A3', 'A4', 'A5', 'B5', 'Letter', 'Legal', '16K'}
IPP_STATES = {
    3: ('等待中', 'secondary'),
    4: ('已暂停', 'warning'),
    5: ('处理中', 'warning'),
    6: ('处理暂停', 'warning'),
    7: ('已取消', 'secondary'),
    8: ('已中止/失败', 'danger'),
    9: ('已完成', 'success'),
}


def load_json(path, default):
    for _ in range(5):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                fcntl.flock(f.fileno(), fcntl.LOCK_SH)
                return json.load(f)
        except FileNotFoundError:
            return default
        except (json.JSONDecodeError, OSError):
            time.sleep(0.05)
    return default


def save_json(path, data):
    tmp = str(path) + '.tmp.' + uuid.uuid4().hex[:6]
    with open(tmp, 'w', encoding='utf-8') as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, str(path))


def run_worker(req, timeout=240):
    try:
        p = subprocess.run([PYTHON_SYS, str(WORKER_PY)],
                           input=json.dumps(req, ensure_ascii=False),
                           text=True, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail='PDF 处理超时（%d秒）' % timeout)
    try:
        res = json.loads(p.stdout.strip())
    except Exception:
        raise HTTPException(status_code=500, detail='PDF 处理进程异常: %s' % (p.stderr or p.stdout)[-400:])
    if not res.get('ok'):
        raise HTTPException(status_code=400, detail=res.get('error', 'PDF 处理失败'))
    return res


def get_cups_connection():
    try:
        import cups
        return cups.Connection()
    except Exception as e:
        raise HTTPException(status_code=503, detail='CUPS 连接失败: %s' % e)


def get_registry():
    return load_json(REGISTRY_FILE, {})


def get_jobs_log():
    return load_json(JOBS_FILE, [])


def record_job(entry):
    items = get_jobs_log()
    items = [x for x in items if str(x.get('job_id')) != str(entry['job_id'])]
    items.append(entry)
    items = items[-200:]
    save_json(JOBS_FILE, items)


def safe_original_name(name):
    return (name or 'untitled').replace('\\', '/').split('/')[-1][:180]


@router.get('/printers')
async def list_printers():
    conn = get_cups_connection()
    printers = conn.getPrinters()
    result = []
    for name, info in printers.items():
        uri = info.get('device-uri', '')
        state = info.get('printer-state', 0)
        result.append({
            'name': name,
            'display_name': WINDOWS_PRINTER_NAMES.get(name, name),
            'description': info.get('printer-info', '') or name,
            'location': info.get('printer-location', ''),
            'state': state,
            'state_text': {3: '空闲', 4: '打印中', 5: '已停止'}.get(state, '未知'),
            'is_default': bool(info.get('printer-is-default', False)),
            'uri': uri,
            'make_model': info.get('printer-make-and-model', ''),
            'supports_a3': name in A3_CAPABLE or (HOST_A in uri),
            'supports_duplex': name in (A3_CAPABLE | A4_CAPABLE),
            'hermes_target': HOST_B if HOST_B in uri else (HOST_A if HOST_A in uri else ''),
        })
    result.sort(key=lambda x: x['name'])
    return {'printers': result}


@router.get('/jobs')
async def list_jobs(completed: bool = False, limit: int = 50):
    """真实 CUPS 任务状态（IPP 映射），过滤空记录并合并本地任务元数据。"""
    conn = get_cups_connection()
    which = 'completed' if completed else 'not-completed'
    try:
        jobs = conn.getJobs(which_jobs=which, limit=limit, requested_attributes=['all'])
    except Exception as e:
        raise HTTPException(status_code=503, detail='读取 CUPS 任务失败: %s' % e)
    local = {str(x.get('job_id')): x for x in get_jobs_log()}
    result = []
    for job_id, info in jobs.items():
        state = info.get('job-state', 0)
        if not isinstance(state, int) or state < 3:
            continue
        uri = info.get('job-printer-uri') or info.get('printer-uri') or ''
        printer = uri.rsplit('/', 1)[-1] if uri else ''
        meta = local.get(str(job_id), {})
        title = (info.get('job-name') or info.get('document-name-supplied')
                 or meta.get('title') or ('任务 #%s' % job_id))
        st_text, st_color = IPP_STATES.get(state, ('未知', 'secondary'))
        result.append({
            'id': job_id,
            'title': title,
            'printer': printer,
            'state': state,
            'state_text': st_text,
            'state_color': st_color,
            'state_reasons': info.get('job-state-reasons', ''),
            'printer_message': info.get('job-printer-state-message', ''),
            'pages': info.get('job-media-sheets-completed') or meta.get('final_pages') or 0,
            'time': info.get('time-at-creation') or meta.get('created_at') or 0,
            'document_format': info.get('document-format', ''),
            'options_summary': meta.get('options_summary', ''),
            'final_pdf_url': meta.get('final_pdf_url', ''),
        })
    result.sort(key=lambda x: x['id'], reverse=True)
    return {'jobs': result}


@router.post('/upload')
async def upload_file(file: UploadFile = File(...)):
    filename = safe_original_name(file.filename)
    ext = Path(filename).suffix.lower()
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail='上传文件为空')
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail='文件超过 50MB 上限')
    file_id = uuid.uuid4().hex[:12]
    raw_path = UPLOAD_DIR / (file_id + ext)
    workdir = UPLOAD_DIR / ('conv_' + file_id)
    raw_path.write_bytes(content)
    try:
        res = run_worker({'command': 'convert', 'source': str(raw_path),
                          'filename': filename, 'workdir': str(workdir)}, timeout=180)
        prev = run_worker({'command': 'preview', 'source': res['canonical_pdf'],
                           'page': 0, 'workdir': str(workdir)}, timeout=60)
    except HTTPException:
        raw_path.unlink(missing_ok=True)
        raise
    except Exception as e:
        raw_path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail='文件转换失败: %s' % e)
    preview_path = workdir / 'preview.png'
    import base64
    preview_path.write_bytes(base64.b64decode(prev['png']))
    rec = {
        'file_id': file_id,
        'original_name': filename,
        'ext': ext,
        'size': len(content),
        'canonical_pdf': res['canonical_pdf'],
        'preview_png': str(preview_path),
        'pages': res['pages'],
        'width_pt': res['width_pt'],
        'height_pt': res['height_pt'],
        'created_at': time.time(),
    }
    reg = get_registry()
    reg[file_id] = rec
    save_json(REGISTRY_FILE, reg)
    size_kb = len(content) / 1024
    return {
        'success': True,
        'file_id': file_id,
        'original_name': filename,
        'ext': ext,
        'size': len(content),
        'size_text': ('%.1f KB' % size_kb) if size_kb < 1024 else ('%.1f MB' % (size_kb / 1024)),
        'pages': res['pages'],
        'need_convert': ext != '.pdf',
        'preview_url': '/api/preview/' + file_id,
        'download_url': '/api/source/' + file_id,
    }


def lookup_file(file_id):
    reg = get_registry()
    rec = reg.get(file_id)
    if not rec or not Path(rec.get('canonical_pdf', '')).is_file():
        raise HTTPException(status_code=404, detail='文件不存在或已过期，请重新上传 (file_id=%s)' % file_id)
    return rec


@router.get('/preview/{file_id}')
async def preview_file(file_id: str):
    rec = lookup_file(file_id)
    p = Path(rec.get('preview_png', ''))
    if not p.is_file():
        raise HTTPException(status_code=404, detail='预览图不存在')
    return FileResponse(str(p), media_type='image/png')


def _preview_dir(token):
    if not re.fullmatch(r'[0-9a-f]{8,32}', token or ''):
        raise HTTPException(status_code=400, detail='无效的预览标识')
    return UPLOAD_DIR / ('preview_' + token)


@router.get('/preview-page/{token}/{idx}')
async def preview_page(token: str, idx: int):
    """读取 prepare 生成的真实出纸页面 PNG（与 GDI 容器同源）。"""
    p = _preview_dir(token) / ('preview_page_%03d.png' % idx)
    if not p.is_file():
        raise HTTPException(status_code=404, detail='预览页不存在')
    return FileResponse(str(p), media_type='image/png', headers={'Cache-Control': 'no-cache'})


@router.get('/preview-final/{token}')
async def preview_final_pdf(token: str):
    """下载与出纸同源的最终 PDF（打印前核对缩放/拼版/方向）。"""
    p = _preview_dir(token) / 'final.pdf'
    if not p.is_file():
        raise HTTPException(status_code=404, detail='最终 PDF 不存在')
    return FileResponse(str(p), media_type='application/pdf',
                        filename='print-preview-%s.pdf' % token)


def _build_print_opts(rec, win_printer, copies, paper_size, orientation, duplex,
                      color, pages_range, scale, layout, booklet_subset,
                      poster_grid, poster_overlap, poster_marks, marker):
    title = rec['original_name']
    if marker:
        title = title + ' [' + marker[:40] + ']'
    return {
        'printer': win_printer,
        'copies': copies,
        'paper_size': paper_size,
        'orientation': orientation,
        'duplex': duplex,
        'color': color,
        'pages_range': pages_range,
        'scale': scale,
        'layout': layout,
        'booklet_subset': booklet_subset,
        'poster_grid': poster_grid,
        'poster_overlap': poster_overlap,
        'poster_marks': poster_marks,
        'marker': marker,
        'title': title,
    }


@router.post('/real-preview')
async def real_preview(payload: dict = Body(...)):
    """提交前真实预览：跑与 /print 完全相同的 prepare，返回真实出纸页 PNG + 最终 PDF。

    返回 token，打印时传 preview_token 即可复用同一份版面，保证所见即所打。
    """
    rec = lookup_file(str(payload.get('file_id', '')))
    opts_in = payload.get('options') or {}
    paper_size = str(opts_in.get('paper_size', 'A4'))
    if paper_size not in PAPER_SIZES:
        raise HTTPException(status_code=400, detail='不支持的纸张: %s' % paper_size)
    printer = str(opts_in.get('printer') or '')
    if paper_size == 'A3' and printer and printer not in A3_CAPABLE:
        raise HTTPException(status_code=400, detail='%s 不支持 A3 纸张，请选择支持 A3 的打印机' % printer)
    win_printer = WINDOWS_PRINTER_NAMES.get(printer, '')
    opts = _build_print_opts(
        rec, win_printer,
        int(opts_in.get('copies', 1) or 1), paper_size,
        str(opts_in.get('orientation', 'portrait')),
        bool(opts_in.get('duplex', False)), bool(opts_in.get('color', True)),
        str(opts_in.get('pages_range', '') or ''), float(opts_in.get('scale', 0) or 0),
        str(opts_in.get('layout', 'normal')), str(opts_in.get('booklet_subset', 'all')),
        str(opts_in.get('poster_grid', '2x2')), float(opts_in.get('poster_overlap', 0) or 0),
        bool(opts_in.get('poster_marks', True)), str(opts_in.get('marker', '') or ''),
    )
    token = uuid.uuid4().hex[:16]
    token_dir = _preview_dir(token)
    token_dir.mkdir(parents=True, exist_ok=True)
    try:
        res = run_worker({'command': 'prepare', 'source': rec['canonical_pdf'],
                          'options': opts, 'workdir': str(token_dir)}, timeout=240)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail='版面预处理失败: %s' % e)
    import shutil
    for i, src in enumerate(res.get('preview_pngs', [])):
        dst = token_dir / ('preview_page_%03d.png' % i)
        if Path(src).resolve() != dst.resolve() and Path(src).is_file():
            shutil.copyfile(src, str(dst))
    final_pdf = token_dir / 'final.pdf'
    if Path(res.get('final_pdf', '')).is_file() and Path(res['final_pdf']).resolve() != final_pdf.resolve():
        shutil.copyfile(res['final_pdf'], str(final_pdf))
    meta_out = {
        'final_pages': res['pages'],
        'sheet_size': [res['sheet_width_pt'], res['sheet_height_pt']],
        'orientation': res['orientation'],
    }
    (token_dir / 'preview_meta.json').write_text(
        json.dumps(meta_out, ensure_ascii=False), encoding='utf-8')
    return {
        'ok': True,
        'token': token,
        **meta_out,
        'preview_urls': ['/api/preview-page/%s/%d' % (token, i)
                         for i in range(res['pages'])],
        'final_pdf_url': '/api/preview-final/%s' % token,
    }


@router.get('/source/{file_id}')
async def download_source(file_id: str):
    rec = lookup_file(file_id)
    return FileResponse(rec['canonical_pdf'], media_type='application/pdf',
                        filename=Path(rec['original_name']).stem + '.pdf')


@router.get('/final/{job_id}')
async def download_final(job_id: int):
    for item in get_jobs_log():
        if str(item.get('job_id')) == str(job_id):
            p = Path(item.get('final_pdf_path', ''))
            if p.is_file():
                return FileResponse(str(p), media_type='application/pdf', filename=p.name)
    raise HTTPException(status_code=404, detail='该任务的最终 PDF 不存在')


@router.post('/summary')
async def summarize_options(payload: dict = Body(...)):
    rec = lookup_file(str(payload.get('file_id', '')))
    opts = payload.get('options') or {}
    res = run_worker({'command': 'summary', 'source': rec['canonical_pdf'],
                      'options': opts, 'workdir': str(UPLOAD_DIR)}, timeout=60)
    return res


@router.post('/print')
async def submit_print(
    file_id: str = Form(...),
    printer: str = Form(...),
    copies: int = Form(1),
    paper_size: str = Form('A4'),
    orientation: str = Form('portrait'),
    duplex: bool = Form(False),
    color: bool = Form(True),
    pages_range: str = Form(''),
    scale: float = Form(0),
    layout: str = Form('normal'),
    booklet_subset: str = Form('all'),
    poster_grid: str = Form('2x2'),
    poster_overlap: float = Form(0),
    poster_marks: bool = Form(True),
    marker: str = Form(''),
    preview_token: str = Form(''),
    file_path: str = Form(''),
    original_name: str = Form(''),
):
    """提交打印：file_path / original_name 仅兼容旧前端，绝不使用客户端路径。"""
    conn = get_cups_connection()
    printers = conn.getPrinters()
    if printer not in printers:
        raise HTTPException(status_code=404, detail='打印机不存在: %s' % printer)
    cups_uri = printers[printer].get('device-uri', '')
    win_printer = WINDOWS_PRINTER_NAMES.get(printer, '')
    import urllib.request
    for host in re.findall(r'\b\d+\.\d+\.\d+\.\d+\b', cups_uri):
        try:
            import cups as _cups
            req = urllib.request.Request('http://%s:18081/health' % host,
                                         headers={'X-Hermes-Token': HERMES_TOKEN})
            with urllib.request.urlopen(req, timeout=3) as r:
                info = json.loads(r.read().decode('utf-8'))
                if info.get('printer'):
                    win_printer = info['printer']
                    break
        except Exception:
            continue
    if not win_printer:
        raise HTTPException(status_code=503, detail='无法确定 %s 对应的 Windows 打印机名' % printer)
    if paper_size not in PAPER_SIZES:
        raise HTTPException(status_code=400, detail='不支持的纸张: %s' % paper_size)
    if paper_size == 'A3' and printer not in A3_CAPABLE:
        raise HTTPException(status_code=400, detail='%s 不支持 A3 纸张，请选择支持 A3 的打印机' % printer)
    rec = lookup_file(file_id)
    opts = _build_print_opts(
        rec, win_printer, copies, paper_size, orientation, duplex, color,
        pages_range, scale, layout, booklet_subset, poster_grid,
        poster_overlap, poster_marks, marker)
    # 复用真实预览已生成的版面容器：保证打印结果与预览严格是同一批 PNG
    preview_dir = None
    pmeta = None
    if re.fullmatch(r'[0-9a-f]{8,32}', preview_token or ''):
        cand = UPLOAD_DIR / ('preview_' + preview_token)
        cand_bin = cand / 'hermes_gdi.bin'
        cand_meta = cand / 'preview_meta.json'
        if cand_bin.is_file() and cand_meta.is_file():
            try:
                pmeta = json.loads(cand_meta.read_text(encoding='utf-8'))
                preview_dir = cand
            except Exception:
                pmeta = None
    if preview_dir is not None:
        res = {
            'container_path': str(preview_dir / 'hermes_gdi.bin'),
            'final_pdf': str(preview_dir / 'final.pdf'),
            'pages': int(pmeta.get('final_pages', 1)) * int(opts['copies']),
            'sheet_width_pt': pmeta.get('sheet_size', [0, 0])[0],
            'sheet_height_pt': pmeta.get('sheet_size', [0, 0])[1],
            'orientation': pmeta.get('orientation', opts['orientation']),
        }
    else:
        workdir = UPLOAD_DIR / ('job_' + file_id + '_' + uuid.uuid4().hex[:8])
        try:
            res = run_worker({'command': 'prepare', 'source': rec['canonical_pdf'],
                              'options': opts, 'workdir': str(workdir)}, timeout=240)
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail='版面预处理失败: %s' % e)
    cups_opts = {
        'copies': '1',
        'media': paper_size,
        'orientation-requested': '4' if res['orientation'] == 'landscape' else '3',
        'sides': 'two-sided-long-edge' if duplex else 'one-sided',
        'print-color-mode': 'color' if color else 'monochrome',
        'job-name': opts['title'],
    }
    try:
        job_id = conn.printFile(printer, res['container_path'], opts['title'], cups_opts)
    except Exception as e:
        raise HTTPException(status_code=500, detail='CUPS 提交失败: %s' % e)
    summary_bits = ['%s' % paper_size, '横向' if res['orientation'] == 'landscape' else '纵向',
                    '双面' if duplex else '单面', '彩色' if color else '黑白', '%d份' % copies]
    if pages_range:
        summary_bits.append('页:' + pages_range)
    if scale:
        summary_bits.append('缩放:%d%%' % int(scale))
    if layout == 'booklet':
        summary_bits.append('小册子:' + booklet_subset)
    elif layout == 'poster':
        summary_bits.append('海报:' + poster_grid)
    record_job({
        'job_id': job_id,
        'title': opts['title'],
        'printer': printer,
        'file_id': file_id,
        'original_name': rec['original_name'],
        'options': opts,
        'options_summary': ' / '.join(summary_bits),
        'final_pages': res['pages'],
        'sheet_size': [res['sheet_width_pt'], res['sheet_height_pt']],
        'final_pdf_path': res['final_pdf'],
        'final_pdf_url': '/api/final/%d' % job_id,
        'created_at': time.time(),
    })
    return {
        'success': True,
        'job_id': job_id,
        'printer': printer,
        'title': opts['title'],
        'final_pages': res['pages'],
        'sheet_size': [res['sheet_width_pt'], res['sheet_height_pt']],
        'orientation': res['orientation'],
        'options_summary': ' / '.join(summary_bits),
        'final_pdf_url': '/api/final/%d' % job_id,
        'message': '打印任务已提交到 %s (CUPS #%d)' % (printer, job_id),
    }


@router.post('/cancel-job')
async def cancel_job(job_id: int = Form(...)):
    conn = get_cups_connection()
    try:
        conn.cancelJob(job_id)
        return {'success': True, 'message': '任务 %s 已取消' % job_id}
    except Exception as e:
        raise HTTPException(status_code=500, detail='取消失败: %s' % e)


@router.get('/scanners')
async def list_scanners():
    try:
        result = subprocess.run(['scanimage', '-L'], capture_output=True, text=True, timeout=10)
        scanners = []
        for line in result.stdout.strip().split('\n'):
            if '`' in line and "'" in line:
                device = line.split('`')[1].split("'")[0]
                desc = line.split("'")[1].strip('() ')
                scanners.append({'device': device, 'description': desc})
        return {'scanners': scanners}
    except FileNotFoundError:
        return {'scanners': [], 'error': 'SANE 未安装，请安装 sane 包'}
    except Exception as e:
        return {'scanners': [], 'error': str(e)}


@router.post('/scan')
async def scan_document(
    device: str = Form(''),
    resolution: int = Form(300),
    color_mode: str = Form('color'),
    format: str = Form('pdf'),
):
    if not device:
        result = subprocess.run(['scanimage', '-L'], capture_output=True, text=True, timeout=10)
        if not result.stdout.strip():
            raise HTTPException(status_code=404, detail='未找到扫描仪设备')
        device = result.stdout.split('`')[1].split("'")[0]
    scan_id = uuid.uuid4().hex[:8]
    ext = 'png' if format == 'png' else 'pdf'
    output_path = str(UPLOAD_DIR / ('scan_' + scan_id + '.' + ext))
    cmd = ['scanimage', '-d', device, '--resolution', str(resolution),
           '--format', 'png' if format == 'png' else 'pdf']
    if color_mode == 'gray':
        cmd.extend(['--mode', 'Gray'])
    elif color_mode == 'lineart':
        cmd.extend(['--mode', 'Lineart'])
    try:
        with open(output_path, 'wb') as f:
            result = subprocess.run(cmd, stdout=f, capture_output=True, timeout=120)
        if result.returncode != 0:
            raise HTTPException(status_code=500, detail='扫描失败: %s' % result.stderr.decode('utf-8', 'replace')[:200])
        return {'success': True, 'scan_id': scan_id, 'path': output_path,
                'format': ext, 'download_url': '/api/download/scan_%s.%s' % (scan_id, ext)}
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=500, detail='扫描超时（120秒）')


@router.get('/download/{filename}')
async def download_file(filename: str):
    name = Path(filename).name
    file_path = UPLOAD_DIR / name
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail='文件不存在')
    return FileResponse(str(file_path), filename=name)


@router.post('/cleanup')
async def cleanup_uploads(max_age_seconds: int = Form(7200)):
    now = time.time()
    count = 0
    reg = get_registry()
    changed = False
    for fid, rec in list(reg.items()):
        if now - rec.get('created_at', now) > max_age_seconds:
            reg.pop(fid, None)
            changed = True
    if changed:
        save_json(REGISTRY_FILE, reg)
    for f in UPLOAD_DIR.iterdir():
        if f.is_file() and now - f.stat().st_mtime > max_age_seconds:
            f.unlink(missing_ok=True)
            count += 1
        elif f.is_dir() and now - f.stat().st_mtime > max_age_seconds:
            import shutil
            shutil.rmtree(f, ignore_errors=True)
            count += 1
    return {'cleaned': count, 'registry_entries': len(reg)}


@router.get('/health')
async def health():
    conn = get_cups_connection()
    return {'ok': True, 'printers': len(conn.getPrinters()), 'worker': str(WORKER_PY)}
