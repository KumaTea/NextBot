"""
onnxruntime-shaped sessions that run on OpenVINO.

onnxocr builds every model through `onnxocr.inference_engine.InferenceSession`
and touches nothing on what it gets back but get_inputs, get_outputs,
get_modelmeta and run. Swapping that one class moves the whole pipeline --
detector, recognizer, orientation classifier -- onto OpenVINO without
forking onnxocr, and without onnxruntime-openvino, which would bring a second
copy of the OpenVINO runtime into a process that already has one for whisper.

On the CPU, OpenVINO matches onnxruntime's output exactly and does it with
~40% less CPU time.

The DG1 is no use here, measured three ways. With dynamic shapes it compiles
kernels for every new input size -- 2-7 s each, and every photo a bot gets is
a new size -- so the median image took 9 s. Padding inputs to fixed-size
buckets fixes the compiles but not the pipeline: dozens of small recognizer
calls per image each pay a GPU round trip, the median came to 650 ms against
280 ms on the CPU, and the padding cost accuracy. Detector-only on the GPU
saved 10% of CPU time and was still slower. onnxruntime-openvino runs the
same runtime underneath and behaves the same.
"""

import logging
from contextlib import contextmanager
from types import SimpleNamespace

import openvino as ov


log = logging.getLogger(__name__)

_core = None


def core() -> ov.Core:
    """One Core per process, with the compiled-model cache switched on."""
    global _core
    if _core is None:
        from nbai.config import settings
        _core = ov.Core()
        _core.set_property({'CACHE_DIR': str(settings.cache_dir / 'ocr')})
    return _core


def pick_device(wanted: str) -> str:
    """`wanted` if OpenVINO can see it, else the CPU -- loudly."""
    available = core().available_devices
    if wanted.split('.')[0].upper() in {d.split('.')[0] for d in available}:
        return wanted
    log.warning(f'OpenVINO device {wanted} is not available (have {available}); using CPU')
    return 'CPU'


def _metadata(model: ov.Model):
    """ONNX metadata_props, which OpenVINO keeps under rt_info['framework']."""
    rt = model.get_rt_info()
    meta = rt['framework'] if 'framework' in rt.keys() else {}
    return SimpleNamespace(custom_metadata_map={k: v.astype(str) for k, v in meta.items()})


class Session:
    """A compiled model behind the slice of onnxruntime's API onnxocr uses."""

    def __init__(self, core: ov.Core, path: str, device: str, config: dict):
        model = core.read_model(path)
        self._meta = _metadata(model)
        self._inputs = [SimpleNamespace(name=p.get_any_name()) for p in model.inputs]
        self._outputs = [SimpleNamespace(name=p.get_any_name()) for p in model.outputs]
        self._compiled = core.compile_model(model, device, config)
        # Idle infer requests. A request is not safe to share between threads
        # and creating one per call allocates its buffers every time, so each
        # caller borrows one; list.pop/append are atomic.
        self._idle = []

    def get_inputs(self):
        return self._inputs

    def get_outputs(self):
        return self._outputs

    def get_modelmeta(self):
        return self._meta

    def run(self, output_names, input_feed, run_options=None):
        try:
            req = self._idle.pop()
        except IndexError:
            req = self._compiled.create_infer_request()
        try:
            # share_outputs=False (the default) hands back copies, so the
            # request can go back to the pool before the caller reads them
            res = req.infer(input_feed)
        finally:
            self._idle.append(req)
        return [res[n] for n in output_names or [o.name for o in self._outputs]]


@contextmanager
def onnxocr_sessions(factory):
    """Have onnxocr build its sessions with `factory(path)` inside the block."""
    import onnxocr.inference_engine as engine
    original = engine.InferenceSession
    engine.InferenceSession = lambda path, sess_options=None, providers=None: factory(path)
    try:
        yield
    finally:
        engine.InferenceSession = original
