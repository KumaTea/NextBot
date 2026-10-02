"""
Text in images: PP-OCR through onnxocr, executed by OpenVINO.

onnxocr would run its models on onnxruntime; ovsession swaps that for
OpenVINO, on the CPU -- where it beats the DG1 (see ovsession).
"""

import logging
import os
import sys
import time
from dataclasses import dataclass, field

import cv2
import numpy as np

from nbai.config import OCRSettings
from nbai.ovsession import Session, core, onnxocr_sessions, pick_device


log = logging.getLogger(__name__)


def _model_kwargs(name: str) -> dict:
    if name == 'ppocrv6-small':
        return {'ocr_model_size': 'small'}
    if name == 'ppocrv6-tiny':
        return {'ocr_model_size': 'tiny'}
    # onnxocr 4.x fills in PP-OCRv6 defaults for anything not given, so v5
    # has to name every one of them: its models, and upstream's v5 tuning
    import onnxocr
    root = os.path.join(os.path.dirname(onnxocr.__file__), 'models', 'ppocrv5')
    return {
        'det_model_dir': f'{root}/det/det.onnx',
        'rec_model_dir': f'{root}/rec/rec.onnx',
        'rec_char_dict_path': f'{root}/ppocrv5_dict.txt',
        'det_limit_side_len': 960,
        'det_limit_type': 'max',
        'det_db_thresh': 0.3,
        'det_db_box_thresh': 0.6,
        'det_db_unclip_ratio': 1.5,
        'det_db_max_candidates': 1000,
    }


@dataclass
class Line:
    text: str
    score: float
    # four corners, clockwise from top-left, in image pixels
    box: list[list[int]]


@dataclass
class Page:
    text: str
    lines: list[Line] = field(default_factory=list)
    width: int = 0
    height: int = 0
    elapsed: float = 0


def _rows(lines: list[Line]) -> str:
    """
    The page as text: one line per visual row.

    onnxocr hands boxes back top to bottom, left to right within a row, but
    a row of separate boxes is still separate entries. A box whose vertical
    centre falls inside the current row joins it.
    """
    rows, top, bottom = [], None, None
    for line in lines:
        ys = [p[1] for p in line.box]
        centre = (min(ys) + max(ys)) / 2
        if rows and top <= centre <= bottom:
            rows[-1].append(line.text)
            bottom = max(bottom, max(ys))
        else:
            rows.append([line.text])
            top, bottom = min(ys), max(ys)
    return '\n'.join(' '.join(r) for r in rows)


def _quiet_onnxocr():
    """
    onnxocr logs every session it creates, in colour, through its own loguru
    handler -- escape codes and all in the journal. Warnings only, plain.
    """
    from loguru import logger
    logger.remove()
    logger.add(sys.stderr, level='WARNING', colorize=False,
               format='{time:MM-DD HH:mm:ss.SSS} {level: <8} {name}: {message}')


class OCR:
    def __init__(self, cfg: OCRSettings):
        from onnxocr.onnx_paddleocr import ONNXPaddleOcr
        _quiet_onnxocr()

        self.device = pick_device(cfg.device)
        self.model = cfg.model
        self._max_side = cfg.max_side
        config = {'PERFORMANCE_HINT': 'LATENCY'}

        def factory(path):
            return Session(core(), path, self.device, config)

        with onnxocr_sessions(factory):
            self._ocr = ONNXPaddleOcr(use_angle_cls=True, use_gpu=False, **_model_kwargs(cfg.model))

    def recognize(self, img: np.ndarray) -> Page:
        """BGR pixels in (see media.decode_image). Blocking; run it off the event loop."""
        t = time.perf_counter()
        # PP-OCRv6 sizes the detector input by the *short* side and never
        # scales down, so a full-size camera photo goes in at full size --
        # seconds of work and gigabytes of activations on a 4 GB card.
        scale = min(1.0, self._max_side / max(img.shape[:2]))
        small = img if scale == 1 else cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        result = self._ocr.ocr(small)
        elapsed = time.perf_counter() - t
        lines = [
            Line(text, round(float(score), 4), [[round(x / scale), round(y / scale)] for x, y in box])
            for box, (text, score) in (result[0] if result and result[0] else [])
        ]
        page = Page(_rows(lines), lines, img.shape[1], img.shape[0], round(elapsed, 3))
        log.info(f'OCR {img.shape[1]}x{img.shape[0]} in {elapsed:.2f}s: {len(lines)} lines, '
                 f'{len(page.text)} chars')
        return page
