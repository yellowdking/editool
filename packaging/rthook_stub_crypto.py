"""PyInstaller runtime hook: lightweight cryptography stub for pdfminer.six.

EdiTool decrypts password-protected PDFs in-memory via PyMuPDF before passing
unencrypted PDF bytes to pdfplumber/pdfminer, so pdfminer's top-level
``cryptography`` imports are never called at runtime. When ``cryptography`` is
excluded from the single-file bundle, this hook registers minimal stub modules
in ``sys.modules`` so ``import pdfplumber`` succeeds cleanly.
"""

from __future__ import annotations

import importlib.util
import sys
import types


def install_cryptography_stub(*, force: bool = False) -> bool:
    """Register minimal ``cryptography`` stub modules if absent (or if ``force``)."""
    if not force:
        if "cryptography" in sys.modules:
            return False
        try:
            spec = importlib.util.find_spec("cryptography")
        except (ImportError, ValueError):
            spec = None
        if spec is not None:
            return False

    crypto = types.ModuleType("cryptography")
    crypto.__path__ = []

    hazmat = types.ModuleType("cryptography.hazmat")
    hazmat.__path__ = []

    backends = types.ModuleType("cryptography.hazmat.backends")
    backends.default_backend = lambda: None  # type: ignore[attr-defined]

    primitives = types.ModuleType("cryptography.hazmat.primitives")
    primitives.__path__ = []

    ciphers = types.ModuleType("cryptography.hazmat.primitives.ciphers")
    ciphers.Cipher = None  # type: ignore[attr-defined]
    ciphers.algorithms = None  # type: ignore[attr-defined]
    ciphers.modes = None  # type: ignore[attr-defined]

    crypto.hazmat = hazmat  # type: ignore[attr-defined]
    hazmat.backends = backends  # type: ignore[attr-defined]
    hazmat.primitives = primitives  # type: ignore[attr-defined]
    primitives.ciphers = ciphers  # type: ignore[attr-defined]

    sys.modules["cryptography"] = crypto
    sys.modules["cryptography.hazmat"] = hazmat
    sys.modules["cryptography.hazmat.backends"] = backends
    sys.modules["cryptography.hazmat.primitives"] = primitives
    sys.modules["cryptography.hazmat.primitives.ciphers"] = ciphers
    return True


install_cryptography_stub()
