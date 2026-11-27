"""Shared pytest fixtures for InkFlow PDF test suite."""

from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture
def isolated_app_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect InkFlow PDF user data directory into a temporary folder."""
    app_data = tmp_path / "InkFlowPDF"
    app_data.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("INKFLOW_DATA_DIR", str(app_data))
    return app_data


@pytest.fixture
def sample_pdf(tmp_path: Path) -> Path:
    """Create a minimal valid 2-page PDF using PyMuPDF for unit tests."""
    import fitz

    pdf_path = tmp_path / "sample.pdf"
    doc = fitz.open()
    for i in range(1, 3):
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 100), f"InkFlow PDF Sample Page {i}")
    doc.save(str(pdf_path))
    doc.close()
    return pdf_path


@pytest.fixture(autouse=True)
def _headless_qt_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure Qt tests can run safely without a display when QT_QPA_PLATFORM is unset."""
    if "QT_QPA_PLATFORM" not in os.environ:
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
