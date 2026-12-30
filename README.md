# LAN Print Center — 浏览器打印中心

让**没有网络打印能力、USB 直连在老式 Windows 电脑上的打印机**，通过内网上一台 Linux 主机变成全内网可用的 Web 打印中心。浏览器上传 PDF/Office/图片/文本，选纸张、单双面、方向、拼版、黑白、页码范围，然后由 Windows 端 GDI 精确出纸。

> 仅面向**局域网 / 内网**使用；不包含任何公网暴露、云存储或账号体系。

## 它解决什么问题

学校、小公司里常见的组合：Win7 / Win10 老电脑 + USB 直连打印机（只能本机打印，驱动老旧，没有网络端口）。本方案把排版放在 Linux 侧、把出纸放在连接打印机的 Windows 侧，中间用 CUPS raw 队列 + 轻量级 HTTP 服务衔接，不需要更换打印机或驱动。

```
浏览器 ──HTTP──> Linux 主机（本服务）
                   ├─ 上传转换 / 排版（PyMuPDF + Pillow + LibreOffice + gs）
                   ├─ 渲染为 150dpi PNG 页 → 封装 HERMES-GDI-PAGES-v1 容器
                   └─ CUPS raw 队列 → hermes 后端（按 DEVICE_URI 的 IP 路由）
                                        │
                                        ▼ HTTP POST /print
                        Windows 老电脑 C:\HermesPrintService（18081）
                                        │ .NET System.Drawing.Printing
                                        ▼
                             USB 直连的本地打印机
```

双击双面由请求参数逐任务控制：`duplex=true` → `PrinterSettings.Duplex = Vertical`（A4 纵向=长边翻页，A3 横向=短边翻页）；`duplex=false` → 显式 `Simplex`。**不修改打印机全局默认设置**。

## 与 usb-lan-bridge 的关系

本仓库**独立可用**：Windows 出纸端自带安装脚本和开机自启，不依赖 USB 桥即可部署。
若同时部署 [usb-lan-bridge](https://github.com/psno/usb-lan-bridge)，则可以用 U 盘代理远程操作那台 Windows 老电脑（装补丁、查日志、重启服务），两个人配合更省事。

## 功能

- 上传：PDF / DOCX / XLSX / PPTX / ODT / RTF / HTML / TXT / CSV / PNG / JPG / BMP 等，损坏文件返回明确 400
- 排版：A3/A4/A5/B5/Letter/Legal/16K、横竖版、缩放、页码范围、黑白(gs)、多份
- 高级版式：双栏 A3 拼版（`twocol`，每张 A3 横向排 2 个 A4 纵向页）、骑马订小册子（`booklet`）、海报分割（`poster`）
- 预览：上传后首页预览、按当前选项实时生成**真实打印预览**（逐面 PNG + 最终 PDF，与 GDI 出纸同源）、提交前摘要
- 任务：CUPS 状态正确映射、任务列表、取消任务
- 扫描：可选 SANE 扫描（需硬件支持）
- Hermes 直接打印：`POST 18081 /print` 收到 PDF/Office/图片时自动转发到 Linux 侧走同一条链路

## 快速开始

### 1. Linux 侧依赖

```bash
sudo apt install python3-pip python3-cups cups libreoffice ghostscript sane-utils
pip install fastapi uvicorn python-multipart pymupdf pillow
```

### 2. 配置

复制 `.env.example` 为 `.env` 并按实际环境修改；`server.py` 也可直接通过环境变量配置：

| 变量 | 含义 | 默认 |
|---|---|---|
| `HERMES_USB_BRIDGE_TOKEN` | 与 Windows 端共享的内网 token | `CHANGE_ME_INTERNAL_TOKEN` |
| `PRINT_HOST_A` | Windows 电脑 A 的 IP | `CLIENT_HOST_A` |
| `PRINT_HOST_B` | Windows 电脑 B 的 IP | `CLIENT_HOST_B` |
| `PRINT_WINDOWS_NAMES` | CUPS 队列名=Windows 本地打印机名，逗号分隔 | `PRINTER_A4=YOUR_PRINTER_B,PRINTER_A3=YOUR_PRINTER_A` |
| `PRINT_A3_QUEUES` | 支持 A3 的 CUPS 队列名，逗号分隔 | `PRINTER_A3` |
| `PRINT_UPLOAD_DIR` | 上传与作业数据目录 | `./data/uploads` |
| `PRINT_WORKER_PY` | PDF 工作进程路径 | `./pdf_worker.py` |
| `BIND_HOST` / `BIND_PORT` | 监听地址与端口 | `0.0.0.0` / `8082` |

### 3. 配置 CUPS 队列

把 `cups-backend-hermes` 复制到 `/usr/lib/cups/backend/hermes` 并 `chmod 755`；按 `PRINT_HOST_A/B` 设置环境变量或直接在 backend 中写死目标 IP（仅限可信内网）。示例：

```bash
sudo lpadmin -p PRINTER_A4 -E -v hermes://${PRINT_HOST_B}/PRINTER_A4 -P /usr/share/cups/model/raw.ppd
sudo lpadmin -p PRINTER_A3 -E -v hermes://${PRINT_HOST_A}/PRINTER_A3 -P /usr/share/cups/model/raw.ppd
```

### 4. 启动 Web 服务

```bash
python3 server.py
# 打开 http://<linux-host>:8082/
```

### 5. Windows 侧安装出纸端

把 `windows_service.py`（Win10）或 `windows_service_win7.py`（Win7）、`windows_gdi_print.py`、`py38/` 运行时、`restart_service.ps1` 一起拷到目标机，右键管理员运行 `PATCH_WIN10.bat` 或 `PATCH_WIN7.bat`。脚本会备份旧服务、部署 v3 GDI 模块、通过计划任务 `HermesPrintService` 重启并自检 `18081/health`。

> 注意 `windows_service.py` 顶部的 `ARCH`、`TOKEN`、`PRINTER` 需改成你的 Linux 主机地址、token 和该机本地打印机名称。

## 真实打印预览

上传后的首页缩略图只反映源文件；选项变化（纸张/方向/缩放/单双面/拼版/黑白/页码）会触发 `POST /api/real-preview`，跑与 `/api/print` 完全相同的 `prepare`，返回每面 PNG 与最终 PDF。预览图就是 `HERMES-GDI-PAGES-v1` 容器里送往 Windows GDI 的那批 PNG，因此缩放、拼版、方向所见即所打；提交打印时带上 `preview_token` 可直接复用同一份版面容器。

## 维护纪律（踩过的坑）

- **双面不要用 `SupportedDuplexes` 判断**：很多老驱动该列表为空，直接赋值 `Duplex.Vertical` / `Simplex` 才有效。
- **不要用 `Set-PrintConfiguration` 改打印机全局默认**：会搞乱队列 / WorkOffline。
- **不要把 JS 写进模板的 `extra_js`**：独立页面已内联；若集成到既有 Jinja 模板，务必放在 `{% block scripts %}` 内。
- **GDI 模块保持一致**：仓库里的 `windows_gdi_print.py` 与目标 Windows 的 `C:\HermesPrintService\hermes_gdi_print.py` 内容必须相同（`Force flip around` / `Explicit simplex` 两处标记都在）。
- **判断出纸成功不能只看 rc=0**：必须查 `C:\HermesPrintService\service.log` 中的 `GDI PRINT rc=0 ... duplex=True/False paper=A3/A4` 与 `Get-PrintJob` 的 `PagesPrinted`。
- **测试打印带唯一 marker，且 ≤1 张纸/项**。

## 安全边界

- 仅绑定内网，不开放公网端口；`18081` 仅监听可信网段。
- token 通过 `X-Hermes-Token` 校验；**占位符 `CHANGE_ME_INTERNAL_TOKEN` 无法启动服务**，必须通过 `HERMES_USB_BRIDGE_TOKEN` 设置强随机值。
- 上传目录按 `file_id` 查表，不信任客户端传入的文件路径；`cleanup` 接口可定期清理过期上传。

## License

MIT
