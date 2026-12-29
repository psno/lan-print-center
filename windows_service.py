# -*- coding: utf-8 -*-
r"""Hermes 常驻打印服务（Win10 公共电脑，开机自启）。

链路：
  Arch 8082 打印中心 → CUPS(自定义 backend) → HTTP POST 本机 18081 → Out-Printer/Print Verb → 富士 Apeos 2350
  Arch 18080 控制桥（target=CLIENT_ID_A）→ 同样触发本服务或直接执行 PowerShell

日志：C:\HermesPrintService\service.log
"""
import http.client
import http.server
import json
import os
import platform
import subprocess
import threading
import time
import traceback
import io, uuid, urllib.request, urllib.parse, zipfile

BASE = os.path.dirname(os.path.abspath(__file__))
# Win7 + Python 3.8: socket.getfqdn() 会触发 LookupError: unknown encoding: idna
import socket
socket.getfqdn = lambda name=None: name or "localhost"
# 单实例锁：避免被桥任务重复启动导致多路抢单
import msvcrt
_LOCK_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "service.lock")
try:
    _LOCK_FH = open(_LOCK_PATH, "a+")
    msvcrt.locking(_LOCK_FH.fileno(), msvcrt.LK_NBLCK, 1)
except Exception:
    import sys
    sys.exit(0)
LOG = os.path.join(BASE, "service.log")
ARCH = "CONTROLLER_HOST"
PORT = 18080
TOKEN = "CHANGE_ME_INTERNAL_TOKEN"
PRINTER = "YOUR_PRINTER_A"
CLIENT_ID = os.environ.get("COMPUTERNAME", platform.node())
LOCAL_PORT = 18081
try:
    from hermes_gdi_print import print_gdi_pages
except Exception:
    print_gdi_pages = None


def log(msg):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(LOG, "a", encoding="utf-8", errors="replace") as f:
            f.write(line + "\n")
    except Exception:
        pass



def _doc_ext(data):
    if data[:5] == b"%PDF-": return ".pdf"
    if data[:4] == b"PK\x03\x04":
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
            names = set(z.namelist())
            if "word/document.xml" in names: return ".docx"
            if "xl/workbook.xml" in names: return ".xlsx"
            if "ppt/presentation.xml" in names: return ".pptx"
            if "mimetype" in names:
                mt = z.read("mimetype").decode("utf-8", "ignore")
                if "wordprocessingml" in mt: return ".odt"
                if "spreadsheetml" in mt: return ".ods"
                if "presentationml" in mt: return ".odp"
        except Exception:
            pass
        return ""
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1": return ".doc"
    if data[:8] == b"\x89PNG\r\n\x1a\n": return ".png"
    if data[:2] == b"\xff\xd8": return ".jpg"
    if data[:4] == b"GIF8": return ".gif"
    if data[:2] == b"BM": return ".bmp"
    return ""

def forward_to_8082(data, printer, query=""):
    """Word/PDF/图片原始字节：交给 Arch 8082 转换、排版，再经 CUPS 回到本地 GDI 打印。"""
    ext = _doc_ext(data)
    if not ext:
        return None
    queue = "PRINTER_A3" if "FUJI" in printer.upper() else "PRINTER_A4"
    params = urllib.parse.parse_qs(query or "")
    paper = (params.get("paper") or ["A4"])[0]
    orientation = (params.get("orientation") or ["portrait"])[0]
    duplex = "true" if (params.get("duplex") or ["0"])[0].lower() in ("1", "true", "yes") else "false"
    layout = (params.get("layout") or ["normal"])[0]
    color = "false" if (params.get("color") or ["1"])[0].lower() in ("0", "false", "gray") else "true"
    boundary = "----Hermes8082" + uuid.uuid4().hex
    fname = "hermes_%d%s" % (int(time.time()), ext)
    parts = [("--" + boundary + "\r\n").encode(),
             ("Content-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\n" % fname).encode(),
             b"Content-Type: application/octet-stream\r\n\r\n", data,
             ("\r\n--" + boundary + "--\r\n").encode()]
    body = b"".join(parts)
    req = urllib.request.Request("http://%s:8082/printing/api/upload" % ARCH, data=body,
                                 headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    with urllib.request.urlopen(req, timeout=240) as r:
        up = json.loads(r.read().decode("utf-8"))
    fid = up["file_id"]
    form = urllib.parse.urlencode({"file_id": fid, "printer": queue, "copies": "1",
        "paper_size": paper, "orientation": orientation, "duplex": duplex, "color": color,
        "layout": layout, "marker": ""}).encode("utf-8")
    req2 = urllib.request.Request("http://%s:8082/printing/api/print" % ARCH, data=form,
                                  headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req2, timeout=300) as r:
        resp = json.loads(r.read().decode("utf-8"))
    log("FORWARD8082 ext=%s queue=%s paper=%s duplex=%s layout=%s file=%s -> job=%s pages=%s" % (ext, queue, paper, duplex, layout, fid, resp.get("job_id"), resp.get("final_pages")))
    return {"exit_code": 0 if resp.get("success") else 1, "stdout": "8082 job %s" % resp.get("job_id"), "stderr": "", "forwarded": True, "queue": queue, "job_id": resp.get("job_id")}

def print_bytes(data, printer=PRINTER, query=""):
    """按内容类型打印：PDF 走 Shell Print 谓词，其余按文本走 Out-Printer。"""
    if print_gdi_pages is not None and data.startswith(b"HERMES-GDI-PAGES-v1\n"):
        return print_gdi_pages(data, PRINTER, BASE, log)
    try:
        fwd = forward_to_8082(data, printer, query)
        if fwd is not None:
            return fwd
    except Exception as e:
        log("FORWARD8082 EXC: " + traceback.format_exc()[-400:])
        return {"exit_code": -1, "stderr": "8082 forward failed: %r" % e}
    is_pdf = data[:5] == b"%PDF-"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        if is_pdf:
            path = os.path.join(BASE, "job_%d.pdf" % int(time.time() * 1000))
            with open(path, "wb") as f:
                f.write(data)
            cmd = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                   "Start-Process -FilePath '%s' -Verb Print" % path]
        else:
            text = data.decode("utf-8", errors="replace")
            safe = text.replace("'@", "'+@")
            cmd = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                   "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                   "@'\n" + safe + "\n'@ | Out-Printer -Name '" + printer + "'"]
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             creationflags=flags)
        out, err = p.communicate(timeout=90)
        log("PRINT rc=%s pdf=%s bytes=%d err=%s" % (
            p.returncode, is_pdf, len(data), err.decode("gbk", "replace")[:200]))
        return {"exit_code": p.returncode, "stderr": err.decode("gbk", "replace")}
    except Exception as e:
        log("PRINT EXC: " + traceback.format_exc()[-300:])
        return {"exit_code": -1, "stderr": repr(e)}


def print_text(text, printer=PRINTER):
    return print_bytes(text.encode("utf-8"), printer)


def http_req(method, path, body=None, timeout=25, extra_headers=None):
    conn = http.client.HTTPConnection(ARCH, PORT, timeout=timeout)
    headers = {"X-Hermes-Token": TOKEN}
    if extra_headers:
        headers.update(extra_headers)
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    conn.request(method, path, body=data, headers=headers)
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8", errors="replace")
    conn.close()
    return resp.status, raw


def poll_headers():
    return {"X-Client-Id": CLIENT_ID, "X-Host": CLIENT_ID,
            "X-Admin": "True", "X-Busy": "0"}


class LocalHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        if self.headers.get("X-Hermes-Token") != TOKEN:
            self.send_response(401); self.end_headers(); return
        n = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(n)
        split = urllib.parse.urlsplit(self.path)
        if split.path == "/print":
            res = print_bytes(body, PRINTER, split.query)
        elif self.path == "/print-text":
            try:
                obj = json.loads(body.decode("utf-8"))
                res = print_text(obj.get("text", ""), obj.get("printer", PRINTER))
            except Exception:
                res = print_text(body.decode("utf-8", errors="replace"))
        else:
            self.send_response(404); self.end_headers(); return
        out = json.dumps(res, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self):
        if self.path == "/health":
            out = json.dumps({"ok": True, "host": CLIENT_ID, "printer": PRINTER}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
        else:
            self.send_response(404); self.end_headers()

    def log_message(self, fmt, *args):
        pass


def exec_ps(cmd):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        p = subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive",
                              "-ExecutionPolicy", "Bypass", "-Command", cmd],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             creationflags=flags)
        out, err = p.communicate(timeout=120)
        return {"exit_code": p.returncode,
                "stdout": out.decode("utf-8", errors="replace"),
                "stderr": err.decode("gbk", "replace")}
    except Exception as e:
        return {"exit_code": -1, "stdout": "", "stderr": repr(e)}


def bridge_loop():
    while True:
        try:
            st, raw = http_req("GET", "/poll", extra_headers=poll_headers())
            if st == 204:
                time.sleep(1)
                continue
            if st != 200:
                log("POLL status %s %s" % (st, raw[:200]))
                time.sleep(3)
                continue
            job = json.loads(raw)
            job_id = job["id"]
            cmd = job["command"]
            s = cmd.strip()
            if s.startswith("{"):
                try:
                    obj = json.loads(s)
                    if "print" in obj:
                        res = print_text(obj["print"], obj.get("printer", PRINTER))
                    else:
                        res = exec_ps(cmd)
                except Exception:
                    res = exec_ps(cmd)
            else:
                res = exec_ps(cmd)
            http_req("POST", "/result", {"id": job_id, "result": res}, timeout=30)
            log("JOB %s done rc=%s" % (job_id, res.get("exit_code")))
        except Exception:
            log("LOOP ERR " + traceback.format_exc()[-400:])
            time.sleep(3)


if __name__ == "__main__":
    log("=== Hermes Print Service v2 START client=%s printer=%s ===" % (CLIENT_ID, PRINTER))
    threading.Thread(target=bridge_loop, daemon=True).start()
    srv = http.server.ThreadingHTTPServer(("0.0.0.0", LOCAL_PORT), LocalHandler)
    log("HTTP listening on 0.0.0.0:%d /print /print-text /health" % LOCAL_PORT)
    srv.serve_forever()
