#!/usr/bin/env bash
set -euo pipefail

export MACOSX_DEPLOYMENT_TARGET="14.0"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
SPEC_FILE="${REPO_ROOT}/packaging/inkflow.spec"
ICON_SCRIPT="${REPO_ROOT}/packaging/icon_gen.py"
ENTITLEMENTS_FILE="${REPO_ROOT}/packaging/entitlements.plist"
DIST_DIR="${REPO_ROOT}/dist"
BUILD_STAGE_DIR="${REPO_ROOT}/build/dmg_stage"
MAX_DMG_BYTES=$((2048 * 1024 * 1024))

DMG_ARCH=""
PYTHON_BIN="${PYTHON_BIN:-python3}"
PYINSTALLER_BIN="${PYINSTALLER_BIN:-pyinstaller}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --arch)
      DMG_ARCH="${2:-}"
      shift 2
      ;;
    --python)
      PYTHON_BIN="${2:-python3}"
      shift 2
      ;;
    --pyinstaller)
      PYINSTALLER_BIN="${2:-pyinstaller}"
      shift 2
      ;;
    *)
      echo "[build_macos] Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

HOST_MACHINE="$(uname -m)"
if [[ -z "$DMG_ARCH" ]]; then
  if [[ "$HOST_MACHINE" == "arm64" ]]; then
    DMG_ARCH="arm64"
  else
    DMG_ARCH="x64"
  fi
fi

if [[ "$DMG_ARCH" == "arm64" ]]; then
  LIPO_ARCH="arm64"
elif [[ "$DMG_ARCH" == "x64" || "$DMG_ARCH" == "x86_64" ]]; then
  DMG_ARCH="x64"
  LIPO_ARCH="x86_64"
else
  echo "[build_macos] Unsupported --arch: $DMG_ARCH (expected arm64 or x64)" >&2
  exit 2
fi

if [[ "$HOST_MACHINE" != "$LIPO_ARCH" ]]; then
  echo "[build_macos] Architecture mismatch: host=$HOST_MACHINE, requested=$LIPO_ARCH" >&2
  exit 1
fi

echo "[build_macos] Repo root  : $REPO_ROOT"
echo "[build_macos] Target arch: $DMG_ARCH (lipo=$LIPO_ARCH, MACOSX_DEPLOYMENT_TARGET=$MACOSX_DEPLOYMENT_TARGET)"

cd "$REPO_ROOT"

# 1. Generate .icns icon and build EdiTool.app via PyInstaller
"$PYTHON_BIN" "$ICON_SCRIPT" --icns
rm -rf "${DIST_DIR}/EdiTool" "${DIST_DIR}/EdiTool.app"
"$PYINSTALLER_BIN" --clean --noconfirm "$SPEC_FILE"

APP_BUNDLE="${DIST_DIR}/EdiTool.app"
APP_EXEC="${APP_BUNDLE}/Contents/MacOS/EdiTool"
if [[ ! -d "$APP_BUNDLE" || ! -x "$APP_EXEC" ]]; then
  echo "[build_macos] Expected app bundle not found: $APP_BUNDLE" >&2
  exit 1
fi

# 2. Thin all universal2 Mach-O binaries inside .app to single target arch & strip -x (skipping main executable)
echo "[build_macos] Thinning universal2 Mach-O binaries to $LIPO_ARCH and running strip -x..."
while IFS= read -r -d '' bin_file; do
  if file -b "$bin_file" | grep -q "Mach-O"; then
    archs="$(lipo -archs "$bin_file" 2>/dev/null || true)"
    if [[ "$archs" == *" "* ]]; then
      tmp_thin="${bin_file}.thin.$$"
      if lipo -thin "$LIPO_ARCH" "$bin_file" -output "$tmp_thin" 2>/dev/null; then
        if [[ -x "$bin_file" ]]; then
          chmod +x "$tmp_thin"
        fi
        mv -f "$tmp_thin" "$bin_file"
      else
        rm -f "$tmp_thin"
      fi
    fi
    if [[ "$bin_file" != "$APP_EXEC" ]]; then
      strip -x "$bin_file" 2>/dev/null || true
    fi
  fi
done < <(find "$APP_BUNDLE/Contents" -type f ! -type l -print0)

# 3. Verify bundled offline ONNX models exist and no forbidden binaries leaked into .app
for req_onnx in cls.onnx det_fast.onnx rec_fast.onnx det_accurate.onnx rec_accurate.onnx; do
  if [[ -z "$(find "$APP_BUNDLE" -name "$req_onnx" -print -quit)" ]]; then
    echo "[build_macos] Missing bundled offline OCR model inside $APP_BUNDLE: $req_onnx" >&2
    exit 1
  fi
done
bad_libs="$(find "$APP_BUNDLE" \( -name "*opencv_videoio_ffmpeg*" -o -name "*_rust*" -o -name "*_cffi_backend*" \) -print -quit)"
if [[ -n "$bad_libs" ]]; then
  echo "[build_macos] Forbidden bloated libraries found inside $APP_BUNDLE: $bad_libs" >&2
  exit 1
fi

# 4. Inside-out code signing ($0 Ad-hoc default; Developer ID only when APPLE_CERTIFICATE_P12_BASE64 is non-empty)
SIGN_MODE="adhoc"
SIGN_IDENTITY="-"
if [[ -n "${APPLE_CERTIFICATE_P12_BASE64:-}" ]]; then
  if [[ -z "${APPLE_SIGNING_IDENTITY:-}" ]]; then
    echo "[build_macos] APPLE_CERTIFICATE_P12_BASE64 is set but APPLE_SIGNING_IDENTITY is empty." >&2
    exit 1
  fi
  SIGN_MODE="developer-id"
  SIGN_IDENTITY="$APPLE_SIGNING_IDENTITY"
fi
echo "[build_macos] Signing mode: $SIGN_MODE"

sign_one() {
  local target="$1"
  local use_entitlements="${2:-0}"
  if [[ "$SIGN_MODE" == "developer-id" ]]; then
    if [[ "$use_entitlements" == "1" ]]; then
      codesign --force --options runtime --timestamp --entitlements "$ENTITLEMENTS_FILE" --sign "$SIGN_IDENTITY" "$target"
    else
      codesign --force --options runtime --timestamp --sign "$SIGN_IDENTITY" "$target"
    fi
  else
    if [[ "$use_entitlements" == "1" ]]; then
      codesign --force --entitlements "$ENTITLEMENTS_FILE" --sign "$SIGN_IDENTITY" "$target"
    else
      codesign --force --sign "$SIGN_IDENTITY" "$target"
    fi
  fi
}

# Remove files that can break nested bundle seals before signing
find "$APP_BUNDLE" -type f \( -name "*.prl" -o -name ".DS_Store" \) -delete

# 4a. Sign all Mach-O regular files under Contents/ (excluding main executable)
while IFS= read -r -d '' bin_file; do
  if [[ "$bin_file" == "$APP_EXEC" ]]; then
    continue
  fi
  if file -b "$bin_file" | grep -q "Mach-O"; then
    sign_one "$bin_file" 0
  fi
done < <(find "$APP_BUNDLE/Contents" -type f ! -type l -print0)

# 4b. Sign embedded *.framework bundles at any depth (deepest first, Versions/* before outer .framework)
if [[ -d "$APP_BUNDLE/Contents" ]]; then
  while IFS= read -r fw_dir; do
    [[ -z "$fw_dir" ]] && continue
    if [[ -d "${fw_dir}/Versions" ]]; then
      for ver_dir in "${fw_dir}/Versions/"*; do
        if [[ -d "$ver_dir" && ! -L "$ver_dir" ]]; then
          sign_one "$ver_dir" 0
        fi
      done
    fi
    sign_one "$fw_dir" 0
  done < <(
    find "$APP_BUNDLE/Contents" -type d ! -type l -name "*.framework" | \
      awk '{ print length($0) "\t" $0 }' | sort -rn | cut -f2-
  )
fi

# 4c. Sign main executable and outer .app bundle
sign_one "$APP_EXEC" 1
sign_one "$APP_BUNDLE" 1

codesign --verify --deep --strict --verbose=2 "$APP_BUNDLE"

# 5. Headless --version & --smoke-test verification
EXPECTED_VER="$("$PYTHON_BIN" -c 'import tomllib, pathlib; print(tomllib.loads(pathlib.Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["version"].strip())')"
VER_OUT="$("$APP_EXEC" --version)"
echo "[build_macos] App --version: $VER_OUT"
if [[ "$VER_OUT" != *"EdiTool ${EXPECTED_VER}"* ]]; then
  echo "[build_macos] Unexpected --version output: $VER_OUT (expected EdiTool ${EXPECTED_VER})" >&2
  exit 1
fi

SMOKE_DATA_DIR="$(mktemp -d)"
trap 'rm -rf "$SMOKE_DATA_DIR" "$BUILD_STAGE_DIR"' EXIT
"$APP_EXEC" --check-engine
QT_QPA_PLATFORM=offscreen EDITOOL_DATA_DIR="$SMOKE_DATA_DIR" INKFLOW_DATA_DIR="$SMOKE_DATA_DIR" \
  "$APP_EXEC" --smoke-test

# 6. Create compressed DMG (UDZO zlib-level=9)
DMG_NAME="EdiTool-macos-${DMG_ARCH}.dmg"
DMG_PATH="${DIST_DIR}/${DMG_NAME}"
rm -rf "$BUILD_STAGE_DIR"
mkdir -p "$BUILD_STAGE_DIR"
ditto "$APP_BUNDLE" "${BUILD_STAGE_DIR}/EdiTool.app"
ln -s /Applications "${BUILD_STAGE_DIR}/Applications"
rm -f "$DMG_PATH"

hdiutil create \
  -volname "EdiTool" \
  -srcfolder "$BUILD_STAGE_DIR" \
  -ov \
  -format UDZO \
  -imagekey zlib-level=9 \
  "$DMG_PATH"

if [[ ! -f "$DMG_PATH" ]]; then
  echo "[build_macos] Failed to create DMG: $DMG_PATH" >&2
  exit 1
fi

if [[ "$SIGN_MODE" == "developer-id" ]]; then
  codesign --force --timestamp --sign "$SIGN_IDENTITY" "$DMG_PATH"
  if [[ -n "${APPLE_ID:-}" && -n "${APPLE_APP_SPECIFIC_PASSWORD:-}" && -n "${APPLE_TEAM_ID:-}" ]]; then
    xcrun notarytool submit "$DMG_PATH" \
      --apple-id "$APPLE_ID" \
      --password "$APPLE_APP_SPECIFIC_PASSWORD" \
      --team-id "$APPLE_TEAM_ID" \
      --wait
    xcrun stapler staple "$DMG_PATH"
  fi
fi

DMG_BYTES="$(stat -f%z "$DMG_PATH")"
DMG_MIB="$(awk -v b="$DMG_BYTES" 'BEGIN { printf "%.2f", b / (1024 * 1024) }')"
echo "[build_macos] Built ${DMG_NAME}: ${DMG_MIB} MiB (${DMG_BYTES} bytes)"
if [[ "$DMG_BYTES" -gt "$MAX_DMG_BYTES" ]]; then
  echo "[build_macos] ERROR: ${DMG_NAME} exceeds sanity limit (${DMG_BYTES} > ${MAX_DMG_BYTES})" >&2
  exit 1
fi

(
  cd "$DIST_DIR"
  shasum -a 256 "$DMG_NAME" > SHA256SUMS.txt
)
cat "${DIST_DIR}/SHA256SUMS.txt"
