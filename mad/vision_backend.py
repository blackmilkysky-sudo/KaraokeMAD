"""Per-job ONNX detectors. The quantized CLIP pair keeps its CPU calibration."""
from pathlib import Path
import sys

import numpy as np
import vision_models as models

root = str(Path(__file__).resolve().parent.parent)
if root not in sys.path:
    sys.path.insert(0, root)
import ort_backend as backends


# Symbol names in the two pinned ONNX detectors. Fixed dimensions let DirectML
# compile a graph once. A portrait reference image may have a different shape.
DIMS = {
    'face.onnx': ('batch', None, 'height', 'width'),
    'text_detect.onnx': ('p2o.DynamicDimension.0', None, 'p2o.DynamicDimension.1', 'p2o.DynamicDimension.2'),
}
CPU = backends.NAMES['cpu']
DML = backends.NAMES['directml']
LABELS = {provider: backends.LABELS[name] for name, provider in backends.NAMES.items()}


def open_session(file, provider=CPU, shape=None):
    ort = backends.runtime()
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 4
    if provider == DML:
        opts.enable_mem_pattern = False
        opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        for name, size in zip(DIMS[file], shape):
            if name:
                opts.add_free_dimension_override_by_name(name, size)
    session = ort.InferenceSession(str(models.ROOT/file), sess_options=opts, providers=[provider])
    if provider not in session.get_providers():
        raise RuntimeError('运行时未启用请求的设备')
    session.disable_fallback()  # Retry here so the reported device follows the actual one.
    return session


class Detector:
    def __init__(self, file, backend='auto', status=lambda _: None):
        if backend not in backends.LABELS:
            raise ValueError('未知的视觉推理设备')
        self.file = file
        self.backend = backend
        self.status = status
        self.session = self.shape = None
        self.providers = None
        self.used = []
        self.failures = []

    def run(self, outputs, inputs):
        if self.providers is None:
            self.providers = backends.candidates(self.backend, backends.available())
            if self.backend != 'cpu' and self.providers == [CPU]:
                self.status(f'{self.file} · 所选 GPU 后端不可用，使用 CPU（较慢）')
        while self.providers:
            provider = self.providers[0]
            shape = next(iter(inputs.values())).shape if provider == DML else None
            try:
                if self.session is None or self.shape != shape:
                    self.session = None
                    self.session = open_session(self.file, provider, shape)
                    self.shape = shape
                result = self.session.run(outputs, inputs)
                if provider != CPU and not np.isfinite(result[0]).all():
                    raise RuntimeError('结果出现非有限数值')
            except Exception as exc:
                if provider == CPU:
                    raise
                self.session = None
                self.providers.pop(0)
                self.failures.append(provider)
                self.status(f'{self.file} · {LABELS[provider]} 失败，改用 {LABELS[self.providers[0]]} · {str(exc)[:140]}')
                continue
            if provider not in self.used:
                self.used.append(provider)
                self.status(f'{self.file} · {LABELS[provider]}')
            return result

    def report(self):
        return dict(requested=self.backend, used=self.used.copy(), failed=self.failures.copy())


def cache_version(version, backend):
    # Keep v1/v2 CPU caches valid. A deliberate CPU run must never return GPU features.
    return version if backend == 'cpu' else f'{version}-{backend}-1'
