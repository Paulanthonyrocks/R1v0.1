"""Temporal detection fusion (#6a): vote/average overlapping raw detections
across the last N frames before they reach the tracker.

Detections are the detector's 4-tuples (bbox, cls, conf, embedding).
High-confidence detections (>= high_conf_pass_through) pass through
untouched; lower-confidence ones survive only with >= min_support matches
(same class, IoU >= iou_threshold) across the history window, and are
emitted as the mean box/conf. This suppresses single-frame false positives
from motion blur / compression artifacts without a better model.

The per-detection / per-past-frame IoU loop is vectorised with numpy when
available (fallback to the pure-Python path otherwise), cutting the
O(dets * history * past_dets) Python overhead that dominated track_post
on multi-vehicle frames. Behaviour is identical to the scalar reference:
high-conf passes through unchanged, low-conf needs support from
`min_support` distinct past frames, fused output is the mean box/conf of
the current box plus each supporting frame's best match, and the current
frame's embedding wins.

Pure stdlib + optional numpy; history is a plain list the caller owns.
"""
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:  # numpy is optional here; the module degrades to pure Python without it
    import numpy as np  # type: ignore
    _HAS_NP = True
except Exception:  # pragma: no cover - numpy missing on lightweight boxes
    _HAS_NP = False

Det = Tuple[Any, Any, float, Any]  # (bbox, cls, conf, embedding)


def iou(b1: Sequence[float], b2: Sequence[float]) -> float:
    x1 = max(b1[0], b2[0])
    y1 = max(b1[1], b2[1])
    x2 = min(b1[2], b2[2])
    y2 = min(b1[3], b2[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    a1 = max(0.0, b1[2] - b1[0]) * max(0.0, b1[3] - b1[1])
    a2 = max(0.0, b2[2] - b2[0]) * max(0.0, b2[3] - b2[1])
    union = a1 + a2 - inter
    return inter / union if union > 0 else 0.0


def _iou_matrix(a: List[Sequence[float]], b: List[Sequence[float]]) -> "np.ndarray":
    """Pairwise IoU between boxes in `a` (rows) and boxes in `b` (cols)."""
    if not a or not b:
        return np.zeros((len(a), len(b)), dtype=np.float64)
    a_arr = np.asarray(a, dtype=np.float64)
    b_arr = np.asarray(b, dtype=np.float64)
    ax1 = a_arr[:, 0:1]
    ay1 = a_arr[:, 1:2]
    ax2 = a_arr[:, 2:3]
    ay2 = a_arr[:, 3:4]
    bx1 = b_arr[:, 0:1]
    by1 = b_arr[:, 1:2]
    bx2 = b_arr[:, 2:3]
    by2 = b_arr[:, 3:4]
    ix1 = np.maximum(ax1, bx1.T)
    iy1 = np.maximum(ay1, by1.T)
    ix2 = np.minimum(ax2, bx2.T)
    iy2 = np.minimum(ay2, by2.T)
    inter = np.maximum(ix2 - ix1, 0.0) * np.maximum(iy2 - iy1, 0.0)
    area_a = np.maximum(ax2 - ax1, 0.0) * np.maximum(ay2 - ay1, 0.0)
    area_b = np.maximum(bx2 - bx1, 0.0) * np.maximum(by2 - by1, 0.0)
    union = area_a + area_b.T - inter
    return np.where(union > 0.0, inter / np.maximum(union, 1e-12), 0.0)


def fuse_detections(detections: List[Det],
                    history: List[List[Det]],
                    iou_thresh: float = 0.5,
                    window: int = 3,
                    min_support: int = 2,
                    high_conf: float = 0.6
                    ) -> Tuple[List[Det], List[List[Det]], Dict[str, int]]:
    """Fuse current-frame detections against up to `window`-1 past frames.

    Returns (fused, new_history, stats). new_history keeps at most `window`
    frames including the current one.
    """
    fused: List[Det] = []
    iou_thresh = float(iou_thresh)
    min_support = int(min_support)
    high_conf = float(high_conf)

    for d in detections or []:
        bbox, cls, conf = d[0], d[1], float(d[2])
        emb = d[3] if len(d) > 3 else None
        if conf >= high_conf:
            fused.append(d)
            continue
        support = 0
        boxes = [list(map(float, bbox))]
        confs = [conf]
        for past in history or []:
            # Gather same-class candidates from this past frame.
            cand_idx = [j for j, p in enumerate(past) if p[1] == cls]
            if not cand_idx:
                continue
            if _HAS_NP and len(cand_idx) > 1:
                cand_boxes = [past[j][0] for j in cand_idx]
                ious = _iou_matrix([bbox], cand_boxes)[0]
                best_pos = int(np.argmax(ious))
                best_iou = float(ious[best_pos])
                best = past[cand_idx[best_pos]] if best_iou >= iou_thresh else None
            else:
                best_iou, best = 0.0, None
                for j in cand_idx:
                    p = past[j]
                    v = iou(bbox, p[0])
                    if v > best_iou:
                        best_iou, best = v, p
            if best is not None and best_iou >= iou_thresh:
                support += 1
                boxes.append(list(map(float, best[0])))
                confs.append(float(best[2]))
        if support >= min_support:
            n = len(boxes)
            avg = [round(sum(b[k] for b in boxes) / n, 2) for k in range(4)]
            fused.append((avg, cls, round(sum(confs) / len(confs), 4), emb))
        # else: unsupported low-conf detection -> dropped
    new_history = (list(history or []) + [list(detections or [])])[-max(1, int(window)):]
    stats = {"in": len(detections or []), "kept": len(fused),
             "dropped": len(detections or []) - len(fused)}
    return fused, new_history, stats
