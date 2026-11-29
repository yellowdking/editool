    gray_div_im = Image.new("RGB", (600, 900), (195, 195, 195))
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


def test_v131_official_ocr_routing_ci_isolation_and_wan_timeout_tiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify v1.3.1 OFFICIAL_OCR_HUB_URL routing, 'fast' official pin, CI 0ms isolation, and WAN timeout tiers."""
    import inspect
    import socket as _socket

    from inkflow_pdf.engine.ocr import (
        AutoFallbackOCRBackend,
        DEFAULT_OCR_HUB_URL,
        OCRHubBackend,
        OFFICIAL_OCR_HUB_URL,
        clear_ocr_hub_probe_cache,
        probe_ocr_hub,
        resolve_ocr_backend,
    )
    import inkflow_pdf.engine.ocr.ocr_hub as hub_mod

    assert DEFAULT_OCR_HUB_URL == ""
    assert OFFICIAL_OCR_HUB_URL == "43.155.231.14:18620"

    # 1. Verify default timeouts and model tier on OCRHubBackend & probe_ocr_hub
    b_def = OCRHubBackend()
    try:
        assert b_def._model == "fast"
        assert b_def._client is not None
        assert b_def._client.connect_timeout == pytest.approx(4.0)
        assert b_def._client.read_timeout == pytest.approx(60.0)
    finally:
        b_def.close()

    sig_probe = inspect.signature(probe_ocr_hub)
    assert sig_probe.parameters["url"].default == ""
    assert sig_probe.parameters["timeout"].default == pytest.approx(6.0)
    assert sig_probe.parameters["use_official"].default is False

    # 2. _resolve_hub_settings: official/auto ignore custom URL/key & force 'fast' even on legacy 'accurate' config
    monkeypatch.delenv("EDITOOL_OCR_HUB_URL", raising=False)
    monkeypatch.delenv("OCR_HUB_URL", raising=False)
    monkeypatch.delenv("EDITOOL_OCR_HUB_KEY", raising=False)
    monkeypatch.delenv("OCR_HUB_API_KEY", raising=False)
    monkeypatch.delenv("EDITOOL_OCR_HUB_MODEL", raising=False)
    monkeypatch.delenv("OCR_HUB_MODEL", raising=False)

    saved_custom_opts = _make_ocr_opts(
        ocr_provider="auto",
        ocr_hub_url="192.168.10.20:18620",
        ocr_hub_key="private-custom-key",
        ocr_hub_model="accurate",
    )
    assert hub_mod._resolve_hub_settings(saved_custom_opts) == (
        "auto",
        OFFICIAL_OCR_HUB_URL,
        "",
        "fast",
    )
    assert hub_mod._resolve_hub_settings(
        _make_ocr_opts(
            ocr_provider="official",
            ocr_hub_url="192.168.10.20:18620",
            ocr_hub_key="private-custom-key",
            ocr_hub_model="accurate",
        )
    ) == ("official", OFFICIAL_OCR_HUB_URL, "", "fast")

    # Explicit EDITOOL_OCR_HUB_MODEL=accurate overrides official model pin
    monkeypatch.setenv("EDITOOL_OCR_HUB_MODEL", "accurate")
    assert hub_mod._resolve_hub_settings(saved_custom_opts)[3] == "accurate"
    monkeypatch.delenv("EDITOOL_OCR_HUB_MODEL", raising=False)

    # Custom / ocr_hub mode uses user's custom URL, key, and model
    assert hub_mod._resolve_hub_settings(
        _make_ocr_opts(
            ocr_provider="custom",
            ocr_hub_url="192.168.10.20:18620",
            ocr_hub_key="private-custom-key",
            ocr_hub_model="accurate",
        )
    ) == ("ocr_hub", "192.168.10.20:18620", "private-custom-key", "accurate")

    # 3. CI / Pytest isolation guardrail: 0 outbound sockets, 0ms instant return
    monkeypatch.delenv("EDITOOL_ALLOW_OFFICIAL_OCR_IN_TESTS", raising=False)
    sock_calls: list[tuple] = []
    orig_create_conn = _socket.create_connection

    def _forbid_wan_socket(address, *args, **kwargs):
        sock_calls.append(address)
        raise AssertionError(f"Forbidden network socket attempt during isolated test: {address}")

    monkeypatch.setattr(_socket, "create_connection", _forbid_wan_socket)

    sentinel_fb = NullOCRBackend(reason="isolated_local_fb")
    t0 = time.perf_counter()
    res_auto_iso = resolve_ocr_backend(
        _make_ocr_opts(ocr_provider="auto"),
        fallback_factory=lambda: sentinel_fb,
    )
    assert res_auto_iso is sentinel_fb
    assert (time.perf_counter() - t0) < 0.02
    assert sock_calls == []

    res_off_iso = resolve_ocr_backend(_make_ocr_opts(ocr_provider="official"))
    assert isinstance(res_off_iso, NullOCRBackend)
    assert res_off_iso.unavailable_reason() == "OCR Hub 不可用（未连接）"
    assert sock_calls == []

    pr_empty_custom = probe_ocr_hub("", use_official=False)
    assert not pr_empty_custom.ok and pr_empty_custom.latency_ms == 0 and pr_empty_custom.message == "请填写地址"
    assert probe_ocr_hub("").message == "请填写地址"
    pr_empty_iso = probe_ocr_hub("", use_official=True)
    assert not pr_empty_iso.ok and pr_empty_iso.message == "未连接"
    pr_off_iso = probe_ocr_hub(OFFICIAL_OCR_HUB_URL)
    assert not pr_off_iso.ok and pr_off_iso.message == "未连接"
    assert sock_calls == []

    # Also verify GITHUB_ACTIONS=="true" triggers isolation when PYTEST_CURRENT_TEST is absent
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert hub_mod._is_test_or_ci_isolated() is True
    assert probe_ocr_hub("", use_official=True).message == "未连接"
    assert probe_ocr_hub("", use_official=False).message == "请填写地址"
    monkeypatch.setenv("GITHUB_ACTIONS", "false")
    assert hub_mod._is_test_or_ci_isolated() is False

    # Restore socket.create_connection for mock loopback tests
    monkeypatch.setattr(_socket, "create_connection", orig_create_conn)

    # 4. Loopback vs WAN timeout tiering & non-isolated official probe routing
    assert hub_mod._is_loopback_host("127.0.0.1") is True
    assert hub_mod._is_loopback_host("localhost") is True
    assert hub_mod._is_loopback_host("::1") is True
    assert hub_mod._is_loopback_host("43.155.231.14") is False
    assert hub_mod._is_loopback_host("10.0.0.8") is False
    assert hub_mod._is_loopback_host("ocr.example.com") is False

    # Test probe_ocr_hub("", use_official=False) in non-isolated runtime -> NEVER probes official!
    # Test probe_ocr_hub("", use_official=True) in non-isolated runtime -> routes to OFFICIAL_OCR_HUB_URL with (3.5s, 6.0s)
    captured_probes: list[tuple[str, str, float, float]] = []

    class _FakeProbeClient:
        def __init__(self, url: str, *, api_key: str = "", connect_timeout: float = 4.0, read_timeout: float = 60.0, **_kw) -> None:
            self.base_url = f"http://{url}"
            self.api_key = api_key
            captured_probes.append((url, api_key, connect_timeout, read_timeout))

        def request_signed(self, *_a, **_kw):
            return 200, "application/json", b'{"object":"list","version":"0.4.0","data":[]}'

        def close(self) -> None:
            return None

    orig_client_cls = hub_mod._OHPSessionClient
    monkeypatch.setattr(hub_mod, "_OHPSessionClient", _FakeProbeClient)
    pr_custom_blank = probe_ocr_hub("", use_official=False)
    assert not pr_custom_blank.ok and pr_custom_blank.message == "请填写地址"
    assert captured_probes == []
    pr_live_sim = probe_ocr_hub("", use_official=True)
    assert pr_live_sim.ok is True
    assert pr_live_sim.version == "0.4.0"
    assert captured_probes == [(OFFICIAL_OCR_HUB_URL, "", 3.5, 6.0)]
    monkeypatch.setattr(hub_mod, "_OHPSessionClient", orig_client_cls)

    # Test WAN auto probe skips check_liveness (/health) and uses (1.8s, 2.5s) + 15s negative cache
    clear_ocr_hub_probe_cache()
    liveness_calls: list[tuple[float, float]] = []
    ready_calls: list[tuple[float | None, float]] = []
    wan_should_succeed = False

    def _spy_liveness(self, *, connect_timeout: float = 0.45, read_timeout: float = 0.45) -> bool:
        liveness_calls.append((connect_timeout, read_timeout))
        return True

    def _spy_probe_ready(
        self,
        *,
        connect_timeout: float | None = None,
        read_timeout: float = 5.0,
        force_handshake: bool = False,
    ) -> bool:
        ready_calls.append((connect_timeout, read_timeout))
        return wan_should_succeed

    monkeypatch.setattr(hub_mod._OHPSessionClient, "check_liveness", _spy_liveness)
    monkeypatch.setattr(OCRHubBackend, "_probe_ready", _spy_probe_ready)

    # First WAN failure -> skips liveness, probes ready(1.8, 2.5), caches negative entry
    r_wan_fail = resolve_ocr_backend(
        _make_ocr_opts(ocr_provider="auto"),
        fallback_factory=lambda: sentinel_fb,
    )
    assert r_wan_fail is sentinel_fb
    assert liveness_calls == []
    assert ready_calls == [(1.8, 2.5)]

    # Second WAN call within 15s -> hits negative cache in 0ms without calling _probe_ready again
    r_wan_cached = resolve_ocr_backend(
        _make_ocr_opts(ocr_provider="auto"),
        fallback_factory=lambda: sentinel_fb,
    )
    assert r_wan_cached is sentinel_fb
    assert ready_calls == [(1.8, 2.5)]

    # Clear cache & simulate WAN success -> returns AutoFallbackOCRBackend wrapping 'fast' official hub
    clear_ocr_hub_probe_cache()
    ready_calls.clear()
    wan_should_succeed = True
    r_wan_ok = resolve_ocr_backend(
        _make_ocr_opts(ocr_provider="auto", ocr_hub_model="accurate"),
        fallback_factory=lambda: sentinel_fb,
    )
    try:
        assert isinstance(r_wan_ok, AutoFallbackOCRBackend)
        assert r_wan_ok._hub._model == "fast"
        assert liveness_calls == []
        assert ready_calls == [(1.8, 2.5)]
    finally:
        r_wan_ok.close()

    # Loopback auto probe -> calls check_liveness(0.35, 0.45) + _probe_ready(0.35, 0.45)
    clear_ocr_hub_probe_cache()
    liveness_calls.clear()
    ready_calls.clear()
    monkeypatch.setenv("EDITOOL_OCR_HUB_URL", "127.0.0.1:18620")
    r_loop_ok = resolve_ocr_backend(
        _make_ocr_opts(ocr_provider="auto"),
        fallback_factory=lambda: sentinel_fb,
    )
    try:
        assert isinstance(r_loop_ok, AutoFallbackOCRBackend)
        assert liveness_calls == [(0.35, 0.45)]
        assert ready_calls == [(0.35, 0.45)]
    finally:
        r_loop_ok.close()


def test_v132_custom_empty_url_probe_and_resolve_null_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify v1.3.2 custom mode empty URL never falls back to 127.0.0.1:18620 or official server."""
    import socket as _socket
    from types import SimpleNamespace

    from inkflow_pdf.core.models import OCRProvider
    from inkflow_pdf.engine.ocr import OCRHubBackend, probe_ocr_hub, resolve_ocr_backend

    monkeypatch.delenv("EDITOOL_OCR_HUB_URL", raising=False)
    monkeypatch.delenv("OCR_HUB_URL", raising=False)

    orig_create_conn = _socket.create_connection
    sock_attempts: list[tuple] = []

    def _forbid_any_socket(address, *args, **kwargs):
        sock_attempts.append(address)
        raise AssertionError(f"Unexpected socket attempt for empty custom OCR URL: {address}")

    monkeypatch.setattr(_socket, "create_connection", _forbid_any_socket)

    # 1. probe_ocr_hub with use_official=False (default) and blank/whitespace URL -> "请填写地址"
    for blank in ("", "   ", "\t\n"):
        pr = probe_ocr_hub(blank, use_official=False)
        assert pr.ok is False
        assert pr.latency_ms == 0
        assert pr.message == "请填写地址"
    assert sock_attempts == []

    # 2. resolve_ocr_backend with OCRProvider.OCR_HUB / "custom" and empty URL -> NullOCRBackend("未填写自定义 OCR 服务地址")
    for prov in (OCRProvider.OCR_HUB, "ocr_hub", "custom"):
        res_empty = resolve_ocr_backend(_make_ocr_opts(ocr_provider=prov, ocr_hub_url=""))
        assert isinstance(res_empty, NullOCRBackend)
        assert res_empty.unavailable_reason() == "未填写自定义 OCR 服务地址"

    # Even if an un-sanitized namespace carries 43.155.231.14 in custom mode, it is stripped to ""
    ns_official_leak = SimpleNamespace(
        ocr_provider="ocr_hub",
        ocr_hub_url="http://43.155.231.14:18620",
        ocr_hub_key="",
        ocr_hub_model="fast",
    )
    res_sanitized = resolve_ocr_backend(ns_official_leak)
    assert isinstance(res_sanitized, NullOCRBackend)
    assert res_sanitized.unavailable_reason() == "未填写自定义 OCR 服务地址"
    assert sock_attempts == []

    # 3. Restore sockets and verify env var EDITOOL_OCR_HUB_URL works for both probe(use_official=True) and custom empty URL
    monkeypatch.setattr(_socket, "create_connection", orig_create_conn)
    state = _MockOCRHubState(auth_mode="builtin")
    srv = _start_mock_ocr_hub_server(state)
    live_url = f"127.0.0.1:{srv.server_address[1]}"
    try:
        monkeypatch.setenv("EDITOOL_OCR_HUB_URL", live_url)
        pr_off_env = probe_ocr_hub("", use_official=True, timeout=3.0)
        assert pr_off_env.ok is True
        assert pr_off_env.message.startswith("已连通 ")

        # Custom mode with empty options.ocr_hub_url honours explicit EDITOOL_OCR_HUB_URL
        resolved_env_hub = resolve_ocr_backend(_make_ocr_opts(ocr_provider="ocr_hub", ocr_hub_url=""))
        try:
            assert isinstance(resolved_env_hub, OCRHubBackend)
            assert resolved_env_hub.is_available() is True
        finally:
            resolved_env_hub.close()
    finally:
        srv.shutdown()
        srv.server_close()





