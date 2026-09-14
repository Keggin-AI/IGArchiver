"""Model toolchain for offline analysis: download, session, tokenizer, and
the mean-pooling embedder for sentence-transformers/all-mpnet-base-v2.

Design constraints (implementation plan §2, §11):
- No torch / transformers / sentence-transformers — onnxruntime + tokenizers
  only (Python 3.9 venv caps ORT at 1.19.2; verified resolvable).
- Model files live in data/models/<name>/ so the archive stays self-contained
  and portable; downloads are cached and resumable via huggingface_hub.
- AVX2-quantised variant by default; fall back to model_O4.onnx if the
  session fails to load (missing AVX2 or a bad graph).
- Input names are introspected, never assumed (§11).
"""
import logging
import os
import threading
from typing import List, Optional

import numpy as np

log = logging.getLogger(__name__)

MODEL_REPO = "sentence-transformers/all-mpnet-base-v2"
# AVX2-quantised: universal on x86; the avx512_vnni build fails without VNNI
MODEL_FILES = [
    "onnx/model_quint8_avx2.onnx",
    "1_Pooling/config.json",      # guards the pooling mode (§11)
    "config.json",
    "tokenizer.json",
    "tokenizer_config.json",
    "vocab.txt",
    "special_tokens_map.json",
]
FALLBACK_FILES = ["onnx/model_O4.onnx"]

_lock = threading.Lock()
_session = None
_tokenizer = None


def models_dir(data_dir: str = "data") -> str:
    return os.path.join(data_dir, "models", MODEL_REPO.split("/")[-1])


def model_status(data_dir: str = "data") -> list:
    """Which model files are present, with sizes — for /api/analysis/models."""
    root = models_dir(data_dir)
    out = []
    for f in MODEL_FILES + FALLBACK_FILES:
        p = os.path.join(root, f)
        out.append({
            "file": f,
            "present": os.path.exists(p),
            "size_bytes": os.path.getsize(p) if os.path.exists(p) else None,
        })
    return out


def ensure_models(data_dir: str = "data") -> list:
    """Download any missing model files (explicit, user-triggered). Returns
    the refreshed status list. Uses huggingface_hub (transitive dep of
    tokenizers), which caches and resumes."""
    from huggingface_hub import hf_hub_download
    root = models_dir(data_dir)
    os.makedirs(root, exist_ok=True)
    wanted = list(MODEL_FILES)
    # if the primary onnx file is already here, skip fallback download
    primary = os.path.join(root, MODEL_FILES[0])
    if not os.path.exists(primary):
        wanted += FALLBACK_FILES
    for f in wanted:
        dest = os.path.join(root, f)
        if os.path.exists(dest):
            continue
        log.info("downloading %s/%s", MODEL_REPO, f)
        got = hf_hub_download(repo_id=MODEL_REPO, filename=f)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.abspath(got) != os.path.abspath(dest):
            # copy out of the HF cache into our self-contained layout
            import shutil
            shutil.copy2(got, dest)
    return model_status(data_dir)


def _load(data_dir: str = "data"):
    """Load tokenizer + ONNX session once per process. Raises ImportError
    with a clear message when the deps are not installed."""
    global _session, _tokenizer
    with _lock:
        if _session is not None:
            return _session, _tokenizer
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError as e:
            raise ImportError(
                "Analysis models need two packages that are not installed: "
                "onnxruntime and tokenizers. Add them with pip and retry "
                f"({e})") from e

        root = models_dir(data_dir)
        tok_path = os.path.join(root, "tokenizer.json")
        if not os.path.exists(tok_path):
            raise FileNotFoundError(
                "Model files not downloaded yet — use the model prefetch "
                "action first (/api/analysis/models POST).")

        tokenizer = Tokenizer.from_file(tok_path)
        tok_cfg = os.path.join(root, "tokenizer_config.json")
        if os.path.exists(tok_cfg):
            import json
            cfg = json.load(open(tok_cfg, encoding="utf-8"))
            do_lower = bool(cfg.get("do_lower_case", True))
        else:
            do_lower = True

        onnx_path = os.path.join(root, MODEL_FILES[0])
        if not os.path.exists(onnx_path):
            onnx_path = os.path.join(root, FALLBACK_FILES[0])

        so = ort.SessionOptions()
        so.intra_op_num_threads = 4   # capped: analysis must not starve the
        so.inter_op_num_threads = 1   # archive pacer's timing (plan §8)
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        try:
            session = ort.InferenceSession(onnx_path, sess_options=so,
                                           providers=["CPUExecutionProvider"])
        except Exception:
            # AVX2 kernel load failure → portable optimised model
            log.warning("quint8_avx2 session failed; falling back to O4")
            session = ort.InferenceSession(
                os.path.join(root, FALLBACK_FILES[0]), sess_options=so,
                providers=["CPUExecutionProvider"])

        _session = session
        _tokenizer = (tokenizer, do_lower)
        return _session, _tokenizer


class Embedder:
    """Mean-pooled mpnet embedder. mean pooling is confirmed by the repo's
    own 1_Pooling/config.json (mean_tokens=true, cls=false); getting this
    wrong degrades quality silently, which probe_model_sanity.py guards."""

    def __init__(self, data_dir: str = "data"):
        self._session, (self._tok, self._lower) = _load(data_dir)
        self.name = f"{MODEL_REPO}|quint8-avx2"
        outs = [o.name for o in self._session.get_outputs()]
        self._out_name = "last_hidden_state" if "last_hidden_state" in outs else outs[0]
        ins = [i.name for i in self._session.get_inputs()]
        self._in_ids = "input_ids" if "input_ids" in ins else ins[0]
        self._in_mask = "attention_mask" if "attention_mask" in ins else (
            ins[1] if len(ins) > 1 else None)

    @property
    def dim(self) -> int:
        return int(self._session.get_outputs()[0].shape[-1] or 768)

    def encode(self, texts: List[str]) -> np.ndarray:
        """(n, dim) float32, L2-normalised mean-pooled vectors."""
        encs = []
        for t in texts:
            t = (t or "").lower() if self._lower else (t or "")
            encs.append(self._tok.encode(t).ids)
        # pad to batch max; long captions: first 512 + last 128 window
        ids = [e[:512] + (e[-128:] if len(e) > 640 else []) for e in encs]
        maxlen = max(len(e) for e in ids) if ids else 1
        n = len(ids)
        input_ids = np.zeros((n, maxlen), dtype=np.int64)
        attn = np.zeros((n, maxlen), dtype=np.int64)
        for i, e in enumerate(ids):
            input_ids[i, :len(e)] = e
            attn[i, :len(e)] = 1
        feeds = {self._in_ids: input_ids}
        if self._in_mask:
            feeds[self._in_mask] = attn
        out = self._session.run([self._out_name], feeds)[0]  # (n, seq, hid)
        mask = attn[:, :, None].astype(np.float32)
        summed = (out * mask).sum(axis=1)
        counts = np.clip(mask.sum(axis=1), 1.0, None)
        vecs = summed / counts
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        return (vecs / np.clip(norms, 1e-12, None)).astype(np.float32)
