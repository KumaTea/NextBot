"""
Text in images: PP-OCR through RapidOCR, on its OpenVINO engine.

OpenVINO on the CPU, which is where OCR beats the DG1 (see README) -- and the
only device RapidOCR's OpenVINO engine compiles for anyway.
"""

import logging
import queue
import time
from dataclasses import dataclass, field

import cv2
import numpy as np

from nbai.config import OCRSettings


log = logging.getLogger(__name__)


# RapidOCR's defaults are not onnxocr's, and only 10 of 33 test images read
# the same with them. These are onnxocr's own settings, which this service
# ran on before, so the text stays what it was (OnnxOCR's MIGRATION.md):
# PP-OCRv6 as onnxocr 4.x ran it...
_V6 = {
    'Global.use_preprocess_img': False,  # else it resizes to 30..2000 px first
    'Global.use_vertical_padding': False,
    'Det.limit_side_len': 736, 'Det.limit_type': 'min',
    'Det.mean': [0.485, 0.456, 0.406], 'Det.std': [0.229, 0.224, 0.225],
    'Det.thresh': 0.2, 'Det.box_thresh': 0.45,
    'Det.unclip_ratio': 1.4, 'Det.max_candidates': 3000, 'Det.use_dilation': False,
}
# ...and PP-OCRv5 as onnxocr 3.x did. Its 'max' sizing is not onnxocr's:
# RapidOCR runs the detector at 960, 1500 or 2000 px by the image's longer
# side where onnxocr always capped at 960, so large images read at a higher
# resolution than before.
_V5 = {
    'Global.use_preprocess_img': False,
    'Global.use_vertical_padding': False,
    'Det.limit_side_len': 960, 'Det.limit_type': 'max',
    'Det.mean': [0.485, 0.456, 0.406], 'Det.std': [0.229, 0.224, 0.225],
    'Det.thresh': 0.3, 'Det.box_thresh': 0.6, 'Det.unclip_ratio': 1.5,
    'Det.max_candidates': 1000, 'Det.use_dilation': False,
}


def _params(name: str) -> dict:
    from rapidocr import EngineType, ModelType, OCRVersion
    if name == 'ppocrv5':
        version, size, tuning = OCRVersion.PPOCRV5, ModelType.MOBILE, _V5
    elif name == 'ppocrv6-tiny':
        version, size, tuning = OCRVersion.PPOCRV6, ModelType.TINY, {**_V6, 'Det.box_thresh': 0.4}
    else:
        version, size, tuning = OCRVersion.PPOCRV6, ModelType.SMALL, _V6
    return {
        **tuning,
        # Lines upside down get turned round, as with onnxocr's use_angle_cls.
        # RapidOCR's default classifier is PP-OCR's 2.0 one, which turned 7 of
        # 33 test images' lines the wrong way; v5's changed one image, and
        # read the rotated name and class off an exam sheet's margin.
        'Global.use_cls': True,
        'Cls.ocr_version': OCRVersion.PPOCRV5,
        # RapidOCR logs every model it loads; warnings only
        'Global.log_level': 'warning',
        # v6 small ships in the wheel; the rest, v5's classifier included,
        # download from modelscope.cn on first use, into the package's
        # models/ folder
        'Det.ocr_version': version, 'Rec.ocr_version': version,
        'Det.model_type': size, 'Rec.model_type': size,
        **{f'{k}.engine_type': EngineType.OPENVINO for k in ('Det', 'Cls', 'Rec')},
        'EngineConfig.openvino.performance_hint': 'LATENCY',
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

    Boxes come back top to bottom, left to right within a row, but a row of
    separate boxes is still separate entries. A box whose vertical centre
    falls inside the current row joins it. (Sorting each row by x matched
    onnxocr's page text less often, 19 of 33 test images against 23.)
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


def _plain_logs():
    """
    RapidOCR logs through its own handler in colour -- escape codes and all
    in the journal. Same handler, plain text.
    """
    from rapidocr.utils.log import logger
    for handler in logger.handlers:
        handler.setFormatter(logging.Formatter(
            '%(asctime)s.%(msecs)03d %(levelname)-8s %(name)s: %(message)s', datefmt='%m-%d %H:%M:%S'))


class OCR:
    def __init__(self, cfg: OCRSettings):
        from rapidocr import RapidOCR
        _plain_logs()

        self.device = 'CPU'
        self.model = cfg.model
        self._max_side = cfg.max_side
        # An engine is not safe to share between threads -- each call sets
        # flags on it, and each model holds a single infer request -- so each
        # worker gets its own.
        self._engines = queue.SimpleQueue()
        params = _params(cfg.model)
        for _ in range(max(1, cfg.workers)):
            self._engines.put(RapidOCR(params=params))

    def recognize(self, img: np.ndarray) -> Page:
        """BGR pixels in (see media.decode_image). Blocking; run it off the event loop."""
        t = time.perf_counter()
        # PP-OCRv6 sizes the detector input by the *short* side and never
        # scales down, so a full-size camera photo goes in at full size --
        # seconds of work and gigabytes of activations.
        scale = min(1.0, self._max_side / max(img.shape[:2]))
        small = img if scale == 1 else cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        engine = self._engines.get()
        try:
            result = engine(small)
        finally:
            self._engines.put(engine)
        elapsed = time.perf_counter() - t
        found = result.boxes is not None and result.txts is not None
        lines = [
            Line(text, round(float(score), 4), [[round(float(x) / scale), round(float(y) / scale)] for x, y in box])
            for box, text, score in (zip(result.boxes, result.txts, result.scores) if found else [])
        ]
        page = Page(_rows(lines), lines, img.shape[1], img.shape[0], round(elapsed, 3))
        log.info(f'OCR {img.shape[1]}x{img.shape[0]} in {elapsed:.2f}s: {len(lines)} lines, '
                 f'{len(page.text)} chars')
        return page
