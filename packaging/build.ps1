<#
.SYNOPSIS
    Build the Windows --onedir + Inno Setup installer distribution of EdiTool v4.0.
.DESCRIPTION
    1. Ensures bundled offline ONNX models, packaging\assets\app.ico, and build\version_info.txt exist
    2. Invokes PyInstaller --clean --noconfirm packaging\inkflow.spec -> dist\EdiTool\EdiTool.exe
    3. Audits Windows PE VSVersionInfo (EdiTool) and dist\EdiTool\_internal\ contents
       (verifies pdfium.dll + bundled ONNX OCR models + OpenVINO CPU + WinRT + Qt plugins;
        forbids opencv_videoio_ffmpeg, cryptography, cffi, pdf2docx, fontTools, GPU/NPU plugins)
    4. Runs dist\EdiTool\EdiTool.exe --version and --check-engine and verifies zero %TEMP%\_MEI* leak
    5. Compiles dist\EdiTool-windows-x64-setup.exe via Inno Setup 6 (ISCC.exe)
    6. Writes dist\SHA256SUMS.txt (UTF-8 without BOM, lowercase hex)
#>
[CmdletBinding()]
param(
    [string]$PyInstallerPath = "",
    [string]$IsccPath = "",
    [int]$MaxInstallerMB = 2048,
    [switch]$SkipBootloaderRebuild = $false
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$SpecFile = Join-Path $RepoRoot "packaging\inkflow.spec"
$IssFile = Join-Path $RepoRoot "packaging\installer.iss"
$IconScript = Join-Path $RepoRoot "packaging\icon_gen.py"
$VerScript = Join-Path $RepoRoot "packaging\version_info.py"
$IconFile = Join-Path $RepoRoot "packaging\assets\app.ico"
$VerInfoFile = Join-Path $RepoRoot "build\version_info.txt"
$ManifestFile = Join-Path $RepoRoot "build\app.manifest"

$DistDir = Join-Path $RepoRoot "dist"
$OnedirDir = Join-Path $DistDir "EdiTool"
$RawExePath = Join-Path $OnedirDir "EdiTool.exe"
$SetupExePath = Join-Path $DistDir "EdiTool-windows-x64-setup.exe"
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
if (-not (Test-Path -LiteralPath $IssFile)) {
    throw "Inno Setup script not found: $IssFile"
}

function Resolve-IsccExecutable {
    param([string]$Hint)
    if (-not [string]::IsNullOrWhiteSpace($Hint) -and (Test-Path -LiteralPath $Hint)) {
        return (Resolve-Path -LiteralPath $Hint).Path
    }
    $cmd = Get-Command "ISCC.exe" -ErrorAction SilentlyContinue
    if (-not $cmd) {
        $cmd = Get-Command "iscc" -ErrorAction SilentlyContinue
    }
    if ($cmd -and (Test-Path -LiteralPath $cmd.Source)) {
        return $cmd.Source
    }
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe"),
        (Join-Path ${env:ProgramFiles(x86)} "Inno Setup 6\ISCC.exe"),
        (Join-Path $env:ProgramFiles "Inno Setup 6\ISCC.exe")
    )
    foreach ($cand in $candidates) {
        if ($cand -and (Test-Path -LiteralPath $cand)) {
            return $cand
        }
    }
    return ""
}

$ResolvedIscc = Resolve-IsccExecutable -Hint $IsccPath
if ([string]::IsNullOrWhiteSpace($ResolvedIscc)) {
    throw "Inno Setup 6 compiler (ISCC.exe) not found! Install via 'winget install JRSoftware.InnoSetup' or 'choco install innosetup'."
}

Write-Host "[EdiTool Build] Repo root   : $RepoRoot"
Write-Host "[EdiTool Build] Python      : $PythonExe"
Write-Host "[EdiTool Build] PyInstaller : $PyInstallerPath"
Write-Host "[EdiTool Build] ISCC        : $ResolvedIscc"

# Clean stale release artifacts if present
foreach ($stale in @(
    $OnedirDir,
    $SetupExePath,
    (Join-Path $DistDir "EdiTool.exe"),
    (Join-Path $DistDir "EdiTool-windows-x64.exe"),
    (Join-Path $DistDir "EdiTool-windows-x64.zip"),
    (Join-Path $DistDir "EdiTool-win64-portable.zip")
)) {
    if (Test-Path -LiteralPath $stale) {
        Remove-Item -LiteralPath $stale -Recurse -Force
    }
}

Push-Location $RepoRoot
try {
    # 0. Ensure PyInstaller bootloader is compiled from C source via MSVC (avoid stock wheel signature)
    if (-not $SkipBootloaderRebuild) {
        $StockRunwSha256_6_22_3 = "2291f269c3a3804fde1079462239e09a8b32fffbeeaa8f628a531faf5be77d41"
        $BootInfo = (& $PythonExe -c 'import pathlib, PyInstaller; p = pathlib.Path(PyInstaller.__file__).resolve().parent / "bootloader" / "Windows-64bit-intel" / "runw.exe"; print(f"{PyInstaller.__version__}|{p}")').Trim()
        if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($BootInfo) -or -not $BootInfo.Contains("|")) {
            throw "Failed to inspect installed PyInstaller version and bootloader path"
        }
        $BootParts = $BootInfo.Split("|", 2)
        $PyiVer = $BootParts[0].Trim()
        $RunwPath = $BootParts[1].Trim()
        $MarkerPath = Join-Path (Split-Path -Parent $RunwPath) ".editool_msvc_bootloader_sha256"

        $CurrentRunwHash = ""
        if (Test-Path -LiteralPath $RunwPath) {
            $CurrentRunwHash = (Get-FileHash -LiteralPath $RunwPath -Algorithm SHA256).Hash.ToLowerInvariant()
        }
        $MarkerHash = ""
        if (Test-Path -LiteralPath $MarkerPath) {
            $MarkerHash = (Get-Content -LiteralPath $MarkerPath -Raw -Encoding UTF8).Trim().ToLowerInvariant()
        }

        $NeedsRebuild = (
            [string]::IsNullOrWhiteSpace($CurrentRunwHash) -or
            [string]::IsNullOrWhiteSpace($MarkerHash) -or
            ($MarkerHash -ne $CurrentRunwHash) -or
            ($CurrentRunwHash -eq $StockRunwSha256_6_22_3)
        )

        if ($NeedsRebuild) {
            Write-Host "[EdiTool Build] Compiling PyInstaller $PyiVer bootloader from source via MSVC..."
            $prevCompileFlag = $env:PYINSTALLER_COMPILE_BOOTLOADER
            try {
                $env:PYINSTALLER_COMPILE_BOOTLOADER = "1"
                & $PythonExe -m pip install --no-cache-dir --no-binary=pyinstaller --force-reinstall --no-deps "pyinstaller==$PyiVer"
                if ($LASTEXITCODE -ne 0) {
                    throw "MSVC source build of PyInstaller bootloader failed (exit code $LASTEXITCODE)"
                }
            }
            finally {
                $env:PYINSTALLER_COMPILE_BOOTLOADER = $prevCompileFlag
            }
            if (-not (Test-Path -LiteralPath $RunwPath)) {
                throw "Compiled bootloader runw.exe not found at: $RunwPath"
            }
            $CurrentRunwHash = (Get-FileHash -LiteralPath $RunwPath -Algorithm SHA256).Hash.ToLowerInvariant()
            if ($PyiVer -eq "6.22.3" -and $CurrentRunwHash -eq $StockRunwSha256_6_22_3) {
                throw "Bootloader runw.exe still matches stock wheel SHA-256 ($CurrentRunwHash)!"
            }
            [System.IO.File]::WriteAllText($MarkerPath, $CurrentRunwHash + "`n", (New-Object System.Text.UTF8Encoding($false)))
        }
        Write-Host "[EdiTool Build] Custom MSVC bootloader    : $CurrentRunwHash"
    }

    # 1. Generate multi-resolution app.ico, UTF-8 version_info.txt, and app.manifest
    & $PythonExe $IconScript
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $IconFile)) {
        throw "icon_gen.py failed to produce $IconFile"
    }

    & $PythonExe $VerScript
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $VerInfoFile) -or -not (Test-Path -LiteralPath $ManifestFile)) {
        throw "version_info.py failed to produce $VerInfoFile or $ManifestFile"
    }

    # 2. Build --onedir dist\EdiTool\EdiTool.exe (explicitly disable UPX discovery via empty --upx-dir)
    $NoUpxDir = Join-Path $RepoRoot "build\no_upx"
    New-Item -ItemType Directory -Path $NoUpxDir -Force | Out-Null
    & $PyInstallerPath --clean --noconfirm --upx-dir $NoUpxDir $SpecFile
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed with exit code $LASTEXITCODE"
    }
}
finally {
    Pop-Location
}

if (-not (Test-Path -LiteralPath $RawExePath)) {
    throw "Required onedir executable missing: $RawExePath"
}

# 3. Verify PE VSVersionInfo & dist\EdiTool\_internal contents (zero bloat, required DLLs intact)
$AppVersion = (& $PythonExe -c 'import tomllib, pathlib; print(tomllib.loads(pathlib.Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["version"].strip())').Trim()
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($AppVersion)) {
    throw "Failed to read project.version from pyproject.toml"
}

@'
import ctypes
from ctypes import wintypes
import fnmatch
from pathlib import Path
import sys
import tomllib
from PyInstaller.archive.readers import CArchiveReader, ZlibArchiveReader
from PyInstaller.utils.win32 import winmanifest

exe_path = Path(sys.argv[1])
onedir_root = exe_path.parent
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

mf_txt = winmanifest.read_manifest_from_executable(str(exe_path)).decode("utf-8", errors="replace")
for req_mf in ("io.github.yellowdking.EdiTool", f"{expected_ver}.0", 'level="asInvoker"', "PerMonitorV2", "longPathAware"):
    if req_mf not in mf_txt:
        raise SystemExit(f"RT_MANIFEST missing required token {req_mf!r} on {exe_path}")
print("[EdiTool Build] Verified PE RT_MANIFEST   : io.github.yellowdking.EdiTool (PerMonitorV2, asInvoker)")

# 3b. Onedir tree + embedded PYZ audit
all_files = [p for p in onedir_root.rglob("*") if p.is_file()]
rel_lower = [p.relative_to(onedir_root).as_posix().lower() for p in all_files]
basenames = [p.name.lower() for p in all_files]

if "pdfium.dll" not in basenames:
    raise SystemExit("pdfium.dll missing from onedir bundle!")
if not any("winrt" in r and Path(r).suffix.lower() in (".pyd", ".dll") for r in rel_lower):
    raise SystemExit("WinRT binary extensions (.pyd/.dll) missing from onedir bundle!")
for req_onnx in ("cls.onnx", "det_fast.onnx", "rec_fast.onnx", "det_accurate.onnx", "rec_accurate.onnx"):
    if req_onnx not in basenames:
        raise SystemExit(f"Required offline OCR model {req_onnx} missing from onedir bundle!")
for req_qt in ("qwindows.dll", "qoffscreen.dll", "qmodernwindowsstyle.dll", "qtbase_zh_cn.qm", "qico.dll"):
    if req_qt not in basenames:
        raise SystemExit(f"Required Qt asset {req_qt} missing from onedir bundle!")
for req_ov in ("openvino.dll", "openvino_intel_cpu_plugin.dll", "openvino_onnx_frontend.dll"):
    if req_ov not in basenames:
        raise SystemExit(f"Required OpenVINO CPU runtime {req_ov} missing from onedir bundle!")

forbidden_patterns = (
    "opencv_videoio_ffmpeg*",
    "openvino_intel_gpu*",
    "openvino_intel_npu*",
    "_rust.*",
    "_cffi_backend*",
    "qt6webengine*.dll",
    "qt6qml*.dll",
    "qt6quick*.dll",
    "qt6multimedia*.dll",
    "qt6sql*.dll",
    "qt6svg*.dll",
    "_imagingft*",
    "_imagingtk*",
    "_imagingcms*",
    "qjpeg.dll",
)
violations = []
for rel in rel_lower:
    base = Path(rel).name
    if any(seg in rel for seg in ("/pdf2docx/", "/fonttools/", "/cryptography/", "/cffi/", ".dist-info/")):
        violations.append(rel)
        continue
    if rel.endswith(".lib") and "openvino" in rel:
        violations.append(rel)
        continue
    for pat in forbidden_patterns:
        if fnmatch.fnmatch(base, pat):
            violations.append(rel)
            break

pkg = CArchiveReader(str(exe_path))
for pyz_name in [n for n in pkg.toc.keys() if n.lower().endswith(".pyz") or n == "PYZ.pyz"]:
    pyz_reader = pkg.open_embedded_archive(pyz_name)
    if isinstance(pyz_reader, ZlibArchiveReader):
        for mod_name in pyz_reader.toc.keys():
            if mod_name in ("cryptography", "cffi") or mod_name.startswith(
                ("pdf2docx", "fontTools", "cryptography.", "cffi.")
            ):
                violations.append(f"PYZ:{mod_name}")

if violations:
    raise SystemExit("Forbidden bloated modules/binaries in onedir bundle:\n" + "\n".join(violations))

upx_hits = []
for fpath in all_files:
    if fpath.suffix.lower() in (".exe", ".dll", ".pyd"):
        head = fpath.read_bytes()[:65536]
        if any(sig in head for sig in (b"UPX0", b"UPX1", b"UPX!")):
            upx_hits.append(str(fpath.relative_to(onedir_root)))
if upx_hits:
    raise SystemExit("UPX-packed binaries detected (forbidden):\n" + "\n".join(upx_hits))

print(f"[EdiTool Build] Verified onedir bundle    : {len(all_files)} files, 5 ONNX + OpenVINO CPU, zero UPX/bloat")
'@ | & $PythonExe - $RawExePath
if ($LASTEXITCODE -ne 0) {
    throw "PE / onedir verification failed!"
}

# 4. Run frozen --version and --check-engine and verify zero %TEMP%\_MEI* leak
$TempDir = [System.IO.Path]::GetTempPath()
$MeiBefore = @(Get-ChildItem -LiteralPath $TempDir -Directory -Filter "_MEI*" -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name)

@'
import subprocess
import sys

exe = sys.argv[1]
expected_ver = sys.argv[2]

ver_proc = subprocess.run([exe, "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
if ver_proc.returncode != 0 or f"EdiTool {expected_ver}" not in ver_proc.stdout:
    raise SystemExit(f"Frozen --version check failed: rc={ver_proc.returncode} out={ver_proc.stdout!r} err={ver_proc.stderr!r}")

proc = subprocess.Popen([exe, "--check-engine"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
try:
    out, err = proc.communicate(timeout=60)
except subprocess.TimeoutExpired:
    proc.kill()
    proc.communicate()
    raise SystemExit(f"Frozen engine import self-check timed out after 60s: {exe} --check-engine")
if proc.returncode != 0:
    raise SystemExit(f"Frozen engine import self-check failed (exit code {proc.returncode}): {out} {err}")
'@ | & $PythonExe - $RawExePath $AppVersion
if ($LASTEXITCODE -ne 0) {
    throw "Frozen self-check failed on $RawExePath"
}

Start-Sleep -Milliseconds 200
$MeiAfter = @(Get-ChildItem -LiteralPath $TempDir -Directory -Filter "_MEI*" -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name)
$LeakedMei = @($MeiAfter | Where-Object { $MeiBefore -notcontains $_ })
if ($LeakedMei.Count -gt 0) {
    throw ("Detected leaked %TEMP%\_MEI* directory: " + ($LeakedMei -join ", "))
}
Write-Host "[EdiTool Build] Verified --version & --check-engine : exit 0, zero %TEMP%\_MEI* leak"

# 5. Compile Inno Setup 6 Windows installer
$IsccDir = Split-Path -Parent $ResolvedIscc
$ZhIsl = Join-Path $IsccDir "Languages\ChineseSimplified.isl"
$IsccArgs = @(
    "/Qp",
    "/DMyAppVersion=$AppVersion",
    "/DSourceDir=$OnedirDir",
    "/DOutputDir=$DistDir",
    "/DIconFile=$IconFile"
)
if (Test-Path -LiteralPath $ZhIsl) {
    $IsccArgs += "/DHasZhCN=1"
}
$IsccArgs += $IssFile

& $ResolvedIscc @IsccArgs
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $SetupExePath)) {
    throw "ISCC.exe failed to produce installer: $SetupExePath (exit code $LASTEXITCODE)"
}

$SetupVi = (Get-Item -LiteralPath $SetupExePath).VersionInfo
$SetupProductName = "$($SetupVi.ProductName)".Trim()
$SetupProductVer = "$($SetupVi.ProductVersion)".Trim()
$SetupOrigName = "$($SetupVi.OriginalFilename)".Trim()
$SetupCopyright = "$($SetupVi.LegalCopyright)".Trim()
if ($SetupProductName -ne "EdiTool" -or $SetupOrigName -ne "EdiTool-windows-x64-setup.exe" -or $SetupCopyright -notmatch "yellowdking") {
    throw "Setup EXE VersionInfo incomplete: ProductName=$SetupProductName OriginalFilename=$SetupOrigName LegalCopyright=$SetupCopyright"
}
Write-Host "[EdiTool Build] Verified Setup PE Info    : $SetupProductName $SetupProductVer ($SetupOrigName)"

# 6. Write UTF-8 (no BOM) lowercase dist\SHA256SUMS.txt
$SetupHash = (Get-FileHash -LiteralPath $SetupExePath -Algorithm SHA256).Hash.ToLowerInvariant()
$ShaLine = "$SetupHash  EdiTool-windows-x64-setup.exe"
[System.IO.File]::WriteAllText($ShaPath, $ShaLine + "`n", (New-Object System.Text.UTF8Encoding($false)))
Write-Host "[EdiTool Build] Wrote SHA-256 sums        : $ShaPath"

# 7. Size sanity check (80 MiB <= installer <= MaxInstallerMB)
$MinBytes = [int64]80 * 1MB
$MaxBytes = [int64]$MaxInstallerMB * 1MB
$SetupBytes = (Get-Item -LiteralPath $SetupExePath).Length
$SetupMiB = [Math]::Round($SetupBytes / 1MB, 2)
Write-Host "[EdiTool Build] Windows Setup EXE         : $SetupExePath ($SetupMiB MiB)"

if ($SetupBytes -lt $MinBytes) {
    throw "Installer suspiciously small: $SetupMiB MiB"
}
if ($SetupBytes -gt $MaxBytes) {
    throw "Installer exceeded $MaxInstallerMB MiB hard gate: $SetupMiB MiB"
}

Write-Host "[EdiTool Build] SUCCESS!"
