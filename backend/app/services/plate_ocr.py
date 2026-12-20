"""Pure helpers for license-plate OCR preprocessing, aggregation, and gating.

Design notes:
- Optional heavy deps (cv2, realesrgan) are imported lazily inside functions so
  this module is importable and unit-testable in minimal environments.
- Super-resolution is honest: if `superres_enabled` is true and the optional
  backend (`realesrgan` or `cv2.dnn_superres`) is unavailable or fails, it falls
  back to classical bicubic upscale + unsharp/CLAHE and returns the exact
  `method_used` string so logs/provenance never claim neural SR ran when it
  did not.
"""

from __future__ import annotations

import logging
import math
from collections import Counter, deque
from typing import Any, Deque, Dict, List, Optional, Tuple

logger = logging.getLogger("app.ml.ocr")


def compute_sharpness(crop: Any) -> float:
    """Estimate crop sharpness via variance of the Laplacian.

    Returns 0.0 for None, empty, tiny, or non-finite inputs, or when cv2 is
    unavailable. Higher values indicate sharper edges.
    """
    if crop is None:
        return 0.0
    try:
        shape = getattr(crop, "shape", None)
        size = getattr(crop, "size", 0)
        if not shape or size == 0 or shape[0] < 3 or shape[1] < 3:
            return 0.0
        import cv2

        if len(shape) == 3:
            gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
        else:
            gray = crop
        val = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        if math.isnan(val) or math.isinf(val) or val < 0.0:
            return 0.0
        return val
    except Exception:
        return 0.0


def _unsharp_mask(img: Any, strength: float = 1.0) -> Any:
    import cv2

    if strength <= 0.0:
        return img
    blurred = cv2.GaussianBlur(img, (0, 0), sigmaX=1.2)
    return cv2.addWeighted(img, 1.0 + strength, blurred, -strength, 0)


def _apply_clahe_if_needed(img: Any, clip_limit: float = 2.0) -> Any:
    import cv2

    if clip_limit <= 0.0:
        return img
    clahe = cv2.createCLAHE(clipLimit=clip_limit, tileGridSize=(4, 4))
    if len(img.shape) == 3 and img.shape[2] == 3:
        lab = cv2.cvtColor(img, cv2.COLOR_RGB2LAB)
        lab[:, :, 0] = clahe.apply(lab[:, :, 0])
        return cv2.cvtColor(lab, cv2.COLOR_LAB2RGB)
    return clahe.apply(img)


_SR_MODELS: Dict[str, Any] = {}


def _try_realesrgan_upscale(crop: Any, cfg: Dict[str, Any]) -> Optional[Any]:
    """Attempt optional Real-ESRGAN upscale if installed and configured.

    Requires `realesrgan` + `basicsr` + an explicit `superres_model_path`.
    Returns None on any missing dependency, missing weights, or runtime error.
    """
    model_path = cfg.get("superres_model_path")
    if not model_path:
        return None
    try:
        cache_key = f"realesrgan:{model_path}"
        upsampler = _SR_MODELS.get(cache_key)
        if upsampler is None:
            from basicsr.archs.rrdbnet_arch import RRDBNet
            from realesrgan import RealESRGANer

            scale = int(cfg.get("superres_scale", 2))
            model = RRDBNet(
                num_in_ch=3,
                num_out_ch=3,
                num_feat=64,
                num_block=23,
                num_grow_ch=32,
                scale=scale,
            )
            upsampler = RealESRGANer(
                scale=scale,
                model_path=str(model_path),
                model=model,
                half=bool(cfg.get("superres_half", False)),
            )
            _SR_MODELS[cache_key] = upsampler
        out, _ = upsampler.enhance(crop, outscale=int(cfg.get("superres_scale", 2)))
        return out
    except Exception as exc:
        logger.debug(f"Real-ESRGAN unavailable/failed ({exc}); falling back to bicubic.")
        return None


def upscale_plate_crop(
    crop: Any,
    target_w: int,
    target_h: int,
    cfg: Optional[Dict[str, Any]] = None,
) -> Tuple[Any, str]:
    """Upscale (and optionally enhance) a localized plate crop.

    Returns ``(processed_crop, method_used)`` where ``method_used`` is one of:
    - ``"realesrgan+resize"`` / ``"realesrgan"`` when optional neural SR ran
    - ``"bicubic+unsharp"`` when classical enhancement ran (``superres_enabled``
      true without neural weights, or ``enhance_unsharp`` true)
    - ``"bicubic"`` plain cubic resize (default behavior when disabled)
    """
    import cv2

    cfg = cfg or {}
    target_w = max(1, int(target_w))
    target_h = max(1, int(target_h))
    sr_enabled = bool(cfg.get("superres_enabled", False))
    sr_backend = str(cfg.get("superres_backend", "realesrgan")).lower()

    if sr_enabled and sr_backend == "realesrgan":
        sr_img = _try_realesrgan_upscale(crop, cfg)
        if sr_img is not None:
            if sr_img.shape[1] != target_w or sr_img.shape[0] != target_h:
                sr_img = cv2.resize(
                    sr_img, (target_w, target_h), interpolation=cv2.INTER_AREA
                    if sr_img.shape[1] > target_w else cv2.INTER_CUBIC
                )
                return sr_img, "realesrgan+resize"
            return sr_img, "realesrgan"

    resized = cv2.resize(crop, (target_w, target_h), interpolation=cv2.INTER_CUBIC)
    if sr_enabled or bool(cfg.get("plate_enhance_unsharp", False)):
        strength = float(cfg.get("plate_unsharp_strength", 0.8))
        clahe_clip = float(cfg.get("plate_clahe_clip", 1.5))
        enhanced = _unsharp_mask(resized, strength=strength)
        enhanced = _apply_clahe_if_needed(enhanced, clip_limit=clahe_clip)
        return enhanced, "bicubic+unsharp"
    return resized, "bicubic"


def _clean_conf(val: Any) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(f) or math.isinf(f):
        return 0.0
    return max(0.0, min(1.0, f))


def _clean_sharpness(val: Any) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(f) or math.isinf(f) or f < 0.0:
        return 0.0
    return f


def should_accept_plate_read(
    new_plate: Optional[str],
    new_conf: float,
    votes: int,
    current_plate: Optional[str],
    current_conf: float,
    min_confidence: float = 0.5,
    min_votes: int = 1,
) -> bool:
    """Confidence- and vote-gated acceptance rule for writing a track's plate.

    - Rejects empty / whitespace plates.
    - Rejects reads below ``min_confidence`` (clamped to [0, 1]) or below
      ``min_votes`` (at least 1).
    - Always accepts the first qualifying read when the track currently has no
      plate (None, "", or "Unknown").
    - Overwrites an existing plate only when ``new_conf >= current_conf`` so a
      noisy later read cannot degrade a stronger earlier read.
    """
    if not new_plate or not str(new_plate).strip():
        return False
    conf = _clean_conf(new_conf)
    cur_conf = _clean_conf(current_conf)
    req_conf = _clean_conf(min_confidence)
    req_votes = max(1, int(min_votes))
    if conf < req_conf or int(votes) < req_votes:
        return False
    cur = (current_plate or "").strip()
    if not cur or cur.lower() == "unknown":
        return True
    return conf >= cur_conf


class PlateTrackAggregator:
    """Accumulates OCR reads per track for majority voting.

    Pure Python (no cv2/torch required). Bounded per track and evictable on
    track expiry so memory never grows unbounded.
    """

    def __init__(self, max_reads: int = 10):
        self.max_reads = max(1, int(max_reads))
        # tid -> deque of (plate_text, confidence, sharpness)
        self._reads: Dict[str, Deque[Tuple[str, float, float]]] = {}

    def record_read(
        self,
        tid: str,
        plate_text: str,
        confidence: float = 0.0,
        sharpness: float = 0.0,
    ) -> None:
        text = str(plate_text or "").strip().upper()
        if not text:
            return
        conf = _clean_conf(confidence)
        sharp = _clean_sharpness(sharpness)
        ring = self._reads.get(tid)
        if ring is None:
            ring = deque(maxlen=self.max_reads)
            self._reads[tid] = ring
        ring.append((text, conf, sharp))

    def aggregate(self, tid: str) -> Tuple[Optional[str], float, int]:
        """Compute weighted character-level majority vote across reads for ``tid``.

        Steps:
        1. Weight each read by ``max(0.05, conf) * (1.0 + log1p(sharpness) * 0.1)``.
           (Floor 0.05 ensures a zero-confidence read can still cast a tiny vote
           for length/consensus without dominating confident reads.)
        2. Pick the consensus plate length with the highest total weight
           (tie-broken by read count, then most recent read).
        3. For each character position, pick the character with the highest
           weight (tie-broken by count, then recency).
        4. Consensus confidence = ``mean_conf_of_length * mean_char_agreement``
           clamped to [0, 1].

        Returns ``(plate_text, consensus_confidence, contributing_read_count)``,
        or ``(None, 0.0, 0)`` if no reads exist for ``tid``.
        """
        ring = self._reads.get(tid)
        if not ring:
            return None, 0.0, 0

        reads = list(ring)
        weighted: List[Tuple[int, str, float, float]] = []
        for idx, (text, conf, sharp) in enumerate(reads):
            w = max(0.05, conf) * (1.0 + math.log1p(sharp) * 0.1)
            weighted.append((idx, text, conf, w))

        # 1) Consensus length selection
        len_stats: Dict[int, List[float]] = {}
        for idx, text, _conf, w in weighted:
            n = len(text)
            if n not in len_stats:
                len_stats[n] = [0.0, 0.0, float(idx)]  # weight, count, last_idx
            len_stats[n][0] += w
            len_stats[n][1] += 1.0
            len_stats[n][2] = max(len_stats[n][2], float(idx))

        best_len = max(
            len_stats.keys(),
            key=lambda n: (len_stats[n][0], len_stats[n][1], len_stats[n][2]),
        )
        group = [item for item in weighted if len(item[1]) == best_len]
        if not group:
            return None, 0.0, 0

        # 2) Character-wise weighted majority vote
        chars: List[str] = []
        agreements: List[float] = []
        total_weight = sum(item[3] for item in group)
        for pos in range(best_len):
            ch_weight: Dict[str, float] = {}
            ch_count: Counter = Counter()
            ch_last: Dict[str, int] = {}
            for idx, text, _conf, w in group:
                ch = text[pos]
                ch_weight[ch] = ch_weight.get(ch, 0.0) + w
                ch_count[ch] += 1
                ch_last[ch] = idx
            winner = max(
                ch_weight.keys(),
                key=lambda c: (ch_weight[c], ch_count[c], ch_last[c]),
            )
            chars.append(winner)
            agreements.append(ch_weight[winner] / total_weight if total_weight > 0 else 0.0)

        mean_conf = sum(item[2] for item in group) / len(group)
        mean_agree = sum(agreements) / len(agreements) if agreements else 0.0
        consensus_conf = _clean_conf(mean_conf * mean_agree)
        return "".join(chars), consensus_conf, len(group)

    def evict(self, tid: str) -> None:
        self._reads.pop(tid, None)

    def prune(self, active_tids) -> None:
        """Drop aggregation state for tids no longer tracked.

        Track ids vanish from the tracker without a callback, so call this
        each frame with the live track-id set to bound memory.
        """
        active = set(active_tids)
        for tid in list(self._reads):
            if tid not in active:
                self._reads.pop(tid, None)

    def clear(self) -> None:
        self._reads.clear()
