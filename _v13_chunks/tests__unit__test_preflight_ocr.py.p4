    ImageDraw.Draw(gray_div_im).text((120, 300), "第六章", fill=(20, 20, 20), font=_load_pil_cjk_font(40))
    b_div = io.BytesIO()
    gray_div_im.save(b_div, format="PNG")

    dark_still_im = Image.new("RGB", (600, 900), (250, 250, 250))
    ImageDraw.Draw(dark_still_im).rectangle([40, 60, 560, 480], fill=(35, 35, 35))
    ImageDraw.Draw(dark_still_im).text((60, 540), "正文内容", fill=(20, 20, 20), font=_load_pil_cjk_font(36))
    b_still = io.BytesIO()
    dark_still_im.save(b_still, format="PNG")

    for raw_png in (b_div.getvalue(), b_still.getvalue()):
        pg = fdoc.new_page(width=400, height=600)
        pg.insert_image(pymupdf.Rect(0, 0, 400, 600), stream=raw_png)
    sub_pdf_bytes = fdoc.tobytes()
    fdoc.close()

    pre_subset = PreprocessedDoc(
        pdf_bytes=sub_pdf_bytes,
        meta=PreprocessMeta(
            original_page_count=445,
            selected_pages=[263, 329],
            page_geometries=[
                PageGeometry(page_index=0, source_page_index=263, width_pt=400.0, height_pt=600.0),
                PageGeometry(page_index=1, source_page_index=329, width_pt=400.0, height_pt=600.0),
            ],
        ),
        page_analyses=[
            PageAnalysis(page_index=0, page_type=PageType.SCANNED, width_pt=400.0, height_pt=600.0),
            PageAnalysis(page_index=1, page_type=PageType.SCANNED, width_pt=400.0, height_pt=600.0),
        ],
    )

    class _SeqOCR(OCRBackend):
        def __init__(self) -> None:
            self.calls = 0

        @property
        def name(self) -> str:
            return "seq_mock"

        def is_available(self) -> bool:
            return True

        def available_languages(self) -> list[str]:
            return ["zh-Hans"]

        def unavailable_reason(self) -> str:
            return ""

        def recognize(self, image, lang_hint: str = "zh-Hans") -> OCRPageResult:
            self.calls += 1
            if self.calls == 1:
                return OCRPageResult(
                    lines=[
                        OCRLine("Cruel", (80, 100, 220, 140)),
                        OCRLine("Optimism", (80, 150, 280, 190)),
                        OCRLine("第六章", (80, 310, 220, 354)),
                        OCRLine("美好生活之后的僵局", (80, 376, 440, 424)),
                        OCRLine("《暂停》、《人力资源》和不稳定当下", (80, 456, 520, 484)),
                    ],
                    image_width=600,
                    image_height=900,
                )
            return OCRPageResult(
                lines=[
                    OCRLine("SURVEILLANCE CAMERA GETTING", (80, 120, 480, 156)),
                    OCRLine("剧照下方的正文段落内容完整保留。", (80, 540, 520, 580)),
                ],
                image_width=600,
                image_height=900,
            )

    seq_ocr = _SeqOCR()
    doc_sub, stats_sub = convert_flowing(
        pre_subset,
        _make_ocr_opts(mode=ConvertMode.FLOWING, ocr_mode=OCRMode.AUTO, body_only=True, body_only_keep_toc=True),
        ocr=seq_ocr,
    )
    assert seq_ocr.calls == 2
    assert stats_sub.skipped_non_body_pages == 0
    assert stats_sub.converted_pages == 2
    out_paras = [p.text for p in doc_sub.paragraphs if p.text.strip()]
    assert "第六章 美好生活之后的僵局" in out_paras
    assert "剧照下方的正文段落内容完整保留。" in out_paras
    assert not any("不稳定当下SURVEILLANCE" in t for t in out_paras)




