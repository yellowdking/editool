"""Bundled ONNX weight locator and thread-safe ONNX Runtime / OpenVINO session wrapper."""

from __future__ import annotations

import logging

import os

from pathlib import Path

import sys

import threading

from typing import Any, Sequence

import numpy as np

logger = logging.getLogger(__name__)

VALID_NEURAL_MODELS: tuple[str, ...] = ("accurate", "fast")
DEFAULT_NEURAL_MODEL: str = "accurate"

_MODEL_FILENAMES: dict[str, tuple[str, str]] = {
    "accurate": ("det_accurate.onnx", "rec_accurate.onnx"),
    "fast": ("det_fast.onnx", "rec_fast.onnx"),
}
_CLS_FILENAME = "cls.onnx"
_CLS_IMAGE_SHAPE: tuple[int, int, int] = (3, 80, 160)
_REC_IMAGE_SHAPE: tuple[int, int, int] = (3, 48, 320)

_CLS_BATCH_SIZE = 32
_REC_BATCH_SIZE = 12
_CLS_THRESH = 0.85
_TEXT_SCORE_THRESH = 0.45

_DET_THRESH = 0.30
_DET_BOX_THRESH = 0.48
_DET_MAX_CANDIDATES = 1200
_DET_UNCLIP_RATIO = 1.75
_DET_MIN_SIDE_LEN = 736
_BOX_SORT_Y_THRESHOLD = 10.0

_ULTRA_LONG_ASPECT_RATIO = 3.5
_ULTRA_LONG_SHORT_MAX = 1280
_ULTRA_LONG_LONG_MAX = 4480

_RESCUE_CONF_MIN = 0.35
_RESCUE_CONF_MAX = 0.82
_RESCUE_CONF_GAIN = 0.025
_RESCUE_MAX_LINES = 16


def normalize_neural_model_tier(model: Any) -> str:
    """Normalize tier string to ``'accurate'`` (default) or ``'fast'``."""
    raw = str(model or "").strip().lower()
    if raw == "fast":
        return "fast"
    return "accurate"


def resolve_bundled_models_dir(custom_dir: str | Path | None = None) -> Path:
    """Locate bundled ``models/`` directory in source checkout or PyInstaller bundle."""
    if custom_dir is not None:
        return Path(custom_dir)
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        frozen_dir = Path(meipass) / "inkflow_pdf" / "engine" / "ocr" / "models"
        if frozen_dir.is_dir():
            return frozen_dir
    return Path(__file__).resolve().parent / "models"


def has_bundled_neural_models(
    tier: str = DEFAULT_NEURAL_MODEL,
    models_dir: str | Path | None = None,
) -> bool:
    """Return True if bundled ``.onnx`` files for ``tier`` exist locally."""
    norm_tier = normalize_neural_model_tier(tier)
    mdir = resolve_bundled_models_dir(models_dir)
    det_fn, rec_fn = _MODEL_FILENAMES[norm_tier]
    return (
        (mdir / _CLS_FILENAME).is_file()
        and (mdir / det_fn).is_file()
        and (mdir / rec_fn).is_file()
    )


def _resolve_cpu_threads() -> int:
    """Resolve CPU inference thread count (overridable via ``EDITOOL_OCR_THREADS``)."""
    raw = os.environ.get("EDITOOL_OCR_THREADS", "").strip()
    if raw:
        try:
            return max(1, min(16, int(raw)))
        except ValueError:
            pass
    cpu_count = os.cpu_count() or 4
    return max(2, min(8, cpu_count))


def _has_inference_runtime() -> bool:
    """Return True if ``openvino`` or ``onnxruntime`` is importable."""
    try:
        from openvino import Core  # noqa: F401

        return True
    except Exception:
        pass
    try:
        import onnxruntime  # noqa: F401

        return True
    except Exception:
        return False


class _LocalOnnxSession:
    """Thread-safe local ONNX session backed by ``openvino`` or ``onnxruntime``."""

    def __init__(self, model_path: Path) -> None:
        if not model_path.is_file():
            raise FileNotFoundError(f"OCR 模型文件不存在: {model_path}")
        self.model_path = model_path
        self._engine = ""
        self._ort_session: Any = None
        self._ort_in_name: str = ""
        self._ort_out_name: str = ""
        self._ov_compiled: Any = None
        self._ov_infer_request: Any = None
        self._infer_lock = threading.Lock()
        self._characters: list[str] | None = None

        pref = os.environ.get("EDITOOL_OCR_ENGINE", "auto").strip().lower()
        order = (
            ("onnxruntime", "openvino")
            if pref == "onnxruntime"
            else ("openvino", "onnxruntime")
        )
        ov_err: Exception | None = None
        ort_err: Exception | None = None

        for engine_name in order:
            if engine_name == "openvino":
                try:
                    self._init_openvino(model_path)
                    return
                except Exception as exc:
                    ov_err = exc
            else:
                try:
                    self._init_onnxruntime(model_path)
                    return
                except Exception as exc:
                    ort_err = exc

        raise RuntimeError(
            f"无法初始化本地推理引擎 (openvino={ov_err}; onnxruntime={ort_err})"
        )

    def _init_openvino(self, model_path: Path) -> None:
        core = _get_shared_openvino_core()
        model = core.read_model(str(model_path))
        rt_info = model.get_rt_info()
        if "framework" in rt_info and "character" in rt_info["framework"]:
            val = getattr(rt_info["framework"]["character"], "value", None)
            if isinstance(val, str) and val:
                self._characters = val.splitlines()
        self._ov_compiled = core.compile_model(model=model, device_name="CPU")
        self._ov_infer_request = self._ov_compiled.create_infer_request()
        self._engine = "openvino"

    def _init_onnxruntime(self, model_path: Path) -> None:
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.log_severity_level = 4
        opts.enable_cpu_mem_arena = True
        opts.enable_mem_pattern = True
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        opts.intra_op_num_threads = _resolve_cpu_threads()
        opts.inter_op_num_threads = 1

        sess = ort.InferenceSession(
            str(model_path),
            sess_options=opts,
            providers=[("CPUExecutionProvider", {"arena_extend_strategy": "kSameAsRequested"})],
        )
        self._ort_session = sess
        self._ort_in_name = sess.get_inputs()[0].name
        self._ort_out_name = sess.get_outputs()[0].name
        meta = sess.get_modelmeta().custom_metadata_map
        if "character" in meta and meta["character"]:
            self._characters = meta["character"].splitlines()
        self._engine = "onnxruntime"

    @property
    def characters(self) -> list[str] | None:
        return self._characters

    def __call__(self, tensor: np.ndarray) -> np.ndarray:
        arr = np.ascontiguousarray(tensor, dtype=np.float32)
        if self._engine == "onnxruntime":
            out = self._ort_session.run([self._ort_out_name], {self._ort_in_name: arr})[0]
            return np.asarray(out)
        with self._infer_lock:
            self._ov_infer_request.infer([arr])
            return np.array(self._ov_infer_request.get_output_tensor().data, copy=True)


_OV_CORE_LOCK = threading.Lock()
_OV_CORE_SINGLETON: Any = None


def _get_shared_openvino_core() -> Any:
    global _OV_CORE_SINGLETON
    with _OV_CORE_LOCK:
        if _OV_CORE_SINGLETON is None:
            from openvino import Core

            core = Core()
            props: dict[str, Any] = {
                "PERFORMANCE_HINT": "LATENCY",
                "NUM_STREAMS": "1",
                "INFERENCE_NUM_THREADS": _resolve_cpu_threads(),
                "CPU_RUNTIME_CACHE_CAPACITY": 64,
            }
            for key, val in props.items():
                try:
                    core.set_property("CPU", {key: val})
                except Exception:
                    pass
            _OV_CORE_SINGLETON = core
        return _OV_CORE_SINGLETON


class _NeuralModelBundle:
    """Compiled ``det + cls + rec`` ONNX sessions and CTC vocabulary for one tier."""

    def __init__(self, models_dir: Path, tier: str) -> None:
        self.models_dir = models_dir
        self.tier = tier
        det_fn, rec_fn = _MODEL_FILENAMES[tier]
        self.det_session = _LocalOnnxSession(models_dir / det_fn)
        self.cls_session = _LocalOnnxSession(models_dir / _CLS_FILENAME)
        self.rec_session = _LocalOnnxSession(models_dir / rec_fn)
        raw_chars = self.rec_session.characters
        if not raw_chars:
            raise RuntimeError(f"识别模型缺少内置字符表元数据: {models_dir / rec_fn}")
        self.vocab: list[str] = ["blank", *raw_chars, " "]


_BUNDLE_CACHE_LOCK = threading.RLock()
_BUNDLE_CACHE: dict[tuple[str, str], _NeuralModelBundle] = {}


def _get_model_bundle(models_dir: Path, tier: str) -> _NeuralModelBundle:
    key = (str(models_dir.resolve()), normalize_neural_model_tier(tier))
    with _BUNDLE_CACHE_LOCK:
        cached = _BUNDLE_CACHE.get(key)
        if cached is not None:
            return cached
        bundle = _NeuralModelBundle(models_dir, key[1])
        _BUNDLE_CACHE[key] = bundle
        return bundle


def clear_neural_ocr_cache() -> None:
    """Release cached ONNX sessions (primarily for unit tests / memory benchmarks)."""
    with _BUNDLE_CACHE_LOCK:
        _BUNDLE_CACHE.clear()
