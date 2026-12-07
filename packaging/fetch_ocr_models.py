"""Build-time fetcher & SHA-256 verifier for bundled offline neural OCR models.

Executed only during development setup and CI packaging (never at application
runtime). Downloads Apache-2.0 PP-OCRv6 (``accurate`` + ``fast``) and PP-LCNet
orientation ONNX weights into ``src/inkflow_pdf/engine/ocr/models/`` so
PyInstaller embeds them directly inside the standalone executable / app bundle.
"""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import sys
import time
import urllib.request

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MODELS_DIR = PROJECT_ROOT / "src" / "inkflow_pdf" / "engine" / "ocr" / "models"

MODEL_SPECS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "cls.onnx",
        "7d3c02ef6c7da8ae08b4347cc7695b2081aae68c325d64375724ecf39c99e743",
        (
            "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/onnx/PP-OCRv5/cls/ch_PP-LCNet_x1_0_textline_ori_cls_server.onnx",
        ),
    ),
    (
        "det_fast.onnx",
        "090f04abcd9d9a7498bc4ebf677e4cb9bdce1fe4197ddb7e529f1ef44e1ff94f",
        (
            "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/onnx/PP-OCRv6/det/PP-OCRv6_det_small.onnx",
        ),
    ),
    (
        "rec_fast.onnx",
        "6f327246b50388f3c176ae304bd95767ea6dc0c9ae92153ef8cbe210b3c14884",
        (
            "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/onnx/PP-OCRv6/rec/PP-OCRv6_rec_small.onnx",
        ),
    ),
    (
        "det_accurate.onnx",
        "92078b7355007ccfffcd4c8cd441a3afd4538904d06881b29a155e1e679907c2",
        (
            "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/onnx/PP-OCRv6/det/PP-OCRv6_det_medium.onnx",
        ),
    ),
    (
        "rec_accurate.onnx",
        "eef444829dbbe18d7fea59a3f6eb75647518d2b3a9568d27c92e42940204894b",
        (
            "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/onnx/PP-OCRv6/rec/PP-OCRv6_rec_medium.onnx",
        ),
    ),
)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


def _download_verified(url: str, expected_sha256: str, dest: Path) -> None:
    part = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "EdiTool-Build/3.0"})
    digest = hashlib.sha256()
    with urllib.request.urlopen(req, timeout=180) as resp, part.open("wb") as out:
        while True:
            chunk = resp.read(512 * 1024)
            if not chunk:
                break
            out.write(chunk)
            digest.update(chunk)
    actual = digest.hexdigest().lower()
    if actual != expected_sha256.lower():
        part.unlink(missing_ok=True)
        raise RuntimeError(
            f"SHA-256 mismatch for {dest.name}: expected {expected_sha256}, got {actual}"
        )
    part.replace(dest)


def ensure_ocr_models(
    target_dir: Path = DEFAULT_MODELS_DIR,
    *,
    verify_only: bool = False,
    retries: int = 4,
) -> list[Path]:
    """Ensure all 5 bundled offline ONNX models exist in ``target_dir`` with valid SHA-256."""
    target_dir.mkdir(parents=True, exist_ok=True)
    verified: list[Path] = []

    for filename, expected_sha, urls in MODEL_SPECS:
        dest = target_dir / filename
        if dest.is_file() and _sha256_file(dest) == expected_sha.lower():
            mib = dest.stat().st_size / (1024.0 * 1024.0)
            print(f"[OK] {filename} ({mib:.2f} MiB, sha256={expected_sha[:12]}...)")
            verified.append(dest)
            continue

        if verify_only:
            raise FileNotFoundError(
                f"Missing or invalid bundled OCR model: {dest} (expected sha256={expected_sha})"
            )

        last_err: Exception | None = None
        succeeded = False
        for attempt in range(1, max(1, retries) + 1):
            for url in urls:
                t0 = time.perf_counter()
                try:
                    _download_verified(url, expected_sha, dest)
                    dt = time.perf_counter() - t0
                    mib = dest.stat().st_size / (1024.0 * 1024.0)
                    print(f"[FETCHED] {filename} ({mib:.2f} MiB in {dt:.1f}s)")
                    verified.append(dest)
                    succeeded = True
                    break
                except Exception as exc:
                    last_err = exc
                    print(
                        f"[WARN] Attempt {attempt}/{retries} failed for {filename} ({url}): {exc}",
                        file=sys.stderr,
                    )
            if succeeded:
                break
            time.sleep(min(8.0, 1.5 * attempt))

        if not succeeded:
            raise RuntimeError(f"Failed to fetch {filename}: {last_err}") from last_err

    return verified


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch & verify bundled offline OCR ONNX models.")
    parser.add_argument(
        "--dir",
        type=Path,
        default=DEFAULT_MODELS_DIR,
        help="Target models directory",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Fail instead of downloading if any model is missing or mismatched",
    )
    args = parser.parse_args(argv)
    ensure_ocr_models(args.dir, verify_only=args.verify_only)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
