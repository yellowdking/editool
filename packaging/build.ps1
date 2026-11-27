<#
.SYNOPSIS
    Build the Windows portable --onedir distribution of EdiTool.
.DESCRIPTION
    1. Invokes .venv\Scripts\pyinstaller.exe --clean --noconfirm packaging\inkflow.spec
    2. Verifies EdiTool.exe, pdfium.dll, and WinRT extensions exist while
       forbidden bloated DLLs (opencv_videoio_ffmpeg*.dll, unused Qt6 DLLs) are absent
    3. Verifies frozen engine imports cleanly via EdiTool.exe --check-engine
    4. Archives dist\EdiTool into dist\EdiTool-win64-portable.zip
    5. Writes dist\SHA256SUMS.txt
    6. Hard-asserts portable ZIP size <= 120 MiB
#>
[CmdletBinding()]
param(
    [string]$PyInstallerPath = "",
    [int]$MaxZipMB = 120
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$SpecFile = Join-Path $RepoRoot "packaging\inkflow.spec"
$DistDir = Join-Path $RepoRoot "dist"
$AppDir = Join-Path $DistDir "EdiTool"
$ExePath = Join-Path $AppDir "EdiTool.exe"
$ZipPath = Join-Path $DistDir "EdiTool-win64-portable.zip"
$ShaPath = Join-Path $DistDir "SHA256SUMS.txt"

if ([string]::IsNullOrWhiteSpace($PyInstallerPath)) {
    $PyInstallerPath = Join-Path $RepoRoot ".venv\Scripts\pyinstaller.exe"
}

if (-not (Test-Path -LiteralPath $PyInstallerPath)) {
    throw "PyInstaller executable not found: $PyInstallerPath"
}
if (-not (Test-Path -LiteralPath $SpecFile)) {
    throw "Spec file not found: $SpecFile"
}

Write-Host "[EdiTool Build] Repo root  : $RepoRoot"
Write-Host "[EdiTool Build] PyInstaller: $PyInstallerPath"

Push-Location $RepoRoot
try {
    & $PyInstallerPath --clean --noconfirm $SpecFile
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed with exit code $LASTEXITCODE"
    }
}
finally {
    Pop-Location
}

# 1. Verify required artifacts exist
if (-not (Test-Path -LiteralPath $ExePath)) {
    throw "Required executable missing: $ExePath"
}

$PdfiumHits = @(Get-ChildItem -Path $AppDir -Recurse -File -Filter "pdfium.dll")
if ($PdfiumHits.Count -eq 0) {
    throw "Required pdfium.dll missing from $AppDir"
}
Write-Host "[EdiTool Build] Verified pdfium.dll : $($PdfiumHits[0].FullName)"

$WinrtHits = @(Get-ChildItem -Path $AppDir -Recurse -File | Where-Object {
    $_.FullName -match "winrt" -and ($_.Extension -ieq ".pyd" -or $_.Extension -ieq ".dll")
})
if ($WinrtHits.Count -eq 0) {
    throw "Required WinRT binary extensions (.pyd/.dll) missing from $AppDir"
}
Write-Host "[EdiTool Build] Verified WinRT bins : $($WinrtHits.Count) file(s)"

# 2. Verify forbidden bloated DLLs are absent
$ForbiddenPatterns = @(
    "opencv_videoio_ffmpeg*.dll",
    "Qt6WebEngine*.dll",
    "Qt6Qml*.dll",
    "Qt6Quick*.dll",
    "Qt6Multimedia*.dll",
    "Qt6Sql*.dll",
    "Qt6Svg*.dll",
    "onnxruntime*.dll"
)
$Violations = @()
foreach ($pattern in $ForbiddenPatterns) {
    $hits = @(Get-ChildItem -Path $AppDir -Recurse -File -Filter $pattern)
    foreach ($h in $hits) {
        $Violations += $h.FullName
    }
}
if ($Violations.Count -gt 0) {
    throw ("Forbidden bloated DLL(s) detected in dist:`n" + ($Violations -join "`n"))
}
Write-Host "[EdiTool Build] Bloat audit passed (zero opencv_videoio_ffmpeg / forbidden Qt DLLs)"

# 2b. Verify frozen engine imports cleanly inside the built executable
$CheckProc = Start-Process -FilePath $ExePath -ArgumentList "--check-engine" -NoNewWindow -Wait -PassThru
if ($CheckProc.ExitCode -ne 0) {
    throw "Frozen engine import self-check failed (exit code $($CheckProc.ExitCode)): $ExePath --check-engine"
}
Write-Host "[EdiTool Build] Verified frozen engine imports (--check-engine OK)"

# 3. Compress dist\EdiTool -> dist\EdiTool-win64-portable.zip
if (Test-Path -LiteralPath $ZipPath) {
    Remove-Item -LiteralPath $ZipPath -Force
}

Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::CreateFromDirectory(
    $AppDir,
    $ZipPath,
    [System.IO.Compression.CompressionLevel]::Optimal,
    $true
)

if (-not (Test-Path -LiteralPath $ZipPath)) {
    throw "Failed to create portable archive: $ZipPath"
}

# 4. Generate dist\SHA256SUMS.txt
$ZipHash = (Get-FileHash -LiteralPath $ZipPath -Algorithm SHA256).Hash.ToLowerInvariant()
$ExeHash = (Get-FileHash -LiteralPath $ExePath -Algorithm SHA256).Hash.ToLowerInvariant()
$ShaLines = @(
    "$ZipHash  EdiTool-win64-portable.zip",
    "$ExeHash  EdiTool/EdiTool.exe"
)
[System.IO.File]::WriteAllText($ShaPath, ($ShaLines -join "`n") + "`n", (New-Object System.Text.UTF8Encoding($false)))
Write-Host "[EdiTool Build] Wrote SHA-256 sums  : $ShaPath"

# 5. Hard-assert portable ZIP <= 120 MiB
$ZipSizeBytes = (Get-Item -LiteralPath $ZipPath).Length
$ZipSizeMiB = [Math]::Round($ZipSizeBytes / 1MB, 2)
$MaxBytes = [int64]$MaxZipMB * 1MB

Write-Host "[EdiTool Build] Portable archive    : $ZipPath ($ZipSizeMiB MiB / limit $MaxZipMB MiB)"
if ($ZipSizeBytes -gt $MaxBytes) {
    throw "Portable archive exceeded $MaxZipMB MiB hard gate: $ZipSizeMiB MiB ($ZipSizeBytes bytes > $MaxBytes bytes)"
}

Write-Host "[EdiTool Build] SUCCESS!"
