"""Command-line interface for EdiTool (``editool`` / ``inkflow``).

Usage:
    editool convert <paths...> [-o <dir>] [--mode flowing|exact]
        [--preset general|academic|table|scan] [--pages 1-5]
        [--ocr auto|force|off] [--ocr-engine auto|official|ocr_hub|custom|local]
        [--ocr-hub-url <url>] [--ocr-hub-key <key>] [--ocr-hub-model fast|accurate]
        [--body-only] [--keep-toc-in-body] [--password <pw>] [--json-report <file>]

Exit codes:
    0 — All files converted successfully (or skipped by conflict policy).
    1 — One or more files failed or were cancelled.
    2 — Invalid command-line arguments or malformed page range.
"""

from __future__ import annotations

import argparse
import glob
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Sequence

from inkflow_pdf import __version__
from inkflow_pdf.core.fs_utils import resolve_output_path
from inkflow_pdf.core.models import (
    ConflictPolicy,
    ConvertMode,
    ConvertProgress,
    ConvertReport,
    ErrorCode,
    HeaderFooterMode,
    OCRMode,
    OCRProvider,
    PresetId,
    QueueItemStatus,
    VALID_OCR_HUB_MODELS,
    error_message_zh,
    normalize_ocr_hub_model,
)
from inkflow_pdf.core.page_range import PageRangeError, parse_page_range
from inkflow_pdf.core.presets import apply_preset
from inkflow_pdf.ipc.worker_manager import WorkerManager

APP_NAME = "EdiTool"
APP_SUBTITLE = "PDF 转 Word"

EXIT_OK = 0
EXIT_PARTIAL_OR_FAIL = 1
EXIT_BAD_ARGS = 2


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="editool",
        description=f"{APP_NAME} v{__version__} — {APP_SUBTITLE}",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{APP_NAME} {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command")

    conv = subparsers.add_parser(
        "convert",
        help="将 PDF 转换为 .docx 文档",
    )
    conv.add_argument(
        "paths",
        nargs="+",
        help="输入 PDF 路径（文件、目录或通配符）",
    )
    conv.add_argument(
        "-o",
        "--output",
        dest="output_dir",
        default="",
        help="输出目录（默认与源文件同目录）",
    )
    conv.add_argument(
        "--mode",
        choices=[m.value for m in ConvertMode],
        default=None,
        help="转换模式: flowing / exact",
    )
    conv.add_argument(
        "--preset",
        choices=[p.value for p in PresetId],
        default=PresetId.GENERAL.value,
        help="场景预设: general / academic / table / scan",
    )
    conv.add_argument(
        "--pages",
        default="",
        help="页码范围，如 '1-5, 8'",
    )
    conv.add_argument(
        "--ocr",
        choices=[o.value for o in OCRMode],
        default=None,
        help="OCR 触发策略: auto / force / off",
    )
    conv.add_argument(
        "--ocr-engine",
        dest="ocr_engine",
        choices=["auto", "official", "ocr_hub", "custom", "local"],
        default=None,
        help="OCR 识别引擎: auto / official / ocr_hub / custom / local",
    )
    conv.add_argument(
        "--ocr-hub-url",
        dest="ocr_hub_url",
        default=None,
        help="OCR Hub 服务地址（如 127.0.0.1:18620）",
    )
    conv.add_argument(
        "--ocr-hub-key",
        dest="ocr_hub_key",
        default=None,
        help="OCR Hub 访问密钥",
    )
    conv.add_argument(
        "--ocr-hub-model",
        dest="ocr_hub_model",
        choices=list(VALID_OCR_HUB_MODELS),
        default=None,
        help="OCR Hub 识别精度: accurate / fast",
    )
    conv.add_argument(
        "--hf",
        choices=[h.value for h in HeaderFooterMode],
        default=None,
        help="页眉页脚: native / ignore / keep_body",
    )
    conv.add_argument(
        "--conflict",
        choices=[c.value for c in ConflictPolicy],
        default=ConflictPolicy.AUTO_RENAME.value,
        help="重名策略: auto_rename / overwrite / skip",
    )
    conv.add_argument(
        "--body-only",
        action="store_true",
        help="专注正文",
    )
    conv.add_argument(
        "--keep-toc-in-body",
        action="store_true",
        help="专注正文时保留目录页",
    )
    conv.add_argument(
        "--password",
        default="",
        help="加密 PDF 打开密码",
    )
    conv.add_argument(
        "--json-report",
        dest="json_report",
        default="",
        help="输出 JSON 报告文件路径",
    )
    conv.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="静默模式",
    )
    return parser


def _expand_input_paths(raw_paths: Sequence[str]) -> list[Path]:
    expanded: list[Path] = []
    for raw in raw_paths:
        if any(ch in raw for ch in ("*", "?", "[")):
            matches = sorted(glob.glob(raw))
            if matches:
                expanded.extend(Path(m) for m in matches)
            else:
                expanded.append(Path(raw))
        else:
            p = Path(raw)
            if p.is_dir():
                pdfs = sorted(
                    child
                    for child in p.iterdir()
                    if child.is_file() and child.suffix.lower() == ".pdf"
                )
                expanded.extend(pdfs if pdfs else [p])
            else:
                expanded.append(p)
    return expanded


def _validate_pages_syntax(expr: str) -> None:
    """Validate page-range syntax eagerly (using large upper bound) before conversion."""
    if not expr or not expr.strip():
        return
    parse_page_range(expr, total_pages=1_000_000)


def _write_json_report(
    report_path: str | Path,
    reports: list[ConvertReport],
    elapsed_sec: float,
    exit_code: int,
) -> None:
    target = Path(report_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    succeeded = sum(1 for r in reports if r.is_success)
    failed = len(reports) - succeeded
    skipped_non_body_pages = sum(int(r.skipped_non_body_pages) for r in reports)
    payload = {
        "app": APP_NAME,
        "version": __version__,
        "exit_code": exit_code,
        "summary": {
            "total": len(reports),
            "succeeded": succeeded,
            "failed": failed,
            "skipped_non_body_pages": skipped_non_body_pages,
            "elapsed_sec": round(elapsed_sec, 3),
        },
        "results": [r.to_dict() for r in reports],
    }
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    worker_manager: WorkerManager | None = None,
) -> int:
    """Execute the EdiTool CLI and return an OS exit code (0/1/2)."""
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else EXIT_BAD_ARGS

    if args.command != "convert":
        parser.print_help(sys.stderr)
        return EXIT_BAD_ARGS

    # Validate page range syntax upfront -> exit 2 on malformed syntax
    try:
        _validate_pages_syntax(args.pages)
    except PageRangeError as exc:
        sys.stderr.write(f"参数错误 (--pages): {exc}\n")
        return EXIT_BAD_ARGS

    # Build ConvertOptions: preset baseline + explicit CLI overrides
    options = apply_preset(PresetId(args.preset))
    if args.mode is not None:
        options.mode = ConvertMode(args.mode)
    if args.ocr is not None:
        options.ocr_mode = OCRMode(args.ocr)
    if args.ocr_engine is not None:
        options.ocr_provider = OCRProvider(args.ocr_engine)
    if args.ocr_hub_url is not None:
        options.ocr_hub_url = str(args.ocr_hub_url).strip()
        if args.ocr_engine is None:
            options.ocr_provider = OCRProvider.OCR_HUB
    if args.ocr_hub_key is not None:
        options.ocr_hub_key = str(args.ocr_hub_key)
    if args.ocr_hub_model is not None:
        options.ocr_hub_model = normalize_ocr_hub_model(args.ocr_hub_model)
    if args.hf is not None:
        options.hf_mode = HeaderFooterMode(args.hf)
    options.conflict_policy = ConflictPolicy(args.conflict)
    options.output_dir = args.output_dir or ""
    options.page_range = args.pages or ""
    if args.body_only:
        options.body_only = True
    if args.keep_toc_in_body:
        options.body_only_keep_toc = True

    inputs = _expand_input_paths(args.paths)
    if not inputs:
        sys.stderr.write("参数错误: 未找到可处理的输入路径\n")
        return EXIT_BAD_ARGS

    batch_start = time.perf_counter()
    reports: list[ConvertReport] = []
    owns_manager = worker_manager is None
    wm = worker_manager or WorkerManager(max_workers=1)

    try:
        for idx, src in enumerate(inputs, start=1):
            task_id = f"cli-{idx}-{uuid.uuid4().hex[:6]}"
            if not src.exists() or not src.is_file():
                rep = ConvertReport(
                    task_id=task_id,
                    source_path=str(src),
                    output_path="",
                    status=QueueItemStatus.FAILED,
                    error_code=ErrorCode.ERR_FILE_NOT_FOUND,
                    error_message=error_message_zh(ErrorCode.ERR_FILE_NOT_FOUND),
                    mode=options.mode,
                    preset=options.preset,
                    ocr_mode=options.ocr_mode,
                )
                reports.append(rep)
                sys.stderr.write(f"[FAIL] {src} -> {rep.error_code.value}: {rep.error_message}\n")
                continue

            out_path, skipped = resolve_output_path(
                src,
                output_dir=options.output_dir,
                conflict_policy=options.conflict_policy,
            )
            if skipped:
                rep = ConvertReport(
                    task_id=task_id,
                    source_path=str(src),
                    output_path=str(out_path),
                    status=QueueItemStatus.DONE,
                    error_code=ErrorCode.OK,
                    mode=options.mode,
                    preset=options.preset,
                    ocr_mode=options.ocr_mode,
                    warnings=["目标文件已存在，按 skip 策略跳过"],
                )
                reports.append(rep)
                if not args.quiet:
                    sys.stdout.write(f"[SKIP] {src.name} -> {out_path}\n")
                continue

            def _on_progress(prog: ConvertProgress) -> None:
                if args.quiet:
                    return
                sys.stdout.write(
                    f"\r[{idx}/{len(inputs)}] {src.name}: "
                    f"{prog.current_page}/{prog.total_pages} ({prog.percent:.0f}%) {prog.stage}"
                )
                sys.stdout.flush()

            report = wm.convert(
                task_id=task_id,
                pdf_path=src,
                output_path=out_path,
                options=options.copy(),
                password=args.password,
                on_progress=_on_progress,
            )
            reports.append(report)

            if not args.quiet:
                sys.stdout.write("\n")
            if report.is_success:
                if not args.quiet:
                    skip_note = (
                        f", 已过滤非正文 {report.skipped_non_body_pages} 页"
                        if report.skipped_non_body_pages > 0
                        else ""
                    )
                    sys.stdout.write(
                        f"[OK]   {src.name} -> {report.output_path} "
                        f"({report.converted_pages}/{report.total_pages} 页{skip_note}, {report.elapsed_sec:.2f}s)\n"
                    )
            else:
                sys.stderr.write(
                    f"[FAIL] {src.name} -> {report.error_code.value}: {report.error_message}\n"
                )
    except KeyboardInterrupt:
        wm.cancel_all()
        sys.stderr.write("\n已取消批量转换\n")
        return EXIT_PARTIAL_OR_FAIL
    finally:
        if owns_manager:
            wm.shutdown()

    total_elapsed = time.perf_counter() - batch_start
    all_ok = all(r.is_success for r in reports)
    exit_code = EXIT_OK if all_ok else EXIT_PARTIAL_OR_FAIL

    if args.json_report:
        _write_json_report(args.json_report, reports, total_elapsed, exit_code)

    return exit_code


def main(argv: Sequence[str] | None = None) -> int:
    """Console script entry point (``editool`` / ``inkflow``)."""
    # Ensure UTF-8 stdout/stderr across terminals
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    code = run_cli(argv)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
