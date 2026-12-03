"""Programmatic multi-resolution Windows `.ico` generator for EdiTool.

Renders the EdiTool minimalist brand mark (monochrome ink tile + translucent
source PDF sheet + crisp converted DOCX sheet + indigo ink-flow badge) via
supersampled 1024x1024 -> 512x512 Pillow vector geometry and exports a
7-resolution Windows `.ico` (`16, 24, 32, 48, 64, 128, 256` px) at
`packaging/assets/app.ico`.
"""

from __future__ import annotations

import io
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw

ICO_SIZES: tuple[int, ...] = (16, 24, 32, 48, 64, 128, 256)
ICNS_ICONSET_SPECS: tuple[tuple[str, int], ...] = (
    ("icon_16x16.png", 16),
    ("icon_16x16@2x.png", 32),
    ("icon_32x32.png", 32),
    ("icon_32x32@2x.png", 64),
    ("icon_128x128.png", 128),
    ("icon_128x128@2x.png", 256),
    ("icon_256x256.png", 256),
    ("icon_256x256@2x.png", 512),
    ("icon_512x512.png", 512),
    ("icon_512x512@2x.png", 1024),
)
DEFAULT_ICO_PATH = Path(__file__).resolve().parent / "assets" / "app.ico"
DEFAULT_ICNS_PATH = Path(__file__).resolve().parent / "assets" / "app.icns"


def render_brand_master(master_size: int = 512) -> Image.Image:
    """Render the EdiTool brand icon on a supersampled canvas and downsample to ``master_size``."""
    # Draw on 2x supersampled canvas (1024x1024 for 512x512 master) for crisp anti-aliased edges
    ss = max(1024, master_size * 2)
    scale = ss / 28.0

    def _s(v: float) -> int:
        return int(round(v * scale))

    canvas = Image.new("RGBA", (ss, ss), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas, "RGBA")

    # 1. Rounded monochrome obsidian ink tile (#18181B with #2E2E36 subtle rim)
    bg_color = (24, 24, 27, 255)
    rim_color = (46, 46, 54, 255)
    draw.rounded_rectangle(
        [_s(0.8), _s(0.8), _s(27.2), _s(27.2)],
        radius=_s(6.8),
        fill=bg_color,
        outline=rim_color,
        width=max(2, _s(0.85)),
    )

    # 2. Back translucent source PDF page (alpha-composited on dedicated layer)
    back_layer = Image.new("RGBA", (ss, ss), (0, 0, 0, 0))
    back_draw = ImageDraw.Draw(back_layer, "RGBA")
    back_draw.rounded_rectangle(
        [_s(5.4), _s(5.2), _s(17.0), _s(18.6)],
        radius=_s(2.3),
        fill=(255, 255, 255, 38),
        outline=(255, 255, 255, 132),
        width=max(2, _s(1.05)),
    )
    canvas = Image.alpha_composite(canvas, back_layer)

    # 3. Soft shadow + front crisp converted DOCX sheet (#FAFAFA)
    shadow_layer = Image.new("RGBA", (ss, ss), (0, 0, 0, 0))
    shadow_draw = ImageDraw.Draw(shadow_layer, "RGBA")
    shadow_draw.rounded_rectangle(
        [_s(9.2), _s(8.9), _s(22.4), _s(23.1)],
        radius=_s(2.5),
        fill=(0, 0, 0, 96),
    )
    canvas = Image.alpha_composite(canvas, shadow_layer)

    draw = ImageDraw.Draw(canvas, "RGBA")
    draw.rounded_rectangle(
        [_s(9.5), _s(8.4), _s(22.2), _s(22.4)],
        radius=_s(2.5),
        fill=(250, 250, 250, 255),
    )

    # 4. Typography flow bars on converted DOCX sheet
    accent = (79, 70, 229, 255)  # Indigo #4F46E5
    draw.rounded_rectangle(
        [_s(11.9), _s(11.4), _s(19.6), _s(13.35)],
        radius=_s(0.95),
        fill=accent,
    )
    draw.rounded_rectangle(
        [_s(11.9), _s(14.75), _s(18.2), _s(16.3)],
        radius=_s(0.75),
        fill=(113, 113, 122, 255),  # #71717A
    )
    draw.rounded_rectangle(
        [_s(11.9), _s(17.65), _s(16.5), _s(19.2)],
        radius=_s(0.75),
        fill=(161, 161, 170, 255),  # #A1A1AA
    )

    # 5. Surgical indigo ink-flow badge at bottom-right with dark cutout ring
    cx, cy = _s(21.0), _s(20.8)
    r_outer = _s(4.35)
    r_inner = _s(3.45)
    draw.ellipse([cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer], fill=bg_color)
    draw.ellipse([cx - r_inner, cy - r_inner, cx + r_inner, cy + r_inner], fill=accent)
    r_dot = max(2, _s(1.15))
    draw.ellipse(
        [cx - _s(0.9) - r_dot, cy - _s(0.9) - r_dot, cx - _s(0.9) + r_dot, cy - _s(0.9) + r_dot],
        fill=(199, 210, 254, 210),
    )

    return canvas.resize((master_size, master_size), Image.Resampling.LANCZOS)


def _encode_bmp_dib_frame(img_rgba: Image.Image) -> bytes:
    """Encode an RGBA image as a 32-bit BGRA BITMAPINFOHEADER DIB + 1-bit AND mask."""
    w, h = img_rgba.size
    rgba = img_rgba.tobytes()

    # Bottom-up BGRA pixel buffer
    xor_rows: list[bytes] = []
    and_row_stride = ((w + 31) // 32) * 4
    and_rows: list[bytes] = []

    for y in range(h - 1, -1, -1):
        row_off = y * w * 4
        bgra_row = bytearray(w * 4)
        and_row = bytearray(and_row_stride)
        for x in range(w):
            px = row_off + x * 4
            r, g, b, a = rgba[px], rgba[px + 1], rgba[px + 2], rgba[px + 3]
            dst = x * 4
            bgra_row[dst] = b
            bgra_row[dst + 1] = g
            bgra_row[dst + 2] = r
            bgra_row[dst + 3] = a
            if a == 0:
                and_row[x >> 3] |= 0x80 >> (x & 7)
        xor_rows.append(bytes(bgra_row))
        and_rows.append(bytes(and_row))

    xor_bytes = b"".join(xor_rows)
    and_bytes = b"".join(and_rows)
    bih = struct.pack(
        "<IIIHHIIIIII",
        40,  # biSize
        w,  # biWidth
        h * 2,  # biHeight (XOR + AND mask combined height per ICO spec)
        1,  # biPlanes
        32,  # biBitCount
        0,  # biCompression (BI_RGB)
        len(xor_bytes) + len(and_bytes),  # biSizeImage
        0,
        0,
        0,
        0,
    )
    return bih + xor_bytes + and_bytes


def _encode_png_frame(img_rgba: Image.Image) -> bytes:
    buf = io.BytesIO()
    img_rgba.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def build_ico_bytes(master_512: Image.Image, sizes: tuple[int, ...] = ICO_SIZES) -> bytes:
    """Pack multi-size `.ico` binary (32-bit DIB for <=48px, PNG for >=64px)."""
    frames: list[tuple[int, bytes]] = []
    for sz in sizes:
        resized = master_512.resize((sz, sz), Image.Resampling.LANCZOS)
        payload = _encode_bmp_dib_frame(resized) if sz <= 48 else _encode_png_frame(resized)
        frames.append((sz, payload))

    header = struct.pack("<HHH", 0, 1, len(frames))
    offset = 6 + 16 * len(frames)
    entries: list[bytes] = []
    blobs: list[bytes] = []

    for sz, payload in frames:
        b_dim = 0 if sz >= 256 else sz
        entries.append(
            struct.pack(
                "<BBBBHHII",
                b_dim,
                b_dim,
                0,
                0,
                1,
                32,
                len(payload),
                offset,
            )
        )
        blobs.append(payload)
        offset += len(payload)

    return header + b"".join(entries) + b"".join(blobs)


def inspect_ico_sizes(ico_path: str | Path) -> list[int]:
    """Read the ICO directory header and return all frame widths in order."""
    raw = Path(ico_path).read_bytes()
    reserved, ico_type, count = struct.unpack_from("<HHH", raw, 0)
    if reserved != 0 or ico_type != 1 or count <= 0:
        raise ValueError(f"Invalid ICO header in {ico_path}")
    widths: list[int] = []
    for idx in range(count):
        b_width = raw[6 + idx * 16]
        widths.append(256 if b_width == 0 else int(b_width))
    return widths


def render_macos_icon_master(canvas_size: int = 1024) -> Image.Image:
    """Render macOS Big Sur+ squircle-padded icon (824/1024 safe area inside transparent canvas)."""
    inner_size = max(16, int(round(canvas_size * (824.0 / 1024.0))))
    inner = render_brand_master(inner_size)

    # Clip to crisp macOS rounded-rectangle silhouette (squircle-like radius)
    mask = Image.new("L", (inner_size, inner_size), 0)
    mask_draw = ImageDraw.Draw(mask)
    radius = max(4, int(round(inner_size * (185.0 / 824.0))))
    mask_draw.rounded_rectangle([0, 0, inner_size - 1, inner_size - 1], radius=radius, fill=255)
    clipped = Image.new("RGBA", (inner_size, inner_size), (0, 0, 0, 0))
    clipped.paste(inner, (0, 0), mask)

    canvas = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    offset = (canvas_size - inner_size) // 2
    canvas.paste(clipped, (offset, offset), clipped)
    return canvas


def generate_app_icns(output_path: str | Path = DEFAULT_ICNS_PATH) -> Path:
    """Generate `packaging/assets/app.icns` via `iconutil` on macOS or Pillow fallback."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    master_1024 = render_macos_icon_master(1024)

    if sys.platform == "darwin" and shutil.which("iconutil"):
        with tempfile.TemporaryDirectory(prefix="editool_iconset_") as tmp_dir:
            iconset_dir = Path(tmp_dir) / "EdiTool.iconset"
            iconset_dir.mkdir(parents=True, exist_ok=True)
            for fname, px in ICNS_ICONSET_SPECS:
                frame = (
                    master_1024
                    if px == 1024
                    else master_1024.resize((px, px), Image.Resampling.LANCZOS)
                )
                frame.save(iconset_dir / fname, format="PNG", optimize=True)
            subprocess.run(
                ["iconutil", "-c", "icns", str(iconset_dir), "-o", str(out)],
                check=True,
            )
    else:
        append_frames = [
            master_1024.resize((sz, sz), Image.Resampling.LANCZOS)
            for sz in (16, 32, 64, 128, 256, 512)
        ]
        master_1024.save(out, format="ICNS", append_images=append_frames)

    if not out.is_file() or out.stat().st_size <= 0:
        raise RuntimeError(f"Failed to generate ICNS icon at {out}")
    return out


def generate_app_ico(output_path: str | Path = DEFAULT_ICO_PATH) -> Path:
    """Generate `packaging/assets/app.ico` with all 7 standard Windows icon sizes."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    master = render_brand_master(512)
    ico_bytes = build_ico_bytes(master, ICO_SIZES)
    out.write_bytes(ico_bytes)

    actual_sizes = inspect_ico_sizes(out)
    if tuple(actual_sizes) != ICO_SIZES:
        raise RuntimeError(f"ICO size mismatch: expected {ICO_SIZES}, got {actual_sizes}")
    return out


if __name__ == "__main__":
    want_icns = "--icns" in sys.argv[1:] or sys.platform == "darwin"
    if "--ico" in sys.argv[1:] or not want_icns:
        generated = generate_app_ico()
        print(f"[icon_gen] Wrote {generated} ({generated.stat().st_size:,} bytes, sizes={list(ICO_SIZES)})")
    if want_icns:
        icns_out = generate_app_icns()
        print(f"[icon_gen] Wrote {icns_out} ({icns_out.stat().st_size:,} bytes)")
