"""Safe RGB/SMask/CMYK image extraction and rasterization for Flowing mode."""

from __future__ import annotations

import io

from typing import Any, Callable, Sequence

from PIL import Image

import pymupdf

from .utils import (
    _MAX_EMBED_IMAGE_PX,
    _MAX_IMAGE_DPI,
    _MIN_EMBED_TARGET_PX,
    logger,
)

# ---------------------------------------------------------------------------
# Safe Image Extraction (Alpha / SMask / CMYK White-Compositing & Resizing)
# ---------------------------------------------------------------------------


def _compute_proportional_target_size(w: int, h: int, max_target_px: int) -> tuple[int, int]:
    """Compute downsampled (new_w, new_h) <= max_target_px locking aspect ratio error < 0.2%."""
    max_dim = max(w, h)
    if max_dim <= max_target_px or w <= 0 or h <= 0:
        return w, h

    orig_ar = w / float(h)
    lo = max(16, max_target_px - 10)
    hi = min(max_dim, max_target_px)
    best_pair = (max(1, int(round(w * max_target_px / float(max_dim)))), max(1, int(round(h * max_target_px / float(max_dim)))))
    best_err = abs((best_pair[0] / float(best_pair[1])) - orig_ar) / orig_ar

    for cand_max in range(hi, lo - 1, -1):
        if w >= h:
            nw = cand_max
            nh = max(1, int(round(h * (cand_max / float(w)))))
        else:
            nh = cand_max
            nw = max(1, int(round(w * (cand_max / float(h)))))
        err = abs((nw / float(nh)) - orig_ar) / orig_ar
        if err < best_err:
            best_err = err
            best_pair = (nw, nh)
            if err < 0.0005:
                break
    return best_pair


def _is_low_color_graphic(rgb_img: Image.Image) -> bool:
    """Return True if RGB image is a small/low-color chart, diagram, or UI screenshot suited for PNG."""
    w, h = rgb_img.size
    if w * h < 160_000:
        return True
    sw = min(w, 96)
    sh = min(h, 96)
    sample = rgb_img.resize((max(1, sw), max(1, sh)), Image.Resampling.BILINEAR)
    try:
        raw = sample.tobytes()
        uniq = len({raw[i : i + 3] for i in range(0, len(raw), 3)})
        return uniq <= 1024
    finally:
        sample.close()


def _pil_to_safe_rgb_bytes(
    img: Image.Image,
    *,
    prefer_jpeg: bool = False,
    force_jpeg: bool = False,
    had_alpha: bool = False,
    display_w_pt: float = 0.0,
    display_h_pt: float = 0.0,
) -> tuple[bytes, str, int, int]:
    """Composite any alpha onto pure white, downsample to <=240 DPI (600..2200px), and content-aware encode."""
    work = img
    src_has_alpha = (
        had_alpha
        or work.mode in ("RGBA", "LA", "PA")
        or (work.mode == "P" and "transparency" in work.info)
    )
    try:
        if work.mode in ("RGBA", "LA", "PA") or (work.mode == "P" and "transparency" in work.info):
            rgba = work.convert("RGBA")
            white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            work = Image.alpha_composite(white, rgba).convert("RGB")
            rgba.close()
            white.close()
        elif work.mode != "RGB":
            work = work.convert("RGB")

        w, h = work.size
        if display_w_pt > 1.0 or display_h_pt > 1.0:
            phys_pt = max(float(display_w_pt), float(display_h_pt))
            dpi_cap = int(round((phys_pt / 72.0) * _MAX_IMAGE_DPI))
            max_cap = max(_MIN_EMBED_TARGET_PX, min(_MAX_EMBED_IMAGE_PX, dpi_cap))
        else:
            max_cap = _MAX_EMBED_IMAGE_PX

        if max(w, h) > max_cap:
            new_w, new_h = _compute_proportional_target_size(w, h, max_cap)
            resized = work.resize((new_w, new_h), Image.Resampling.LANCZOS)
            if work is not img:
                work.close()
            work = resized
            w, h = work.size

        use_jpeg = False
        if force_jpeg:
            use_jpeg = True
        elif not src_has_alpha:
            if prefer_jpeg and w * h >= 160_000:
                use_jpeg = True
            elif not _is_low_color_graphic(work):
                use_jpeg = True

        bio = io.BytesIO()
        if use_jpeg:
            work.save(bio, format="JPEG", quality=85, optimize=True, subsampling=0)
            return bio.getvalue(), "image/jpeg", w, h
        work.save(bio, format="PNG", compress_level=4)
        return bio.getvalue(), "image/png", w, h
    finally:
        if work is not img:
            try:
                work.close()
            except Exception:
                pass


def _pixmap_to_pil(pix: pymupdf.Pixmap) -> Image.Image:
    """Convert a PyMuPDF Pixmap (including CMYK/Gray/Alpha) safely to PIL Image."""
    target = pix
    created: list[pymupdf.Pixmap] = []
    try:
        # Handle CMYK (4 color components excluding alpha) -> convert to RGB via MuPDF ICC/CS
        n_color = target.n - target.alpha
        if n_color >= 4 or (target.colorspace is not None and target.colorspace.n >= 4):
            rgb = pymupdf.Pixmap(pymupdf.csRGB, target)
            created.append(rgb)
            target = rgb
        elif n_color == 1 and target.alpha == 0:
            rgb = pymupdf.Pixmap(pymupdf.csRGB, target)
            created.append(rgb)
            target = rgb

        mode = "RGBA" if target.alpha else "RGB"
        if target.n == 2 and target.alpha:
            mode = "LA"
        return Image.frombytes(mode, (target.width, target.height), target.samples)
    finally:
        for p in created:
            try:
                del p
            except Exception:
                pass


def _resolve_smask_xref(
    fitz_doc: pymupdf.Document,
    xref: int,
    info: dict[str, Any],
    xref_to_smask: dict[int, int] | None = None,
) -> int:
    """Resolve the /SMask image xref reliably (get_image_info omits smask; get_images & xref dict provide it)."""
    smask = int(info.get("smask") or 0)
    if smask > 0:
        return smask
    if xref > 0 and xref_to_smask:
        sm = xref_to_smask.get(xref, 0)
        if sm > 0:
            return sm
    if xref > 0:
        try:
            ktype, kval = fitz_doc.xref_get_key(xref, "SMask")
            if ktype == "xref":
                return int(str(kval).split()[0])
        except Exception:
            pass
    return 0


def _extract_safe_image_bytes(
    fitz_doc: pymupdf.Document,
    fitz_page: pymupdf.Page,
    info: dict[str, Any],
    img_rect: pymupdf.Rect,
    dpi_raster: int,
    xref_to_smask: dict[int, int] | None = None,
) -> tuple[bytes, str, int, int] | None:
    """Extract an embedded image as guaranteed non-CMYK, white-composited sRGB PNG/JPEG."""
    xref = int(info.get("xref") or 0)
    smask = _resolve_smask_xref(fitz_doc, xref, info, xref_to_smask)
    colorspace_int = int(info.get("colorspace") or 3)
    dpi = max(140, min(240, int(dpi_raster or 200)))
    disp_w_pt = max(1.0, float(img_rect.width))
    disp_h_pt = max(1.0, float(img_rect.height))

    # If image has SMask, CMYK (colorspace >= 4), or standard xref stream, decode via Pixmap
    if xref > 0:
        try:
            raw_pix = pymupdf.Pixmap(fitz_doc, xref)
            try:
                is_cmyk = (raw_pix.n - raw_pix.alpha) >= 4
                if smask > 0:
                    base_rgb = (
                        pymupdf.Pixmap(pymupdf.csRGB, raw_pix)
                        if (raw_pix.n != 3 or raw_pix.alpha)
                        else raw_pix
                    )
                    mask_pix = pymupdf.Pixmap(fitz_doc, smask)
                    try:
                        if mask_pix.n > 1:
                            mask_gray = pymupdf.Pixmap(pymupdf.csGRAY, mask_pix)
                            del mask_pix
                            mask_pix = mask_gray
                        if base_rgb.width == mask_pix.width and base_rgb.height == mask_pix.height:
                            rgba_pix = pymupdf.Pixmap(base_rgb, mask_pix)
                            pil_img = _pixmap_to_pil(rgba_pix)
                            try:
                                return _pil_to_safe_rgb_bytes(
                                    pil_img,
                                    had_alpha=True,
                                    display_w_pt=disp_w_pt,
                                    display_h_pt=disp_h_pt,
                                )
                            finally:
                                pil_img.close()
                    finally:
                        del mask_pix
                        if base_rgb is not raw_pix:
                            del base_rgb
                elif is_cmyk or raw_pix.alpha or colorspace_int >= 4:
                    has_al = bool(raw_pix.alpha)
                    pil_img = _pixmap_to_pil(raw_pix)
                    try:
                        return _pil_to_safe_rgb_bytes(
                            pil_img,
                            had_alpha=has_al,
                            display_w_pt=disp_w_pt,
                            display_h_pt=disp_h_pt,
                        )
                    finally:
                        pil_img.close()
                else:
                    pil_img = _pixmap_to_pil(raw_pix)
                    try:
                        return _pil_to_safe_rgb_bytes(
                            pil_img,
                            had_alpha=False,
                            display_w_pt=disp_w_pt,
                            display_h_pt=disp_h_pt,
                        )
                    finally:
                        pil_img.close()
            finally:
                del raw_pix
        except Exception as exc:
            logger.debug("Direct xref image extraction fallback (xref=%d): %s", xref, exc)

    # Reliable visual fallback: render clipped page bbox at dpi_raster (handles ICC/CMYK/blend/SMask)
    try:
        pix = fitz_page.get_pixmap(dpi=dpi, clip=img_rect, alpha=False)
        pil_img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        try:
            return _pil_to_safe_rgb_bytes(
                pil_img,
                had_alpha=(smask > 0),
                display_w_pt=disp_w_pt,
                display_h_pt=disp_h_pt,
            )
        finally:
            pil_img.close()
    except Exception as exc:
        logger.debug("Clipped image render failed: %s", exc)
        return None


def _render_page_rgb(
    fitz_page: pymupdf.Page,
    dpi: int,
    pdf_bytes: bytes | None = None,
    page_index: int = 0,
    max_px: int = 3600,
) -> Image.Image:
    """Render page upright to RGB PIL Image via PyMuPDF (with pypdfium2 fallback)."""
    clamped_dpi = max(140, min(320, int(dpi or 300)))
    # Clamp zoom so gigantic pages don't allocate huge bitmaps or exceed OCR dimension guardrails
    cap_px = max(1000, min(4096, int(max_px or 3600)))
    max_side_pt = max(float(fitz_page.rect.width), float(fitz_page.rect.height), 1.0)
    est_px = max_side_pt * (clamped_dpi / 72.0)
    if est_px > float(cap_px):
        clamped_dpi = max(100, int(clamped_dpi * (float(cap_px) / est_px)))

    try:
        pix = fitz_page.get_pixmap(dpi=clamped_dpi, alpha=False)
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        return img
    except Exception as exc:
        logger.debug("PyMuPDF page render fallback to pypdfium2 on p%d: %s", page_index, exc)
        if pdf_bytes is not None:
            import pypdfium2 as pdfium

            pdf_doc = pdfium.PdfDocument(pdf_bytes)
            try:
                page = pdf_doc[page_index]
                bitmap = page.render(scale=clamped_dpi / 72.0)
                return bitmap.to_pil().convert("RGB")
            finally:
                pdf_doc.close()
        raise
