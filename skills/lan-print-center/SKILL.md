---
name: lan-print-center
description: 部署或排障基于 Linux CUPS + Windows GDI 的内网老式打印机共享打印中心。当用户提到老打印机联网、USB 打印机共享、浏览器打印中心、双面出纸异常、CUPS hermes 后端或 18081 打印服务时触发。
metadata:
  origin: community
---

# LAN Print Center 运维技能

让 USB 直连在老式 Windows 电脑上的打印机，通过内网 Linux 主机提供 Web 打印中心。
项目地址：https://github.com/psno/lan-print-center

## 架构速记

```
浏览器 → Linux:8082 (上传/转换/排版)
          → pdf_worker.py 渲染 150dpi PNG → HERMES-GDI-PAGES-v1 容器
          → CUPS raw 队列 + hermes 后端（按 DEVICE_URI 的 IP 路由）
          → Windows:18081 /print → .NET PrintDocument → 本地打印机
```

## 部署顺序

1. Linux 侧安装 `cups python3-cups libreoffice ghostscript` 与 `fastapi uvicorn python-multipart pymupdf pillow`。
2. 按 `.env.example` 配置 `PRINT_HOST_A/B`、`PRINT_WINDOWS_NAMES`、`HERMES_USB_BRIDGE_TOKEN`。
3. 复制 `cups-backend-hermes` 到 `/usr/lib/cups/backend/hermes` 并 `chmod 755`，用 `lpadmin` 建 raw 队列。
4. `python3 server.py` 启动 8082。
5. Windows 侧拷 `windows_service.py` / `windows_service_win7.py`、`windows_gdi_print.py`、`restart_service.ps1`、`py38/` 到目标机，管理员运行 `PATCH_WIN10.bat` / `PATCH_WIN7.bat`。
6. 修改 `windows_service.py` 顶部 `ARCH`、`TOKEN`、`PRINTER` 为实际值。

## 排障顺序（实测有效）

1. `curl -H "X-Hermes-Token: <token>" http://<windows-host>:18081/health` → 应返回 `{"ok":true,"printer":"..."}`。
2. Arch/Linux 侧 `lpstat -p -d`；若队列 disabled：`sudo cupsenable <queue>`。
3. 查 `/var/log/cups/error_log` 的 `hermes print failed rc=`：
   - `rc=7` = 目标机拒绝连接；`rc=28` = 超时（18081 未启动或网络不通）。
4. 查 Windows `C:\HermesPrintService\service.log` 最后几行：
   - 必须有 `GDI PRINT rc=0 printer=... pages=... duplex=True/False paper=A3/A4`；
   - 再查 `Get-PrintJob -PrinterName '...'`，`PagesPrinted=0` 或 Error/Retained 即未出纸。
5. 打印服务开机未自启：检查计划任务 `HermesPrintService`（SYSTEM / ONSTART / HIGHEST），必要时用 `schtasks /Run /TN HermesPrintService` 拉起；若偶发竞态可部署看门狗（见 `usb-lan-bridge` 的 `watchdog.py`）。

## 硬性纪律

- **双面**：直接赋值 `PrinterSettings.Duplex = Vertical`（A4 纵向=长边翻页，A3 横向=短边翻页）；`duplex=false` 显式 `Simplex`。**不要用 `SupportedDuplexes` 判断**（老驱动该列表常为空），**不要用 `Set-PrintConfiguration`** 改全局默认。
- **GDI 模块一致**：`windows_gdi_print.py`、U 盘包、Linux `data/printing/windows/` 与两台 Windows 的 `C:\HermesPrintService\hermes_gdi_print.py` 必须完全相同（`Force flip around` / `Explicit simplex` 两处标记都在）。
- **不以 rc=0 判定出纸成功**：必须看 service.log 与 Windows 打印队列。
- **测试打印**：带唯一 marker，≤1 张纸/项；**未经用户明确同意不得发起任何打印**。
- **模板 JS**：若集成到既有 Jinja 模板，必须放在 `{% block scripts %}` 内，独立页面已内联。
- **打印机在 Windows 消失**：`Get-PnpDevice -PresentOnly` 查 USB VID；出现 `Unknown USB Device (Device Descriptor Request Failed)` 是物理 USB 断连，需重插/换口，不要重装驱动。
