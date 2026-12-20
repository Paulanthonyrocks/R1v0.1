import cv2
import numpy as np
import logging
from typing import List, Dict, Any, Optional, Tuple

logger = logging.getLogger("app.ml.ocr")

class LocalOCR:
    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.ocr_cfg = config.get("ocr_engine", {})
        self.languages = self.ocr_cfg.get("languages", ["en"])
        # Prioritize OCR specific GPU flag, fallback to global performance flag
        self.gpu = self.ocr_cfg.get("use_gpu_ocr", config.get("performance", {}).get("gpu_acceleration", False))
        # EasyOCR's default recognizer tokenizes text as WORDS, which drops
        # license-plate-format strings. Constrain it to plate characters so it
        # reads "ABC123" / "AB-123" style plates instead of rejecting them.
        self.allowlist = self.ocr_cfg.get(
            "plate_allowlist", "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-"
        )
        
        logger.info(f"Initializing EasyOCR with languages {self.languages} (GPU: {self.gpu})")
        try:
            import easyocr
            self.reader = easyocr.Reader(self.languages, gpu=self.gpu)
            logger.info("EasyOCR initialized successfully.")
        except ImportError:
            logger.error("EasyOCR library not found. Please install it with 'pip install easyocr'.")
            self.reader = None
        except Exception as e:
            logger.error(f"Failed to initialize EasyOCR: {e}")
            self.reader = None

    def read_plate_with_confidence(self, image: np.ndarray) -> Tuple[Optional[str], float]:
        """Reads license plate text and mean token confidence from a crop.

        Uses EasyOCR ``detail=1`` so confidence-gated writes and multi-frame
        majority voting can weight reads honestly. Returns ``(None, 0.0)`` when
        unavailable, empty, or rejected by plate-shape validation.
        """
        if self.reader is None:
            return None, 0.0

        try:
            # EasyOCR works best with BGR or RGB. Our CoreModule provides RGB.
            # detail=1 returns (bbox, text, confidence) tuples.
            results = self.reader.readtext(image, detail=1, allowlist=self.allowlist)

            if not results:
                return None, 0.0

            texts: List[str] = []
            confs: List[float] = []
            for item in results:
                if isinstance(item, (list, tuple)) and len(item) >= 3:
                    t = str(item[1] or "")
                    try:
                        c = float(item[2])
                    except (TypeError, ValueError):
                        c = 0.0
                    if t.strip():
                        texts.append(t)
                        confs.append(max(0.0, min(1.0, c)))
                elif isinstance(item, str) and item.strip():
                    texts.append(item)
                    confs.append(0.0)

            if not texts:
                return None, 0.0

            # Clean up non-alphanumeric chars often found in plates.
            combined = "".join(texts).replace(" ", "").upper()
            # Plate-shape validation: reject garbage reads (vehicle decals / logos
            # like "MITCHELLLINCC" or "DEMARR" that EasyOCR picks up from the body)
            # by requiring a real plate shape -- alphanumeric, 4-9 chars, and at
            # least one digit. This stops non-plate text being stored as a plate.
            allowed = set(self.allowlist)
            combined = "".join(ch for ch in combined if ch in allowed)
            if (
                len(combined) < 4
                or len(combined) > 9
                or not any(ch.isdigit() for ch in combined)
            ):
                return None, 0.0

            # Weight confidence by token length so short noise doesn't skew it.
            total_len = sum(len(t) for t in texts) or 1
            mean_conf = sum(c * len(t) for t, c in zip(texts, confs)) / total_len
            return combined, max(0.0, min(1.0, float(mean_conf)))

        except Exception as e:
            logger.error(f"EasyOCR read failed: {e}")
            return None, 0.0
