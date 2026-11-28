<#
.SYNOPSIS
    Build the Windows --onefile release distribution of EdiTool v1.1.
.DESCRIPTION
    1. Generates packaging\assets\app.ico (7-size crisp brand icon) and build\version_info.txt
    2. Invokes PyInstaller --clean --noconfirm packaging\inkflow.spec -> dist\EdiTool.exe
    3. Audits Windows PE VSVersionInfo (1.1.0 / EdiTool) and PyInstaller CArchive/PYZ TOC
       (verifies pdfium.dll + WinRT + Qt plugins present; cv2, pdf2docx, fontTools,
       opencv_videoio_ffmpeg* strictly absent)
    4. Runs dist\EdiTool.exe --check-engine and verifies zero %TEMP%\_MEI* leak
    5. Produces Release 3-asset suite in dist\:
       - dist\EdiTool-windows-x64.exe
       - dist\EdiTool-windows-x64.zip (EdiTool.exe + 便携模式说明.txt)
       - dist\SHA256SUMS.txt (UTF-8 without BOM, lowercase hex)
    6. Hard-asserts single-file EXE & ZIP size <= 100 MiB (target ~75 MB)
#>
[CmdletBinding()]
param(
    [string]$PyInstallerPath = "",
    [int]$MaxExeMB = 100
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$SpecFile = Join-Path $RepoRoot "packaging\inkflow.spec"
$IconScript = Join-Path $RepoRoot "packaging\icon_gen.py"
$VerScript = Join-Path $RepoRoot "packaging\version_info.py"
$IconFile = Join-Path $RepoRoot "packaging\assets\app.ico"
$VerInfoFile = Join-Path $RepoRoot "build\version_info.txt"

$DistDir = Join-Path $RepoRoot "dist"
$RawExePath = Join-Path $DistDir "EdiTool.exe"
$ReleaseExePath = Join-Path $DistDir "EdiTool-windows-x64.exe"
$ReleaseZipPath = Join-Path $DistDir "EdiTool-windows-x64.zip"
$ShaPath = Join-Path $DistDir "SHA256SUMS.txt"

if ([string]::IsNullOrWhiteSpace($PyInstallerPath)) {
    $PyInstallerPath = Join-Path $RepoRoot ".venv\Scripts\pyinstaller.exe"
}
$PythonExe = Join-Path (Split-Path -Parent $PyInstallerPath) "python.exe"
if (-not (Test-Path -LiteralPath $PythonExe)) {
    $PythonExe = "python"
}

if (-not (Test-Path -LiteralPath $PyInstallerPath)) {
    throw "PyInstaller executable not found: $PyInstallerPath"
}
if (-not (Test-Path -LiteralPath $SpecFile)) {
    throw "Spec file not found: $SpecFile"
}

Write-Host "[EdiTool Build] Repo root   : $RepoRoot"
Write-Host "[EdiTool Build] Python      : $PythonExe"
Write-Host "[EdiTool Build] PyInstaller : $PyInstallerPath"

# Clean stale V1.0 onedir / legacy artifacts if present
$LegacyDir = Join-Path $DistDir "EdiTool"
$LegacyZip = Join-Path $DistDir "EdiTool-win64-portable.zip"
if (Test-Path -LiteralPath $LegacyDir) {
    Remove-Item -LiteralPath $LegacyDir -Recurse -Force
}
if (Test-Path -LiteralPath $LegacyZip) {
    Remove-Item -LiteralPath $LegacyZip -Force
}

Push-Location $RepoRoot
try {
    # 1. Generate multi-resolution app.ico and UTF-8 version_info.txt
    & $PythonExe $IconScript
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $IconFile)) {
        throw "icon_gen.py failed to produce $IconFile"
    }

    & $PythonExe $VerScript
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $VerInfoFile)) {
        throw "version_info.py failed to produce $VerInfoFile"
    }

    # 2. Build single-file dist\EdiTool.exe
    & $PyInstallerPath --clean --noconfirm $SpecFile
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed with exit code $LASTEXITCODE"
    }
}
finally {
    Pop-Location
}

if (-not (Test-Path -LiteralPath $RawExePath)) {
    throw "Required single-file executable missing: $RawExePath"
}

# 3. Verify PE VSVersionInfo & PyInstaller CArchive/PYZ TOC (zero bloat, required DLLs intact)
@'
import ctypes
from ctypes import wintypes
import fnmatch
from pathlib import Path
import sys
import tomllib
from PyInstaller.archive.readers import CArchiveReader, ZlibArchiveReader

exe_path = Path(sys.argv[1])
expected_ver = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["version"].strip()

# 3a. Win32 PE VersionInfo verification
ver_dll = ctypes.WinDLL("version", use_last_error=True)
ver_dll.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
ver_dll.GetFileVersionInfoSizeW.restype = wintypes.DWORD
ver_dll.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
ver_dll.GetFileVersionInfoW.restype = wintypes.BOOL

dummy = wintypes.DWORD(0)
vsize = ver_dll.GetFileVersionInfoSizeW(str(exe_path), ctypes.byref(dummy))
if vsize <= 0:
    raise SystemExit(f"PE VSVersionInfo missing on {exe_path}")
buf = ctypes.create_string_buffer(vsize)
if not ver_dll.GetFileVersionInfoW(str(exe_path), 0, vsize, buf):
    raise SystemExit("GetFileVersionInfoW failed")
decoded_utf16 = buf.raw.decode("utf-16le", errors="ignore")
if "EdiTool" not in decoded_utf16 or expected_ver not in decoded_utf16:
    raise SystemExit(f"PE VSVersionInfo missing 'EdiTool' or '{expected_ver}'")
print(f"[EdiTool Build] Verified PE VSVersionInfo : EdiTool v{expected_ver} ({vsize} bytes)")

# 3b. PyInstaller CArchive + embedded PYZ audit
pkg = CArchiveReader(str(exe_path))
toc_names = list(pkg.toc.keys())
toc_lower = [n.replace("\\", "/").lower() for n in toc_names]
basenames = [Path(n).name.lower() for n in toc_names]

if "pdfium.dll" not in basenames:
    raise SystemExit("pdfium.dll missing from CArchive TOC!")
if not any("winrt" in n and Path(n).suffix.lower() in (".pyd", ".dll") for n in toc_lower):
    raise SystemExit("WinRT binary extensions (.pyd/.dll) missing from CArchive TOC!")
for req_qt in ("qwindows.dll", "qoffscreen.dll", "qmodernwindowsstyle.dll", "qtbase_zh_cn.qm"):
    if req_qt not in basenames:
        raise SystemExit(f"Required Qt asset {req_qt} missing from CArchive TOC!")

forbidden_patterns = (
    "opencv_videoio_ffmpeg*",
    "cv2.*",
    "qt6webengine*.dll",
    "qt6qml*.dll",
    "qt6quick*.dll",
    "qt6multimedia*.dll",
    "qt6sql*.dll",
    "qt6svg*.dll",
    "onnxruntime*.dll",
    "_imagingft*",
    "_imagingtk*",
)
violations = []
for name in toc_names:
    norm = name.replace("\\", "/").lower()
    base = Path(name).name.lower()
    if norm.startswith(("cv2/", "pdf2docx/", "fonttools/")):
        violations.append(name)
        continue
    for pat in forbidden_patterns:
        if fnmatch.fnmatch(base, pat):
            violations.append(name)
            break

pyz_candidates = [n for n in toc_names if n.lower().endswith(".pyz") or n == "PYZ.pyz"]
for pyz_name in pyz_candidates:
    pyz_reader = pkg.open_embedded_archive(pyz_name)
    if isinstance(pyz_reader, ZlibArchiveReader):
        for mod_name in pyz_reader.toc.keys():
            if mod_name == "cv2" or mod_name.startswith(("cv2.", "pdf2docx", "fontTools")):
                violations.append(f"PYZ:{mod_name}")

if violations:
    raise SystemExit("Forbidden bloated modules/binaries in CArchive:\n" + "\n".join(violations))
print(f"[EdiTool Build] Verified CArchive/PYZ TOC : {len(toc_names)} entries, zero cv2/pdf2docx/fontTools/ffmpeg bloat")
'@ | & $PythonExe - $RawExePath
if ($LASTEXITCODE -ne 0) {
    throw "PE / CArchive verification failed!"
}

# 4. Run frozen engine self-check and verify zero %TEMP%\_MEI* leak
$TempDir = [System.IO.Path]::GetTempPath()
$MeiBefore = @(Get-ChildItem -LiteralPath $TempDir -Directory -Filter "_MEI*" -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name)

$CheckProc = Start-Process -FilePath $RawExePath -ArgumentList "--check-engine" -NoNewWindow -Wait -PassThru
if ($CheckProc.ExitCode -ne 0) {
    throw "Frozen engine import self-check failed (exit code $($CheckProc.ExitCode)): $RawExePath --check-engine"
}

Start-Sleep -Milliseconds 300
$MeiAfter = @(Get-ChildItem -LiteralPath $TempDir -Directory -Filter "_MEI*" -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name)
$LeakedMei = @($MeiAfter | Where-Object { $MeiBefore -notcontains $_ })
if ($LeakedMei.Count -gt 0) {
    throw ("Detected leaked %TEMP%\_MEI* directory after --check-engine: " + ($LeakedMei -join ", "))
}
Write-Host "[EdiTool Build] Verified --check-engine   : exit 0, zero %TEMP%\_MEI* leak"

# 5. Assemble Release 3-asset suite
Copy-Item -LiteralPath $RawExePath -Destination $ReleaseExePath -Force

$ZipStageDir = Join-Path $RepoRoot "build\zip_stage"
if (Test-Path -LiteralPath $ZipStageDir) {
    Remove-Item -LiteralPath $ZipStageDir -Recurse -Force
}
New-Item -ItemType Directory -Path $ZipStageDir -Force | Out-Null
Copy-Item -LiteralPath $RawExePath -Destination (Join-Path $ZipStageDir "EdiTool.exe") -Force

$PortableNotePath = Join-Path $ZipStageDir "便携模式说明.txt"
$PortableNoteText = @"
EdiTool — 本地离线 PDF 转 Word 工作台 (Windows x64 单文件免安装版)
====================================================================

1. 标准免安装即开即用（默认）
   - 直接双击运行 EdiTool.exe 即可使用，无需安装 Python 或管理员权限。
   - 支持直接将 PDF 文件或整个文件夹拖拽到 EdiTool.exe 图标上打开转换。
   - 默认情况下，配置、历史记录与日志保存在当前系统用户的：
     %LOCALAPPDATA%\EdiTool\

2. 随身 U 盘便携模式（portable.flag）
   - 方式一（界面一键切换）：打开软件 -> 左侧「设置」->「数据目录与关于」-> 点击开启「随身便携模式」。
   - 方式二（手动创建标记）：在 EdiTool.exe 同一目录下新建一个空文件，命名为：
     portable.flag
   - 启用后，所有配置（config.json）、转换历史（history.db）与日志均存储在同级目录：
     EdiTool_Data\
     随 U 盘或移动硬盘拷走即用，不在目标电脑留下用户配置目录。

3. 命令行批量转换（CLI）
   - 在 PowerShell 或 CMD 中运行：
     .\EdiTool.exe --version
     .\EdiTool.exe convert "报告.pdf" -o "D:\Output" --mode flowing --preset general
"@
[System.IO.File]::WriteAllText($PortableNotePath, ($PortableNoteText -replace "`r?`n", "`r`n"), (New-Object System.Text.UTF8Encoding($false)))

if (Test-Path -LiteralPath $ReleaseZipPath) {
    Remove-Item -LiteralPath $ReleaseZipPath -Force
}
Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::CreateFromDirectory(
    $ZipStageDir,
    $ReleaseZipPath,
    [System.IO.Compression.CompressionLevel]::Optimal,
    $false
)

if (-not (Test-Path -LiteralPath $ReleaseZipPath)) {
    throw "Failed to create portable zip archive: $ReleaseZipPath"
}

# 6. Write UTF-8 (no BOM) lowercase dist\SHA256SUMS.txt
$ExeHash = (Get-FileHash -LiteralPath $ReleaseExePath -Algorithm SHA256).Hash.ToLowerInvariant()
$ZipHash = (Get-FileHash -LiteralPath $ReleaseZipPath -Algorithm SHA256).Hash.ToLowerInvariant()
$ShaLines = @(
    "$ExeHash  EdiTool-windows-x64.exe",
    "$ZipHash  EdiTool-windows-x64.zip"
)
[System.IO.File]::WriteAllText($ShaPath, ($ShaLines -join "`n") + "`n", (New-Object System.Text.UTF8Encoding($false)))
Write-Host "[EdiTool Build] Wrote SHA-256 sums        : $ShaPath"

# 7. Hard-assert single-file EXE and ZIP <= 100 MiB
$MaxBytes = [int64]$MaxExeMB * 1MB
$ExeBytes = (Get-Item -LiteralPath $ReleaseExePath).Length
$ZipBytes = (Get-Item -LiteralPath $ReleaseZipPath).Length
$ExeMiB = [Math]::Round($ExeBytes / 1MB, 2)
$ZipMiB = [Math]::Round($ZipBytes / 1MB, 2)

Write-Host "[EdiTool Build] Single-file EXE           : $ReleaseExePath ($ExeMiB MiB / limit $MaxExeMB MiB)"
Write-Host "[EdiTool Build] Portable ZIP              : $ReleaseZipPath ($ZipMiB MiB / limit $MaxExeMB MiB)"

if ($ExeBytes -gt $MaxBytes) {
    throw "Single-file EXE exceeded $MaxExeMB MiB hard gate: $ExeMiB MiB ($ExeBytes bytes > $MaxBytes bytes)"
}
if ($ZipBytes -gt $MaxBytes) {
    throw "Portable ZIP exceeded $MaxExeMB MiB hard gate: $ZipMiB MiB ($ZipBytes bytes > $MaxBytes bytes)"
}

Write-Host "[EdiTool Build] SUCCESS!"
