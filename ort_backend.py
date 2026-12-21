"""Portable ONNX selection and MDX fallback. No system package mutations."""
from functools import lru_cache
import importlib
import os
from pathlib import Path
import sys
from threading import RLock

NAMES = {'cuda':'CUDAExecutionProvider', 'directml':'DmlExecutionProvider', 'cpu':'CPUExecutionProvider'}
LABELS = {'auto':'自动', 'cuda':'CUDA', 'directml':'DirectML', 'cpu':'CPU'}
_lock = RLock()


@lru_cache(maxsize=1)
def runtime():
    root = Path(__file__).resolve().parent
    optional = root/'gpu_vendor'
    cuda = root/'audio_vendor'/'onnxruntime'/'capi'/'onnxruntime_providers_cuda.dll'
    with _lock:
        if 'onnxruntime' in sys.modules:
            return importlib.import_module('onnxruntime')
        if (optional/'onnxruntime'/'__init__.py').is_file() and not cuda.exists():
            sys.path.insert(0, str(optional))
            try:
                return importlib.import_module('onnxruntime')
            except (OSError, ImportError):
                # An optional wheel may not load on a different Windows machine.
                for key in tuple(sys.modules):
                    if key.startswith('onnxruntime.'):
                        sys.modules.pop(key, None)
            finally:
                sys.path.remove(str(optional))
        return importlib.import_module('onnxruntime')


def available():
    try:
        return list(runtime().get_available_providers())
    except (OSError, ImportError):
        return []


def candidates(backend, available_names, providers=None):
    if backend not in LABELS:
        raise ValueError('未知的 ONNX 后端')
    requested = providers or ([NAMES['cuda'], NAMES['directml']] if backend=='auto' else [NAMES[backend]])
    names = [name for name in requested if name in available_names]
    return list(dict.fromkeys([*names, NAMES['cpu']]))


def infer(model, backend, providers, report, compute):
    ort = runtime()
    names = candidates(backend, ort.get_available_providers(), providers)
    if backend not in ('auto','cpu') and NAMES[backend] not in names:
        report(9, f'{LABELS[backend]} 不可用，使用 CPU')
    for name in names:
        options = ort.SessionOptions()
        options.intra_op_num_threads = min(4, os.cpu_count() or 1)
        if name == NAMES['directml']:
            options.enable_mem_pattern = False
            options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        selected = next((LABELS[k] for k,v in NAMES.items() if v==name),name)
        session = None
        try:
            session = ort.InferenceSession(str(model), sess_options=options, providers=[name])
            if name not in session.get_providers():
                raise RuntimeError('运行时未启用请求的设备')
            report(10, f'推理后端 · {selected}')
            return compute(session, selected)
        except InterruptedError:
            raise
        except Exception as exc:
            if name == NAMES['cpu']:
                raise
            report(9, f'{selected} 推理失败，尝试下一后端 · {str(exc)[:160]}')
        finally:
            del session
