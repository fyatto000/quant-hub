"""Private inference process. Only tensors' input frames and predictions cross the pipe."""
from __future__ import annotations

import multiprocessing
from multiprocessing.connection import wait
import random
import sys

from .config import (KRONOS_DIR, KRONOS_MAX_CONTEXT, KRONOS_MODEL_ID, KRONOS_TOKENIZER_ID,
                     LOCAL_MODEL_DIR, LOCAL_TOKENIZER_DIR)


class InferenceOOM(RuntimeError):
    pass


def _load(device):
    sys.path.insert(0, str(KRONOS_DIR))
    from model import Kronos, KronosPredictor, KronosTokenizer

    local = LOCAL_TOKENIZER_DIR.exists() and LOCAL_MODEL_DIR.exists()
    tok = KronosTokenizer.from_pretrained(str(LOCAL_TOKENIZER_DIR) if local else KRONOS_TOKENIZER_ID)
    mdl = Kronos.from_pretrained(str(LOCAL_MODEL_DIR) if local else KRONOS_MODEL_ID)
    return KronosPredictor(model=mdl, tokenizer=tok, device=device, max_context=KRONOS_MAX_CONTEXT)


def _serve(pipe):
    with pipe:
        try:
            import torch
            import numpy as np
            gpu = torch.cuda.is_available()
            device = "cuda:0" if gpu else "cpu"
            pipe.send(("ok", (device, torch.cuda.get_device_name(0) if gpu else None)))
            predictor = None
            while True:
                request = pipe.recv()
                if request is None:
                    return
                if predictor is None:
                    predictor = _load(device)
                seed, kwargs = request
                if seed is not None:
                    random.seed(seed)
                    np.random.seed(seed)
                    torch.manual_seed(seed)
                    if gpu:
                        torch.cuda.manual_seed_all(seed)
                with torch.inference_mode():
                    pipe.send(("ok", predictor.predict_batch(**kwargs)))
                del request, kwargs
        except (EOFError, BrokenPipeError):
            return
        except Exception as exc:
            cuda = getattr(sys.modules.get("torch"), "cuda", None)
            oom = isinstance(exc, getattr(cuda, "OutOfMemoryError", ()))
            pipe.send(("oom" if oom else "error", f"{type(exc).__name__}: {exc}"))


class PredictorProcess:
    """The service lock serializes all requests. Closing the pipe also handles parent exit."""

    def __init__(self):
        ctx = multiprocessing.get_context("spawn")
        self.pipe, remote = ctx.Pipe()
        self.process = ctx.Process(target=_serve, args=(remote,), daemon=True, name="Kronos")
        try:
            self.process.start()
        finally:
            remote.close()
        try:
            self.info = self._receive()
        except BaseException:
            self.close()
            raise

    def _receive(self):
        try:
            # A Windows spawn failure can leave a duplicate pipe handle open
            # without a child to send a response. Never hold the model lock
            # waiting for a dead worker. Prefer a final queued OOM message.
            ready = wait([self.pipe, self.process.sentinel])
            if self.pipe not in ready and not self.pipe.poll():
                raise EOFError("predictor exited")
            status, result = self.pipe.recv()
        except (EOFError, OSError) as exc:
            raise RuntimeError("Kronos 预测进程已退出，请检查可用内存") from exc
        if status == "oom":
            raise InferenceOOM(result)
        if status != "ok":
            raise RuntimeError(result)
        return result

    def predict_batch(self, seed, **kwargs):
        self.pipe.send((seed, kwargs))
        return self._receive()

    def close(self):
        self.pipe.close()
        self.process.join(timeout=3)
        if self.process.is_alive():
            self.process.terminate()
            self.process.join()
        self.process.close()
