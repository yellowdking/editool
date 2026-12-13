"""WPS/VML AlternateContent textboxes and smart sRGB anchored image drawings."""

from __future__ import annotations

import io

import re

from typing import Any, Callable

from docx.document import Document as DocxDocument

from docx.oxml import OxmlElement

from lxml import etree

import numpy as np

from PIL import Image

import pymupdf

from inkflow_pdf.engine.cjk_fonts import (
    astral_cjk_font_for_text,
    clean_cjk_fake_spaces,
    contains_astral_cjk,
    is_cjk_char,
    map_pdf_font,
)

from .primitives import (
    NS_A,
    NS_MC,
    NS_PIC,
    NS_R,
    NS_V,
    NS_W,
    NS_WP,
    NS_WPS,
    PT_TO_EMU,
    PT_TO_TWIPS,
    SMART_IMAGE_DPI,
    SMART_IMAGE_HARD_CAP_PX,
    SMART_IMAGE_MIN_MAX_PX,
    XML_SPACE,
    _DocPrCounter,
    _clean_xml_text,
    _pt_to_emu,
    _pt_to_twips,
    _sp_get,
    logger,
)

# ---------------------------------------------------------------------------
# Word 2016/WPS <mc:AlternateContent> Positioned Textbox & Rich Run Builder
# ---------------------------------------------------------------------------


def _build_styled_paragraph_elem(
    spans: list[Any],
    *,
    prefer_cjk: str = "",
    alignment: str = "left",
    line_spacing_pt: float | None = None,
    left_indent_pt: float = 0.0,
) -> etree._Element:
    """Build a clean ``<w:p>`` element containing rich styled ``<w:r>`` runs."""
    p_el = etree.Element(f"{{{NS_W}}}p")
    p_pr = etree.SubElement(p_el, f"{{{NS_W}}}pPr")

    spacing = etree.SubElement(p_pr, f"{{{NS_W}}}spacing")
    spacing.set(f"{{{NS_W}}}before", "0")
    spacing.set(f"{{{NS_W}}}after", "0")
    if line_spacing_pt and line_spacing_pt >= 6.0:
        spacing.set(f"{{{NS_W}}}line", str(max(120, int(round(line_spacing_pt * PT_TO_TWIPS)))))
        spacing.set(f"{{{NS_W}}}lineRule", "atLeast")

    if left_indent_pt >= 1.5:
        ind_el = etree.SubElement(p_pr, f"{{{NS_W}}}ind")
        ind_el.set(f"{{{NS_W}}}left", str(_pt_to_twips(left_indent_pt)))

    if alignment in ("center", "right", "both", "justify"):
        jc = etree.SubElement(p_pr, f"{{{NS_W}}}jc")
        jc.set(f"{{{NS_W}}}val", "both" if alignment == "justify" else alignment)

    for sp in spans:
        raw_txt = _clean_xml_text(str(_sp_get(sp, "text", "") or ""))
        txt = clean_cjk_fake_spaces(raw_txt)
        if not txt:
            continue

        r_el = etree.SubElement(p_el, f"{{{NS_W}}}r")
        r_pr = etree.SubElement(r_el, f"{{{NS_W}}}rPr")

        font_hint = str(_sp_get(sp, "font", "") or _sp_get(sp, "font_name", "") or "")
        has_astral = contains_astral_cjk(txt)
        latin_font, cjk_font = map_pdf_font(
            font_hint,
            prefer_cjk=prefer_cjk,
            has_astral=False,
        )
        if has_astral and all(not c.isascii() for c in txt if not c.isspace()):
            cjk_font = astral_cjk_font_for_text(txt)

        rfonts = etree.SubElement(r_pr, f"{{{NS_W}}}rFonts")
        rfonts.set(f"{{{NS_W}}}ascii", latin_font)
        rfonts.set(f"{{{NS_W}}}hAnsi", latin_font)
        rfonts.set(f"{{{NS_W}}}eastAsia", cjk_font)
        rfonts.set(f"{{{NS_W}}}cs", latin_font)

        if _sp_get(sp, "bold", False):
            etree.SubElement(r_pr, f"{{{NS_W}}}b")
            etree.SubElement(r_pr, f"{{{NS_W}}}bCs")
        if _sp_get(sp, "italic", False):
            etree.SubElement(r_pr, f"{{{NS_W}}}i")
            etree.SubElement(r_pr, f"{{{NS_W}}}iCs")
        if _sp_get(sp, "strikethrough", False) or _sp_get(sp, "strike", False):
            etree.SubElement(r_pr, f"{{{NS_W}}}strike")

        color_hex = _sp_get(sp, "color_hex", None)
        if color_hex:
            c_clean = str(color_hex).lstrip("#").upper()
            if re.fullmatch(r"[0-9A-F]{6}", c_clean):
                col_el = etree.SubElement(r_pr, f"{{{NS_W}}}color")
                col_el.set(f"{{{NS_W}}}val", c_clean)

        is_sup = bool(_sp_get(sp, "superscript", False))
        is_sub = bool(_sp_get(sp, "subscript", False)) and not is_sup
        raw_sz = float(_sp_get(sp, "size_pt", None) or _sp_get(sp, "font_size_pt", 10.5) or 10.5)
        if is_sup or is_sub:
            # Compensate base font size so Word's superscript/subscript scaling doesn't double-shrink glyphs
            base_sz = _sp_get(sp, "base_size_pt", None)
            size_pt = float(base_sz) if base_sz else round(raw_sz / 0.65, 1)
        else:
            size_pt = raw_sz
        half_pt = max(10, min(288, int(round(size_pt * 2.0))))
        sz = etree.SubElement(r_pr, f"{{{NS_W}}}sz")
        sz.set(f"{{{NS_W}}}val", str(half_pt))
        sz_cs = etree.SubElement(r_pr, f"{{{NS_W}}}szCs")
        sz_cs.set(f"{{{NS_W}}}val", str(half_pt))

        if _sp_get(sp, "underline", False):
            u_el = etree.SubElement(r_pr, f"{{{NS_W}}}u")
            u_el.set(f"{{{NS_W}}}val", "single")

        bg_hex = _sp_get(sp, "bg_color_hex", None) or _sp_get(sp, "highlight_hex", None)
        if bg_hex:
            bg_clean = str(bg_hex).lstrip("#").upper()
            if re.fullmatch(r"[0-9A-F]{6}", bg_clean):
                shd_el = etree.SubElement(r_pr, f"{{{NS_W}}}shd")
                shd_el.set(f"{{{NS_W}}}val", "clear")
                shd_el.set(f"{{{NS_W}}}color", "auto")
                shd_el.set(f"{{{NS_W}}}fill", bg_clean)

        if is_sup or is_sub:
            va_el = etree.SubElement(r_pr, f"{{{NS_W}}}vertAlign")
            va_el.set(f"{{{NS_W}}}val", "superscript" if is_sup else "subscript")

        t_el = etree.SubElement(r_el, f"{{{NS_W}}}t")
        t_el.text = txt
        if txt[0].isspace() or txt[-1].isspace():
            t_el.set(XML_SPACE, "preserve")

    return p_el


def build_alternate_content_textbox(
    *,
    x_pt: float,
    y_pt: float,
    w_pt: float,
    h_pt: float,
    paragraphs: list[Any],
    docpr_id: int,
    z_order: int = 251658240,
    prefer_cjk: str = "",
    page_w_pt: float = 595.28,
    page_h_pt: float = 841.89,
    max_w_pt: float | None = None,
) -> etree._Element:
    """Create a Word 2016 / WPS compliant ``<mc:AlternateContent>`` positioned textbox.

    ``<mc:Choice Requires="wps">`` holds DrawingML ``w:drawing/wp:anchor/wps:wsp``.
    ``<mc:Fallback>`` holds a lightweight VML ``w:pict/v:shape/v:textbox``.
    Strictly contains only ``w:p`` paragraphs — never nested tables or drawings.
    """
    safe_x = max(0.0, min(x_pt, max(0.0, page_w_pt - 8.0)))
    safe_y = max(0.0, min(y_pt, max(0.0, page_h_pt - 8.0)))
    # Generous width headroom (+14% + 10pt) clamped to right neighbor/page edge to prevent wrap overlap
    padded_w = max(14.0, w_pt + max(10.0, w_pt * 0.14))
    avail_w = max(12.0, page_w_pt - safe_x)
    if max_w_pt is not None and max_w_pt > 0.0:
        avail_w = min(avail_w, max(w_pt + 2.0, max_w_pt))
    safe_w = min(padded_w, avail_w)
    safe_h = max(10.0, min(h_pt + 4.0, max(10.0, page_h_pt - safe_y)))

    x_emu = _pt_to_emu(safe_x)
    y_emu = _pt_to_emu(safe_y)
    w_emu = max(PT_TO_EMU, _pt_to_emu(safe_w))
    h_emu = max(PT_TO_EMU, _pt_to_emu(safe_h))

    nsmap = {
        "mc": NS_MC,
        "w": NS_W,
        "wp": NS_WP,
        "a": NS_A,
        "wps": NS_WPS,
        "v": NS_V,
    }
    alt = etree.Element(f"{{{NS_MC}}}AlternateContent", nsmap=nsmap)

    # ---- Choice: Word 2010+ / 2016 / 365 / WPS DrawingML Textbox ----
    choice = etree.SubElement(alt, f"{{{NS_MC}}}Choice")
    choice.set("Requires", "wps")

    drawing = etree.SubElement(choice, f"{{{NS_W}}}drawing")
    anchor = etree.SubElement(
        drawing,
        f"{{{NS_WP}}}anchor",
        distT="0",
        distB="0",
        distL="0",
        distR="0",
        simplePos="0",
        relativeHeight=str(max(1, int(z_order))),
        behindDoc="0",
        locked="0",
        layoutInCell="1",
        allowOverlap="1",
    )
    etree.SubElement(anchor, f"{{{NS_WP}}}simplePos", x="0", y="0")

    pos_h = etree.SubElement(anchor, f"{{{NS_WP}}}positionH", relativeFrom="page")
    pos_h_off = etree.SubElement(pos_h, f"{{{NS_WP}}}posOffset")
    pos_h_off.text = str(x_emu)

    pos_v = etree.SubElement(anchor, f"{{{NS_WP}}}positionV", relativeFrom="page")
    pos_v_off = etree.SubElement(pos_v, f"{{{NS_WP}}}posOffset")
    pos_v_off.text = str(y_emu)

    etree.SubElement(anchor, f"{{{NS_WP}}}extent", cx=str(w_emu), cy=str(h_emu))
    etree.SubElement(anchor, f"{{{NS_WP}}}effectExtent", l="0", t="0", r="0", b="0")
    etree.SubElement(anchor, f"{{{NS_WP}}}wrapNone")
    etree.SubElement(
        anchor,
        f"{{{NS_WP}}}docPr",
        id=str(docpr_id),
        name=f"TextBox {docpr_id}",
    )
    cnv_gf = etree.SubElement(anchor, f"{{{NS_WP}}}cNvGraphicFramePr")
    etree.SubElement(cnv_gf, f"{{{NS_A}}}graphicFrameLocks", noChangeAspect="0")

    graphic = etree.SubElement(anchor, f"{{{NS_A}}}graphic")
    graphic_data = etree.SubElement(
        graphic,
        f"{{{NS_A}}}graphicData",
        uri=NS_WPS,
    )
    wsp = etree.SubElement(graphic_data, f"{{{NS_WPS}}}wsp")
    etree.SubElement(wsp, f"{{{NS_WPS}}}cNvSpPr", txBox="1")

    sp_pr = etree.SubElement(wsp, f"{{{NS_WPS}}}spPr")
    xfrm = etree.SubElement(sp_pr, f"{{{NS_A}}}xfrm")
    etree.SubElement(xfrm, f"{{{NS_A}}}off", x="0", y="0")
    etree.SubElement(xfrm, f"{{{NS_A}}}ext", cx=str(w_emu), cy=str(h_emu))
    prst_geom = etree.SubElement(sp_pr, f"{{{NS_A}}}prstGeom", prst="rect")
    etree.SubElement(prst_geom, f"{{{NS_A}}}avLst")
    etree.SubElement(sp_pr, f"{{{NS_A}}}noFill")
    ln = etree.SubElement(sp_pr, f"{{{NS_A}}}ln")
    etree.SubElement(ln, f"{{{NS_A}}}noFill")

    txbx = etree.SubElement(wsp, f"{{{NS_WPS}}}txbx")
    txbx_content = etree.SubElement(txbx, f"{{{NS_W}}}txbxContent")

    fallback_lines: list[str] = []
    for para_entry in paragraphs:
        if isinstance(para_entry, dict) and "spans" in para_entry:
            para_spans = para_entry.get("spans") or []
            p_indent = float(para_entry.get("left_indent_pt", 0.0) or 0.0)
            p_ls = para_entry.get("line_spacing_pt")
            p_align = str(para_entry.get("alignment", "left") or "left")
        else:
            para_spans = para_entry
            p_indent = 0.0
            p_ls = None
            p_align = "left"

        p_el = _build_styled_paragraph_elem(
            para_spans,
            prefer_cjk=prefer_cjk,
            alignment=p_align,
            line_spacing_pt=p_ls,
            left_indent_pt=p_indent,
        )
        if p_el.find(f"{{{NS_W}}}r") is not None:
            txbx_content.append(p_el)
            line_txt = "".join(
                clean_cjk_fake_spaces(_clean_xml_text(str(_sp_get(s, "text", "") or "")))
                for s in para_spans
            )
            if line_txt:
                fallback_lines.append(line_txt)

    if len(txbx_content) == 0:
        etree.SubElement(txbx_content, f"{{{NS_W}}}p")

    body_pr = etree.SubElement(
        wsp,
        f"{{{NS_WPS}}}bodyPr",
        rot="0",
        spcFirstLastPara="0",
        vertOverflow="overflow",
        horzOverflow="overflow",
        vert="horz",
        wrap="square",
        lIns="0",
        tIns="0",
        rIns="0",
        bIns="0",
        numCol="1",
        spcCol="0",
        rtlCol="0",
        fromWordArt="0",
        anchor="t",
        anchorCtr="0",
        forceAA="0",
        compatLnSpc="1",
    )
    tx_warp = etree.SubElement(body_pr, f"{{{NS_A}}}prstTxWarp", prst="textNoShape")
    etree.SubElement(tx_warp, f"{{{NS_A}}}avLst")
    etree.SubElement(body_pr, f"{{{NS_A}}}spAutoFit")

    # ---- Fallback: Lightweight VML Textbox for legacy Word readers ----
    fallback = etree.SubElement(alt, f"{{{NS_MC}}}Fallback")
    pict = etree.SubElement(fallback, f"{{{NS_W}}}pict")
    v_style = (
        f"position:absolute;margin-left:{safe_x:.2f}pt;margin-top:{safe_y:.2f}pt;"
        f"width:{safe_w:.2f}pt;height:{safe_h:.2f}pt;z-index:{docpr_id};"
        f"mso-position-horizontal-relative:page;mso-position-vertical-relative:page"
    )
    v_shape = etree.SubElement(
        pict,
        f"{{{NS_V}}}shape",
        id=f"_x0000_s{1024 + docpr_id}",
        style=v_style,
        filled="f",
        stroked="f",
    )
    v_textbox = etree.SubElement(v_shape, f"{{{NS_V}}}textbox", inset="0,0,0,0")
    fb_content = etree.SubElement(v_textbox, f"{{{NS_W}}}txbxContent")
    if fallback_lines:
        for line_txt in fallback_lines:
            fb_p = etree.SubElement(fb_content, f"{{{NS_W}}}p")
            fb_r = etree.SubElement(fb_p, f"{{{NS_W}}}r")
            fb_t = etree.SubElement(fb_r, f"{{{NS_W}}}t")
            fb_t.text = line_txt
            if line_txt[0].isspace() or line_txt[-1].isspace():
                fb_t.set(XML_SPACE, "preserve")
    else:
        etree.SubElement(fb_content, f"{{{NS_W}}}p")

    return alt


# ---------------------------------------------------------------------------
# Smart 240 DPI Aspect-Locked Image Downsampling & PNG/JPEG Encoding
# ---------------------------------------------------------------------------


def _compute_aspect_locked_dims(orig_w: int, orig_h: int, max_dim_px: int) -> tuple[int, int]:
    """Scale ``(orig_w, orig_h)`` to fit ``max_dim_px`` with aspect-ratio error < 0.2%."""
    long_side = max(orig_w, orig_h)
    if long_side <= max_dim_px:
        return orig_w, orig_h

    orig_ar = orig_w / float(max(1, orig_h))
    scale = max_dim_px / float(long_side)
    base_w = max(1, int(round(orig_w * scale)))
    base_h = max(1, int(round(orig_h * scale)))

    best_pair = (base_w, base_h)
    best_err = abs((base_w / float(base_h)) - orig_ar) / orig_ar
    if best_err < 0.0015:
        return best_pair

    for dw in (-1, 0, 1):
        cw = max(1, min(max_dim_px, base_w + dw))
        for dh in (-1, 0, 1):
            ch = max(1, min(max_dim_px, base_h + dh))
            err = abs((cw / float(ch)) - orig_ar) / orig_ar
            if err < best_err:
                best_err = err
                best_pair = (cw, ch)
    return best_pair


def _encode_smart_image(
    pil_im: Image.Image,
    *,
    disp_w_pt: float = 0.0,
    disp_h_pt: float = 0.0,
    had_alpha: bool = False,
    force_jpeg: bool = False,
) -> tuple[bytes, int, int] | None:
    """Downsample to 240 DPI display cap (600..2200px) and encode as PNG or JPEG(quality=85)."""
    w, h = pil_im.size
    if w <= 0 or h <= 0:
        return None

    alpha_present = had_alpha or (
        pil_im.mode in ("RGBA", "LA", "PA")
        or (pil_im.mode == "P" and "transparency" in pil_im.info)
    )
    if alpha_present:
        rgba = pil_im.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        rgb_im = Image.alpha_composite(bg, rgba).convert("RGB")
    elif pil_im.mode != "RGB":
        rgb_im = pil_im.convert("RGB")
    else:
        rgb_im = pil_im

    if disp_w_pt > 1.0 or disp_h_pt > 1.0:
        disp_long_pt = max(disp_w_pt, disp_h_pt)
        target_px = int(round(disp_long_pt * SMART_IMAGE_DPI / 72.0))
        max_px = max(SMART_IMAGE_MIN_MAX_PX, min(SMART_IMAGE_HARD_CAP_PX, target_px))
    else:
        max_px = SMART_IMAGE_HARD_CAP_PX

    new_w, new_h = _compute_aspect_locked_dims(w, h, max_px)
    if (new_w, new_h) != (w, h):
        # Fast integer box pre-reduction on huge 48MP images before Lanczos filter
        reduce_factor = min(w // max(1, new_w), h // max(1, new_h)) // 2
        if reduce_factor >= 2:
            rgb_im = rgb_im.reduce(reduce_factor)
        rgb_im = rgb_im.resize((new_w, new_h), resample=Image.Resampling.LANCZOS)

    use_jpeg = False
    if force_jpeg and not alpha_present:
        use_jpeg = True
    elif not alpha_present and (new_w * new_h) >= 160_000:
        tw = min(128, new_w)
        th = min(128, new_h)
        thumb = np.asarray(
            rgb_im.resize((tw, th), resample=Image.Resampling.NEAREST),
            dtype=np.uint8,
        )
        flat_h = float(np.mean(np.all(thumb[:, 1:, :] == thumb[:, :-1, :], axis=2))) if tw > 1 else 1.0
        flat_v = float(np.mean(np.all(thumb[1:, :, :] == thumb[:-1, :, :], axis=2))) if th > 1 else 1.0
        flat_ratio = 0.5 * (flat_h + flat_v)
        unique_colors = int(np.unique(thumb.reshape(-1, 3), axis=0).shape[0])
        if flat_ratio < 0.55 or unique_colors > 1024:
            use_jpeg = True

    buf = io.BytesIO()
    if use_jpeg:
        rgb_im.save(buf, format="JPEG", quality=85, optimize=True)
    else:
        rgb_im.save(buf, format="PNG", compress_level=4)
    return buf.getvalue(), new_w, new_h


def _normalize_image_to_srgb_png(
    img_bytes: bytes,
    *,
    disp_w_pt: float = 0.0,
    disp_h_pt: float = 0.0,
) -> tuple[bytes, int, int] | None:
    """Decode image bytes via Pillow, downsample to 240 DPI cap, and encode cleanly as sRGB."""
    try:
        with Image.open(io.BytesIO(img_bytes)) as im:
            im.load()
            return _encode_smart_image(im, disp_w_pt=disp_w_pt, disp_h_pt=disp_h_pt)
    except Exception:
        return None


def _extract_pixmap_srgb_png(
    pdf_doc: pymupdf.Document,
    xref: int,
    smask: int = 0,
    *,
    disp_w_pt: float = 0.0,
    disp_h_pt: float = 0.0,
) -> tuple[bytes, int, int] | None:
    """Extract PDF image xref via MuPDF Pixmap (CMYK/SMask safe) with smart 240 DPI encoding."""
    pix = None
    mask_pix = None
    combined = None
    had_alpha = bool(smask and smask > 0)
    try:
        pix = pymupdf.Pixmap(pdf_doc, xref)
        if pix.alpha:
            had_alpha = True
        if pix.colorspace is None or pix.colorspace.n != 3:
            rgb_pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
            pix = rgb_pix

        if smask and smask > 0:
            try:
                mask_pix = pymupdf.Pixmap(pdf_doc, smask)
                if mask_pix.width == pix.width and mask_pix.height == pix.height:
                    if mask_pix.colorspace is not None and mask_pix.colorspace.n != 1:
                        mask_pix = pymupdf.Pixmap(pymupdf.csGRAY, mask_pix)
                    if pix.alpha:
                        pix = pymupdf.Pixmap(pix, 0)
                    combined = pymupdf.Pixmap(pix, mask_pix)
                    pix = combined
                    had_alpha = True
            except Exception:
                pass

        mode = "RGBA" if pix.alpha else "RGB"
        pil_im = Image.frombytes(mode, (pix.width, pix.height), pix.samples)
        return _encode_smart_image(
            pil_im,
            disp_w_pt=disp_w_pt,
            disp_h_pt=disp_h_pt,
            had_alpha=had_alpha,
        )
    except Exception:
        try:
            raw = pdf_doc.extract_image(xref)
            if raw and raw.get("image"):
                return _normalize_image_to_srgb_png(
                    raw["image"],
                    disp_w_pt=disp_w_pt,
                    disp_h_pt=disp_h_pt,
                )
        except Exception:
            return None
        return None


def build_anchored_image_drawing(
    *,
    r_id: str,
    x_pt: float,
    y_pt: float,
    w_pt: float,
    h_pt: float,
    docpr_id: int,
    behind_doc: bool = True,
    z_order: int = 251657216,
    name: str = "",
) -> etree._Element:
    """Build a normative DrawingML ``<w:drawing><wp:anchor relativeFrom="page">`` picture."""
    x_emu = _pt_to_emu(max(0.0, x_pt))
    y_emu = _pt_to_emu(max(0.0, y_pt))
    w_emu = max(PT_TO_EMU, _pt_to_emu(max(2.0, w_pt)))
    h_emu = max(PT_TO_EMU, _pt_to_emu(max(2.0, h_pt)))
    img_name = name or f"Picture {docpr_id}"

    nsmap = {
        "w": NS_W,
        "wp": NS_WP,
        "a": NS_A,
        "pic": NS_PIC,
        "r": NS_R,
    }
    drawing = etree.Element(f"{{{NS_W}}}drawing", nsmap=nsmap)
    anchor = etree.SubElement(
        drawing,
        f"{{{NS_WP}}}anchor",
        distT="0",
        distB="0",
        distL="0",
        distR="0",
        simplePos="0",
        relativeHeight=str(max(1, int(z_order))),
        behindDoc="1" if behind_doc else "0",
        locked="0",
        layoutInCell="1",
        allowOverlap="1",
    )
    etree.SubElement(anchor, f"{{{NS_WP}}}simplePos", x="0", y="0")

    pos_h = etree.SubElement(anchor, f"{{{NS_WP}}}positionH", relativeFrom="page")
    pos_h_off = etree.SubElement(pos_h, f"{{{NS_WP}}}posOffset")
    pos_h_off.text = str(x_emu)

    pos_v = etree.SubElement(anchor, f"{{{NS_WP}}}positionV", relativeFrom="page")
    pos_v_off = etree.SubElement(pos_v, f"{{{NS_WP}}}posOffset")
    pos_v_off.text = str(y_emu)

    etree.SubElement(anchor, f"{{{NS_WP}}}extent", cx=str(w_emu), cy=str(h_emu))
    etree.SubElement(anchor, f"{{{NS_WP}}}effectExtent", l="0", t="0", r="0", b="0")
    etree.SubElement(anchor, f"{{{NS_WP}}}wrapNone")
    etree.SubElement(anchor, f"{{{NS_WP}}}docPr", id=str(docpr_id), name=img_name)
    cnv_gf = etree.SubElement(anchor, f"{{{NS_WP}}}cNvGraphicFramePr")
    etree.SubElement(cnv_gf, f"{{{NS_A}}}graphicFrameLocks", noChangeAspect="1")

    graphic = etree.SubElement(anchor, f"{{{NS_A}}}graphic")
    graphic_data = etree.SubElement(graphic, f"{{{NS_A}}}graphicData", uri=NS_PIC)
    pic = etree.SubElement(graphic_data, f"{{{NS_PIC}}}pic")

    nv_pic_pr = etree.SubElement(pic, f"{{{NS_PIC}}}nvPicPr")
    etree.SubElement(nv_pic_pr, f"{{{NS_PIC}}}cNvPr", id=str(docpr_id), name=img_name)
    etree.SubElement(nv_pic_pr, f"{{{NS_PIC}}}cNvPicPr")

    blip_fill = etree.SubElement(pic, f"{{{NS_PIC}}}blipFill")
    blip = etree.SubElement(blip_fill, f"{{{NS_A}}}blip")
    blip.set(f"{{{NS_R}}}embed", r_id)
    stretch = etree.SubElement(blip_fill, f"{{{NS_A}}}stretch")
    etree.SubElement(stretch, f"{{{NS_A}}}fillRect")

    sp_pr = etree.SubElement(pic, f"{{{NS_PIC}}}spPr")
    xfrm = etree.SubElement(sp_pr, f"{{{NS_A}}}xfrm")
    etree.SubElement(xfrm, f"{{{NS_A}}}off", x="0", y="0")
    etree.SubElement(xfrm, f"{{{NS_A}}}ext", cx=str(w_emu), cy=str(h_emu))
    prst_geom = etree.SubElement(sp_pr, f"{{{NS_A}}}prstGeom", prst="rect")
    etree.SubElement(prst_geom, f"{{{NS_A}}}avLst")

    return drawing


def _attach_anchored_image(
    doc: DocxDocument,
    anchor_p: etree._Element,
    img_bytes: bytes,
    *,
    x_pt: float,
    y_pt: float,
    w_pt: float,
    h_pt: float,
    docpr_counter: _DocPrCounter,
    behind_doc: bool = True,
    z_order: int = 251657216,
    name: str = "",
) -> bool:
    """Register image bytes on ``doc.part`` and append an anchored drawing run to ``anchor_p``."""
    try:
        r_id, _ = doc.part.get_or_add_image(io.BytesIO(img_bytes))
    except Exception as exc:
        logger.warning("Failed to add image to docx part: %s", exc)
        return False

    docpr_id = docpr_counter.next()
    drawing = build_anchored_image_drawing(
        r_id=r_id,
        x_pt=x_pt,
        y_pt=y_pt,
        w_pt=w_pt,
        h_pt=h_pt,
        docpr_id=docpr_id,
        behind_doc=behind_doc,
        z_order=z_order,
        name=name or f"Image {docpr_id}",
    )
    run_el = OxmlElement("w:r")
    run_el.append(drawing)
    anchor_p.append(run_el)
    return True
