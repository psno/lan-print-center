# -*- coding: utf-8 -*-
"""Backward-compatible GDI page container support for Hermes 18081 service.

Container format (sent through the existing /print endpoint):
  b"HERMES-GDI-PAGES-v1\n" + struct.pack("<I", len(json)) + json + concatenated PNGs
Existing PDF / text payloads are completely unaffected.
"""
import json
import os
import shutil
import struct
import subprocess
import tempfile
import traceback

MAGIC = b"HERMES-GDI-PAGES-v1\n"

PS_SCRIPT = r'''param(
 [string]$TempDir, [string]$Printer, [string]$Paper,
 [double]$WidthPt=0, [double]$HeightPt=0,
 [string]$Orientation="portrait", [int]$Duplex=0,
 [int]$Copies=1, [int]$PageCount=0, [string]$Title="Hermes",
 [int]$DryRun=0
)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Drawing
$doc = New-Object System.Drawing.Printing.PrintDocument
$doc.PrinterSettings.PrinterName = $Printer
if (-not $doc.PrinterSettings.IsValid) { throw "Invalid printer: $Printer" }
$doc.DocumentName = $Title
$doc.PrinterSettings.Copies = [int]$Copies
$landscape = ($Orientation -eq 'landscape')
$doc.DefaultPageSettings.Landscape = $landscape
$duplexApplied=0
$duplexMode='none'
if ($Duplex -eq 1) {
  # Force flip around the vertical axis: A4 portrait = long-edge, A3 landscape = short-edge.
  # Some drivers return an empty SupportedDuplexes list but still accept a direct Duplex assignment.
  $want = [System.Drawing.Printing.Duplex]::Vertical
  try {
    $doc.PrinterSettings.Duplex = $want
    if ($doc.PrinterSettings.Duplex -ne [System.Drawing.Printing.Duplex]::Simplex) {
      $duplexApplied = 1
      $duplexMode = $doc.PrinterSettings.Duplex.ToString()
    }
  } catch {}
  if ($duplexApplied -eq 0) {
    try {
      $doc.PrinterSettings.Duplex = [System.Drawing.Printing.Duplex]::Horizontal
      if ($doc.PrinterSettings.Duplex -ne [System.Drawing.Printing.Duplex]::Simplex) {
        $duplexApplied = 1
        $duplexMode = $doc.PrinterSettings.Duplex.ToString()
      }
    } catch {}
  }
} else {
  # Explicit simplex for single-sided jobs, independent of printer default
  try {
    $doc.PrinterSettings.Duplex = [System.Drawing.Printing.Duplex]::Simplex
    $duplexMode = 'Simplex'
  } catch {}
}
$paperApplied = "driver-default"
$sizes = @($doc.PrinterSettings.PaperSizes)
if ($Paper -match '^(A3|A4|A5|B5|Letter|Legal)$') {
  $wantKind = [System.Drawing.Printing.PaperKind]::$Paper
  foreach ($ps in $sizes) {
    if ($ps.Kind -eq $wantKind) {
      $doc.DefaultPageSettings.PaperSize = $ps
      $paperApplied = $Paper
      break
    }
  }
}
if ($WidthPt -gt 0 -and $HeightPt -gt 0) {
  $w = [int][Math]::Round($WidthPt / 72 * 100)
  $h = [int][Math]::Round($HeightPt / 72 * 100)
  $found=$false
  foreach ($ps in $sizes) {
    if ([Math]::Abs($ps.Width - $w) -le 20 -and [Math]::Abs($ps.Height - $h) -le 20) {
      $doc.DefaultPageSettings.PaperSize = $ps
      $paperApplied = $ps.Kind.ToString()
      $found=$true
      break
    }
  }
  if (-not $found) {
    $custom = New-Object System.Drawing.Printing.PaperSize("HermesCustom", $w, $h)
    $doc.DefaultPageSettings.PaperSize = $custom
    $paperApplied = ("Custom_{0}x{1}" -f $w,$h)
  }
}
$script:pageIndex = 0
$handler = [System.Drawing.Printing.PrintPageEventHandler]{
  param($sender, $e)
  if ($script:pageIndex -ge $PageCount) { $e.HasMorePages = $false; return }
  $path = Join-Path $TempDir ("page_{0}.png" -f $script:pageIndex)
  $img = [System.Drawing.Image]::FromFile($path)
  $rect = $e.PageBounds
  $e.Graphics.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
  $e.Graphics.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::HighQuality
  $e.Graphics.PixelOffsetMode = [System.Drawing.Drawing2D.PixelOffsetMode]::HighQuality
  $e.Graphics.CompositingQuality = [System.Drawing.Drawing2D.CompositingQuality]::HighQuality
  $e.Graphics.DrawImage($img, $rect.X, $rect.Y, $rect.Width, $rect.Height)
  $img.Dispose()
  $script:pageIndex++
  $e.HasMorePages = ($script:pageIndex -lt $PageCount)
}
$doc.add_PrintPage($handler)
$ctrl = New-Object System.Drawing.Printing.StandardPrintController
$doc.PrintController = $ctrl
if ($DryRun -eq 1) {
  $sz = (@($sizes) | ForEach-Object { if ($_) { $_.Kind.ToString() + '=' + $_.Width + 'x' + $_.Height } }) -join ','
  $dp = (@($doc.PrinterSettings.SupportedDuplexes) | ForEach-Object { if ($_) { $_.ToString() } }) -join ','
  $ld = $doc.DefaultPageSettings.Landscape
  Write-Output ("DRYRUN printer={0} paper={1} duplex_applied={2} duplex_mode={3} supported_duplex={4} papers={5} landscape={6}" -f $Printer,$paperApplied,$duplexApplied,$duplexMode,$dp,$sz,$ld)
  $doc.dispose()
  exit 0
}
$doc.Print()
$landscape = $doc.DefaultPageSettings.Landscape
$doc.dispose()
Write-Output ("RESULT printer={0} paper={1} duplex_applied={2} duplex_mode={3} pages={4} copies={5} landscape={6}" -f $Printer,$paperApplied,$duplexApplied,$duplexMode,$PageCount,$Copies,$landscape)
'''


def print_gdi_pages(data, default_printer, base, log):
    tmp = None
    try:
        off = len(MAGIC)
        (jlen,) = struct.unpack_from("<I", data, off)
        off += 4
        meta = json.loads(data[off:off + jlen].decode("utf-8"))
        off += jlen
        lengths = meta.get("png_lengths", [])
        dry_run = bool(meta.get("dry_run"))
        if not lengths and not dry_run:
            raise ValueError("no pages in container")
        printer = meta.get("printer") or default_printer
        title = str(meta.get("title") or "Hermes").replace('"', "'").replace("\n", " ")[:120]
        tmp = tempfile.mkdtemp(prefix="hermes_gdi_", dir=base)
        for i, n in enumerate(lengths):
            png = data[off:off + n]
            if len(png) != n or png[:8] != b"\x89PNG\r\n\x1a\n":
                raise ValueError("bad png page %d" % i)
            with open(os.path.join(tmp, "page_%d.png" % i), "wb") as f:
                f.write(png)
            off += n
        ps_path = os.path.join(tmp, "gdi_print.ps1")
        with open(ps_path, "w", encoding="ascii") as f:
            f.write(PS_SCRIPT)
        cmd = [
            "powershell", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-File", ps_path,
            "-TempDir", tmp,
            "-Printer", printer,
            "-Paper", str(meta.get("paper", "A4")),
            "-WidthPt", str(meta.get("width_pt", 0)),
            "-HeightPt", str(meta.get("height_pt", 0)),
            "-Orientation", str(meta.get("orientation", "portrait")),
            "-Duplex", "1" if meta.get("duplex") else "0",
            "-Copies", str(int(meta.get("copies", 1))),
            "-PageCount", str(len(lengths)),
            "-Title", title,
            "-DryRun", "1" if dry_run else "0",
        ]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             creationflags=flags)
        out, err = p.communicate(timeout=180)
        stdout = out.decode("utf-8", errors="replace")
        stderr = err.decode("gbk", errors="replace")
        duplex_applied = "duplex_applied=1" in stdout
        log("GDI %s rc=%s printer=%s pages=%d duplex=%s paper=%s err=%s" % (
            "DRYRUN" if dry_run else "PRINT", p.returncode, printer, len(lengths),
            duplex_applied, meta.get("paper"), stderr[:200]))
        return {
            "exit_code": p.returncode,
            "stdout": stdout.strip()[-500:],
            "stderr": stderr[-500:],
            "gdi": True,
            "dry_run": dry_run,
            "printer": printer,
            "pages": len(lengths),
            "duplex_applied": duplex_applied,
        }
    except Exception as e:
        log("GDI PRINT EXC: " + traceback.format_exc()[-300:])
        return {"exit_code": -1, "stderr": repr(e), "gdi": True}
    finally:
        if tmp and os.path.isdir(tmp):
            shutil.rmtree(tmp, ignore_errors=True)
