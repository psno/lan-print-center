#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""Hermes 8082 PDF worker (runs under system python3 with PyMuPDF/Pillow/reportlab).
Commands (JSON on stdin, JSON on stdout):
  convert : source file -> canonical printable PDF
  preview : canonical PDF -> first-page PNG
  prepare : canonical PDF + options -> final PDF + GDI container + preview PNG
  summary : canonical PDF + options -> dry-run page count / sheet size
"""
import base64
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pymupdf
from PIL import Image, ImageOps, ImageSequence

MAGIC = b'HERMES-GDI-PAGES-v1\n'
PAPER = {
    'A3': (841.89, 1190.55),
    'A4': (595.28, 841.89),
    'A5': (419.53, 595.28),
    'B5': (498.90, 708.66),
    'Letter': (612.0, 792.0),
    'Legal': (612.0, 1008.0),
    '16K': (454.0, 640.0),
}
OFFICE_TYPES = {'.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx',
                '.odt', '.ods', '.odp', '.rtf', '.html', '.htm'}
TEXT_TYPES = {'.txt', '.csv', '.md', '.log'}
IMAGE_TYPES = {'.png', '.jpg', '.jpeg', '.gif', '.bmp', '.tiff', '.tif', '.webp'}
SUPPORTED = set(PAPER) if False else (OFFICE_TYPES | TEXT_TYPES | IMAGE_TYPES | {'.pdf'})


def fail(msg):
    raise RuntimeError(msg)


def paper_dims(name, orientation='portrait'):
    w, h = PAPER.get(name, PAPER['A4'])
    if orientation == 'landscape':
        return (max(w, h), min(w, h))
    return (min(w, h), max(w, h))


def check_pdf(path):
    try:
        doc = pymupdf.open(path)
    except Exception as e:
        fail('PDF 文件损坏或无法打开: %s' % str(e)[:160])
    if doc.needs_pass:
        if not doc.authenticate(''):
            fail('PDF 已加密，需要密码，无法打印')
    if doc.page_count < 1:
        fail('PDF 没有可打印页面')
    return doc


def convert_text(path, out_pdf):
    raw = Path(path).read_bytes()
    text = None
    for enc in ('utf-8-sig', 'gb18030', 'utf-16', 'big5', 'latin-1'):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        fail('无法识别文本编码')
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    lines = text.split('\n')
    w, h = PAPER['A4']
    doc = pymupdf.open()
    margin = 42
    fontsize = 11
    # Approximate usable character width for CJK font
    max_units = int((w - 2 * margin) / (fontsize * 0.52))
    def units(s):
        return sum(1.0 if ord(ch) > 127 else 0.55 for ch in s)
    wrapped = []
    for line in lines:
        if not line.strip():
            wrapped.append('')
            continue
        cur = ''
        cur_u = 0.0
        for ch in line:
            u = 1.0 if ord(ch) > 127 else 0.55
            if cur_u + u > max_units and cur:
                wrapped.append(cur)
                cur, cur_u = '', 0.0
            cur += ch
            cur_u += u
        if cur:
            wrapped.append(cur)
    line_h = fontsize * 1.55
    per_page = max(1, int((h - 2 * margin) / line_h))
    for i in range(0, len(wrapped), per_page):
        page = doc.new_page(width=w, height=h)
        chunk = wrapped[i:i + per_page]
        y = margin + fontsize
        for s in chunk:
            if s:
                page.insert_text((margin, y), s, fontsize=fontsize, fontname='china-s')
            y += line_h
    if doc.page_count == 0:
        doc.new_page(width=w, height=h)
    doc.save(out_pdf, garbage=4, deflate=True)
    doc.close()


def convert_images(path, out_pdf, ext):
    try:
        im = Image.open(path)
    except Exception as e:
        fail('图片无法打开: %s' % str(e)[:160])
    frames = []
    try:
        for frame in ImageSequence.Iterator(im):
            f = ImageOps.exif_transpose(frame.convert('RGBA'))
            bg = Image.new('RGB', f.size, (255, 255, 255))
            bg.paste(f, mask=f.split()[3])
            frames.append(bg)
    except Exception as e:
        fail('图片解析失败: %s' % str(e)[:160])
    if not frames:
        fail('图片没有有效帧')
    tmp_doc = pymupdf.open()
    for img in frames:
        buf = io.BytesIO()
        img.save(buf, format='PDF', resolution=150.0)
        d = pymupdf.open(stream=buf.getvalue(), filetype='pdf')
        tmp_doc.insert_pdf(d)
        d.close()
    # Normalize to A4 portrait, centered with small margin
    w, h = PAPER['A4']
    out = pymupdf.open()
    for i in range(tmp_doc.page_count):
        page = out.new_page(width=w, height=h)
        src = tmp_doc[i]
        scale = min((w - 24) / src.rect.width, (h - 24) / src.rect.height)
        rw, rh = src.rect.width * scale, src.rect.height * scale
        rect = pymupdf.Rect((w - rw) / 2, (h - rh) / 2, (w + rw) / 2, (h + rh) / 2)
        page.show_pdf_page(rect, tmp_doc, i)
    out.save(out_pdf, garbage=4, deflate=True)
    out.close()
    tmp_doc.close()


def convert_office(path, out_pdf, ext):
    uid = uuid.uuid4().hex[:10]
    work = Path(tempfile.mkdtemp(prefix='hermes_lo_' + uid + '_'))
    profile = work / 'profile'
    home = work / 'home'
    home.mkdir(exist_ok=True)
    src = work / ('input' + ext)
    shutil.copyfile(path, src)
    env = os.environ.copy()
    env['HOME'] = str(home)
    env['LANG'] = 'C.UTF-8'
    cmd = [
        'libreoffice', '--headless', '--nologo', '--nodefault', '--norestore',
        '--nofirststartwizard',
        '-env:UserInstallation=file://' + str(profile),
        '--convert-to', 'pdf', '--outdir', str(work), str(src),
    ]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=150, env=env)
    except subprocess.TimeoutExpired:
        shutil.rmtree(work, ignore_errors=True)
        fail('LibreOffice 转换超时（150秒），请检查文件是否过大或需要密码')
    try:
        if p.returncode != 0:
            fail('LibreOffice 转换失败 (rc=%s): %s' % (
                p.returncode, (p.stderr or p.stdout).strip()[-300:]))
        generated = work / 'input.pdf'
        if not generated.exists() or generated.stat().st_size < 100:
            fail('LibreOffice 未生成有效 PDF: %s' % ((p.stdout or p.stderr).strip()[-300:] or '空输出'))
        check_pdf(str(generated))
        shutil.copyfile(str(generated), out_pdf)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def convert_file(src, filename, workdir):
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED:
        fail('不支持的文件格式: %s' % (ext or '(无扩展名)'))
    import zipfile
    head = Path(src).read_bytes()[:16]
    if ext in {'.docx', '.xlsx', '.pptx', '.odt', '.ods', '.odp'}:
        if not zipfile.is_zipfile(src):
            fail('文件损坏：%s 不是有效的 Office 文档（缺少 ZIP 结构）' % ext)
        with zipfile.ZipFile(src) as z:
            names = z.namelist()
            if '[Content_Types].xml' not in names and 'mimetype' not in names:
                fail('文件损坏：%s 缺少 Office 内容描述' % ext)
    elif ext in {'.doc', '.xls', '.ppt'}:
        if not head.startswith(b'\xd0\xcf\x11\xe0'):
            fail('文件损坏：%s 不是有效的旧版 Office 文档' % ext)
    elif ext == '.rtf' and not head.startswith(b'{\\rtf'):
        fail('文件损坏：不是有效的 RTF 文档')
    elif ext in {'.html', '.htm'} and (b'<' not in Path(src).read_bytes()[:4096]):
        fail('文件损坏：不是有效的 HTML 文档')
    out_pdf = str(Path(workdir) / 'canonical.pdf')
    if ext == '.pdf':
        check_pdf(src)
        shutil.copyfile(src, out_pdf)
    elif ext in TEXT_TYPES:
        convert_text(src, out_pdf)
    elif ext in IMAGE_TYPES:
        convert_images(src, out_pdf, ext)
    elif ext in OFFICE_TYPES:
        convert_office(src, out_pdf, ext)
    doc = check_pdf(out_pdf)
    info = {'pages': doc.page_count, 'width_pt': round(doc[0].rect.width, 2), 'height_pt': round(doc[0].rect.height, 2)}
    doc.close()
    return out_pdf, info


def parse_range(text, total):
    if not text or not str(text).strip():
        return list(range(total))
    s = str(text).strip().replace('，', ',').replace('－', '-').replace('—', '-')
    result = []
    seen = set()
    for part in s.split(','):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r'(\d+)\s*-\s*(\d+)', part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a < 1 or b > total or a > b:
                fail('页码范围 %s 超出有效范围 1-%d' % (part, total))
            for n in range(a, b + 1):
                if n - 1 not in seen:
                    seen.add(n - 1); result.append(n - 1)
        elif re.fullmatch(r'\d+', part):
            n = int(part)
            if n < 1 or n > total:
                fail('页码 %d 超出有效范围 1-%d' % (n, total))
            if n - 1 not in seen:
                seen.add(n - 1); result.append(n - 1)
        else:
            fail('页码范围格式错误: %s（示例: 1-5,8）' % part)
    if not result:
        fail('页码范围为空')
    return result


def fit_page(dst, src_doc, src_idx, w, h, scale_pct=0):
    """Place one source page onto a dst page of size (w,h), auto-rotating to orientation."""
    page = dst.new_page(width=w, height=h)
    sp = src_doc[src_idx]
    sw, sh = sp.rect.width, sp.rect.height
    rot = 0
    # Rotate portrait content for landscape target (and vice versa) if it improves fit
    if (w > h) != (sw > sh):
        rot = 90
        sw, sh = sh, sw
    k = min(w / sw, h / sh)
    if scale_pct and scale_pct > 0:
        k = k * (scale_pct / 100.0)
    rw, rh = sw * k, sh * k
    rect = pymupdf.Rect((w - rw) / 2, (h - rh) / 2, (w + rw) / 2, (h + rh) / 2)
    if rot:
        # show_pdf_page rotates source clockwise; swap rect dims to match rotated aspect
        rect = pymupdf.Rect((w - rh) / 2, (h - rw) / 2, (w + rh) / 2, (h + rw) / 2)
    page.show_pdf_page(rect, src_doc, src_idx, rotate=rot)
    return page


def build_logical_pages(src_doc, indices, w, h, scale_pct):
    dst = pymupdf.open()
    for i in indices:
        fit_page(dst, src_doc, i, w, h, scale_pct)
    return dst


def build_booklet(logical, paper_name, orientation, subset):
    """Saddle-stitch imposition: 2 logical pages per physical side."""
    # Booklet base is A4 portrait (or smaller paper) so sheet fits A3 landscape
    base_w, base_h = PAPER['A4']
    if paper_name in ('A5', 'B5', '16K'):
        base_w, base_h = PAPER[paper_name]
    sheet_w, sheet_h = base_w * 2, base_h
    n = logical.page_count
    pad = (-n) % 4
    n2 = n + pad
    sides = n2 // 2
    out = pymupdf.open()
    def blank():
        p = out.new_page(width=base_w, height=base_h)
        return p
    for s in range(sides):
        if subset == 'odd' and s % 2 == 1:
            continue
        if subset == 'even' and s % 2 == 0:
            continue
        sheet = out.new_page(width=sheet_w, height=sheet_h)
        left_idx = n2 - 1 - 2 * s
        right_idx = 2 * s
        left_rect = pymupdf.Rect(0, 0, base_w, base_h)
        right_rect = pymupdf.Rect(base_w, 0, base_w * 2, base_h)
        if left_idx < n:
            sheet.show_pdf_page(left_rect, logical, left_idx)
        if right_idx < n:
            sheet.show_pdf_page(right_rect, logical, right_idx)
    return out, (sheet_w, sheet_h), sides


def build_poster(logical, cols, rows, overlap_mm, marks, sheet_w, sheet_h):
    out = pymupdf.open()
    ov = overlap_mm * 72.0 / 25.4
    for pi in range(logical.page_count):
        sp = logical[pi]
        pw, ph = sp.rect.width, sp.rect.height
        for r in range(rows):
            for c in range(cols):
                x0 = max(0, c * pw / cols - ov / 2)
                x1 = min(pw, (c + 1) * pw / cols + ov / 2)
                y0 = max(0, r * ph / rows - ov / 2)
                y1 = min(ph, (r + 1) * ph / rows + ov / 2)
                clip = pymupdf.Rect(x0, y0, x1, y1)
                cw, ch = clip.width, clip.height
                page = out.new_page(width=sheet_w, height=sheet_h)
                k = min(sheet_w / cw, sheet_h / ch)
                rw, rh = cw * k, ch * k
                rect = pymupdf.Rect((sheet_w - rw) / 2, (sheet_h - rh) / 2,
                                    (sheet_w + rw) / 2, (sheet_h + rh) / 2)
                page.show_pdf_page(rect, logical, pi, clip=clip)
                if marks:
                    page.insert_text((8, 16), 'P%d R%dC%d' % (pi + 1, r + 1, c + 1),
                                     fontsize=8, fontname='helv', color=(0.7, 0.1, 0.1))
    return out


def duplicate_pages(doc, copies, booklet_duplex=False):
    if copies <= 1:
        return doc
    out = pymupdf.open()
    n = doc.page_count
    for c in range(copies):
        out.insert_pdf(doc)
        if booklet_duplex and n % 2 == 1:
            out.new_page(width=doc[0].rect.width, height=doc[0].rect.height)
    return out


def grayscale_pdf(src_pdf, dst_pdf):
    if not shutil.which('gs'):
        shutil.copyfile(src_pdf, dst_pdf)
        return False
    cmd = ['gs', '-q', '-dNOPAUSE', '-dBATCH', '-sDEVICE=pdfwrite',
           '-sColorConversionStrategy=Gray', '-dProcessColorModel=/DeviceGray',
           '-dCompatibilityLevel=1.4', '-sOutputFile=' + dst_pdf, src_pdf]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if p.returncode != 0 or not os.path.exists(dst_pdf):
        shutil.copyfile(src_pdf, dst_pdf)
        return False
    return True


def render_pngs(doc, color, dpi=150, marker=''):
    cs = pymupdf.csRGB if color else pymupdf.csGRAY
    pngs = []
    for i in range(doc.page_count):
        page = doc[i]
        if marker:
            label = ('%s  |  sheet %d/%d' % (marker, i + 1, doc.page_count))[:120]
            page.insert_text((14, page.rect.height - 12), label,
                             fontsize=7, fontname='helv', color=(0.4, 0.4, 0.4))
        pix = page.get_pixmap(dpi=dpi, colorspace=cs, alpha=False)
        pngs.append(pix.tobytes('png'))
    return pngs


def prepare(canon_path, opts, workdir):
    paper = opts.get('paper_size', 'A4')
    if paper not in PAPER:
        fail('不支持的纸张: %s' % paper)
    orientation = opts.get('orientation', 'portrait')
    if orientation not in ('portrait', 'landscape'):
        fail('不支持的方向: %s' % orientation)
    layout = opts.get('layout', 'normal')
    if layout not in ('normal', 'booklet', 'poster', 'twocol'):
        fail('不支持的排版模式: %s' % layout)
    copies = int(opts.get('copies', 1) or 1)
    if copies < 1 or copies > 99:
        fail('份数必须在 1 到 99 之间')
    scale_pct = float(opts.get('scale', 0) or 0)
    if scale_pct != 0 and (scale_pct < 30 or scale_pct > 300):
        fail('缩放比例必须在 30%% 到 300%% 之间，或选择适应页面')
    color = bool(opts.get('color', True))
    duplex = bool(opts.get('duplex', False))
    marker = str(opts.get('marker', '') or '')[:100]
    src = check_pdf(canon_path)
    indices = parse_range(opts.get('pages_range', ''), src.page_count)
    base_w, base_h = paper_dims(paper, orientation)
    if layout == 'booklet':
        # Booklet logical pages are A4 portrait (or selected smaller paper), then imposed on 2x sheet
        bw, bh = PAPER['A4'] if paper not in ('A5', 'B5', '16K') else PAPER[paper]
        logical = build_logical_pages(src, indices, bw, bh, scale_pct)
        subset = opts.get('booklet_subset', 'all')
        if subset not in ('all', 'odd', 'even'):
            fail('小册子面选择错误: %s' % subset)
        final, (fw, fh), sides = build_booklet(logical, paper, orientation, subset)
        final = duplicate_pages(final, copies, booklet_duplex=(subset == 'all' and duplex))
    elif layout == 'poster':
        grid = opts.get('poster_grid', '2x2')
        m = re.fullmatch(r'([1-4])x([1-4])', str(grid))
        if not m:
            fail('海报分割格数错误: %s' % grid)
        cols, rows = int(m.group(1)), int(m.group(2))
        overlap = float(opts.get('poster_overlap', 0) or 0)
        if overlap < 0 or overlap > 30:
            fail('海报重叠毫米数必须在 0 到 30 之间')
        logical = build_logical_pages(src, indices, base_w, base_h, scale_pct)
        final = build_poster(logical, cols, rows, overlap, bool(opts.get('poster_marks', True)), base_w, base_h)
        final = duplicate_pages(final, copies)
    elif layout == 'twocol':
        # 双栏拼版：每张 A3 横向纸放 2 个 A4 纵向逻辑页（左列、右列），双面短边翻页
        lw, lh = PAPER['A4']
        logical = build_logical_pages(src, indices, lw, lh, scale_pct)
        sw, sh = PAPER['A3'][1], PAPER['A3'][0]  # A3 landscape
        final = pymupdf.open()
        n = logical.page_count
        sides = (n + 1) // 2
        for s in range(sides):
            page = final.new_page(width=sw, height=sh)
            i0 = s * 2
            if i0 < n:
                page.show_pdf_page(pymupdf.Rect(0, 0, lw, lh), logical, i0)
            if i0 + 1 < n:
                page.show_pdf_page(pymupdf.Rect(lw, 0, lw * 2, lh), logical, i0 + 1)
        if duplex and final.page_count % 2 == 1:
            final.new_page(width=sw, height=sh)
        final = duplicate_pages(final, copies)
    else:
        final = build_logical_pages(src, indices, base_w, base_h, scale_pct)
        final = duplicate_pages(final, copies)
        fw, fh = base_w, base_h
    raw_pdf = str(Path(workdir) / 'final_raw.pdf')
    final.save(raw_pdf, garbage=4, deflate=True)
    final.close()
    final_pdf = str(Path(workdir) / 'final.pdf')
    if not color:
        grayscale_pdf(raw_pdf, final_pdf)
    else:
        shutil.copyfile(raw_pdf, final_pdf)
    out_doc = check_pdf(final_pdf)
    fw, fh = out_doc[0].rect.width, out_doc[0].rect.height
    pngs = render_pngs(out_doc, color, dpi=150 if max(fw, fh) <= 900 else 130, marker=marker)
    out_doc.close()
    # 写盘真实版面 PNG：预览与 Windows GDI 容器使用同一批字节
    preview_files = []
    for i, png in enumerate(pngs):
        p = str(Path(workdir) / ('preview_page_%03d.png' % i))
        Path(p).write_bytes(png)
        preview_files.append(p)
    if fw > fh:
        meta_w, meta_h, meta_orient = fh, fw, 'landscape'
    else:
        meta_w, meta_h, meta_orient = fw, fh, 'portrait'
    meta = {
        'printer': opts.get('printer', ''),
        'paper': paper,
        'width_pt': round(meta_w, 2),
        'height_pt': round(meta_h, 2),
        'orientation': meta_orient,
        'duplex': duplex,
        'color': color,
        'copies': 1,
        'title': str(opts.get('title', 'Hermes Print'))[:120],
        'png_lengths': [len(p) for p in pngs],
    }
    mj = json.dumps(meta, ensure_ascii=False).encode('utf-8')
    container = MAGIC + struct.pack('<I', len(mj)) + mj + b''.join(pngs)
    container_path = str(Path(workdir) / 'hermes_gdi.bin')
    Path(container_path).write_bytes(container)
    return {
        'final_pdf': final_pdf,
        'container_path': container_path,
        'container_bytes': len(container),
        'pages': len(pngs),
        'sheet_width_pt': round(fw, 2),
        'sheet_height_pt': round(fh, 2),
        'orientation': meta_orient,
        'preview_png': base64.b64encode(pngs[0]).decode('ascii'),
        'preview_pngs': preview_files,
        'final_pdf': final_pdf,
        'meta': meta,
    }


def main():
    req = json.loads(sys.stdin.read())
    cmd = req.get('command')
    workdir = req.get('workdir') or tempfile.mkdtemp(prefix='hermes_pdf_')
    Path(workdir).mkdir(parents=True, exist_ok=True)
    try:
        if cmd == 'convert':
            pdf, info = convert_file(req['source'], req['filename'], workdir)
            out = {'ok': True, 'canonical_pdf': pdf, **info}
        elif cmd == 'preview':
            doc = check_pdf(req['source'])
            pno = min(int(req.get('page', 0)), doc.page_count - 1)
            pix = doc[pno].get_pixmap(dpi=100, colorspace=pymupdf.csRGB, alpha=False)
            out = {'ok': True, 'pages': doc.page_count, 'png': base64.b64encode(pix.tobytes('png')).decode('ascii')}
            doc.close()
        elif cmd == 'prepare':
            out = {'ok': True, **prepare(req['source'], req.get('options', {}), workdir)}
        elif cmd == 'summary':
            doc = check_pdf(req['source'])
            indices = parse_range(req.get('options', {}).get('pages_range', ''), doc.page_count)
            copies = int(req.get('options', {}).get('copies', 1) or 1)
            layout = req.get('options', {}).get('layout', 'normal')
            if layout == 'booklet':
                n = len(indices)
                n2 = n + ((-n) % 4)
                sides = n2 // 2
                subset = req.get('options', {}).get('booklet_subset', 'all')
                shown = sides if subset == 'all' else (sides + 1) // 2
                pages = shown * copies
                bw, bh = PAPER['A4'] if req.get('options', {}).get('paper_size') not in ('A5', 'B5', '16K') else PAPER[req.get('options', {}).get('paper_size')]
                size = (round(bw * 2), round(bh))
            elif layout == 'poster':
                g = req.get('options', {}).get('poster_grid', '2x2')
                cols, rows = [int(x) for x in g.split('x')]
                pages = len(indices) * cols * rows * copies
                w, h = paper_dims(req.get('options', {}).get('paper_size', 'A4'), req.get('options', {}).get('orientation', 'portrait'))
                size = (round(w), round(h))
            elif layout == 'twocol':
                countsides = (len(indices) + 1) // 2
                if bool(req.get('options', {}).get('duplex')) and countsides % 2 == 1:
                    countsides += 1
                pages = countsides * copies
                w, h = PAPER['A3'][1], PAPER['A3'][0]
                size = (round(w), round(h))
            else:
                pages = len(indices) * copies
                w, h = paper_dims(req.get('options', {}).get('paper_size', 'A4'), req.get('options', {}).get('orientation', 'portrait'))
                size = (round(w), round(h))
            out = {'ok': True, 'source_pages': doc.page_count, 'selected_pages': len(indices), 'final_sheets': pages, 'sheet_size_pt': size}
            doc.close()
        else:
            fail('未知命令: %s' % cmd)
    except Exception as e:
        import traceback
        out = {'ok': False, 'error': str(e), 'trace': traceback.format_exc()[-600:]}
    sys.stdout.write(json.dumps(out, ensure_ascii=False))


if __name__ == '__main__':
    main()
