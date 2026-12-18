"""Tests for non-blocking TTS model loading and VRAM hygiene (v1.9.1).

Covers the fixes for the F5-TTS Cloudflare 520 incident on the Helm-deployed
cluster: model constructors/downloads must run in worker threads so the Uvicorn
event loop (and the Kubernetes probes behind it) keep responding, gc.collect()
must run before torch.cuda.empty_cache() when engines are swapped, and the
F5-TTS reference transcription Whisper model must stay on CPU so it never
competes with F5-TTS for a small vGPU's VRAM budget.
"""

import asyncio
import contextlib
import sys
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import config, tts  # noqa: E402


def _install_fake_f5_modules(monkeypatch, f5tts_factory=None):
    """Register fake f5_tts modules so tts.py imports succeed without ML deps."""
    f5_pkg = ModuleType("f5_tts")
    f5_pkg.__path__ = []
    f5_api = ModuleType("f5_tts.api")
    f5_api.F5TTS = f5tts_factory if f5tts_factory is not None else object
    f5_pkg.api = f5_api
    f5_infer = ModuleType("f5_tts.infer")
    f5_infer.__path__ = []
    f5_utils = ModuleType("f5_tts.infer.utils_infer")

    def _fail_preprocess(*args, **kwargs):
        raise RuntimeError("stop before real inference")

    f5_utils.preprocess_ref_audio_text = _fail_preprocess
    f5_infer.utils_infer = f5_utils
    monkeypatch.setitem(sys.modules, "f5_tts", f5_pkg)
    monkeypatch.setitem(sys.modules, "f5_tts.api", f5_api)
    monkeypatch.setitem(sys.modules, "f5_tts.infer", f5_infer)
    monkeypatch.setitem(sys.modules, "f5_tts.infer.utils_infer", f5_utils)
    return f5_utils


def test_release_other_tts_models_collects_before_empty_cache(monkeypatch):
    order = []
    monkeypatch.setattr(tts.gc, "collect", lambda: order.append("gc"))
    fake_torch = SimpleNamespace(
        cuda=SimpleNamespace(
            is_available=lambda: True,
            empty_cache=lambda: order.append("empty_cache"),
        )
    )
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    kept = object()
    monkeypatch.setattr(tts, "_kokoro_pipeline", kept)
    monkeypatch.setattr(tts, "_f5tts_model", object())
    monkeypatch.setattr(tts, "_chatterbox_model", object())
    monkeypatch.setattr(tts, "_chatterbox_model_device", "cuda:0")

    tts._release_other_tts_models(keep="kokoro")

    # The kept model survives; the others (and their device tags) are cleared.
    assert tts._kokoro_pipeline is kept
    assert tts._f5tts_model is None
    assert tts._chatterbox_model is None
    assert tts._chatterbox_model_device is None
    # gc.collect() must happen BEFORE empty_cache so referenced tensors are
    # actually freed first (vGPU slices have no VRAM to give back otherwise).
    assert order == ["gc", "empty_cache"]


def test_release_other_tts_models_noop_keeps_memory_intact(monkeypatch):
    monkeypatch.setattr(tts, "_kokoro_pipeline", object())

    tts._release_other_tts_models(keep="kokoro")

    assert tts._kokoro_pipeline is not None


def test_f5_model_load_runs_in_worker_thread_and_loop_stays_responsive(tmp_path, monkeypatch):
    """A blocking F5-TTS constructor must not freeze the event loop.

    This is the regression behind the Cloudflare 520: F5TTS(device=...) used
    to run synchronously on Uvicorn's loop, so /api/health stopped answering,
    Kubernetes marked the pod NotReady, and the proxy dropped the request.
    """
    loaded = threading.Event()
    release = threading.Event()
    load_thread_id = {}

    fake_torch = SimpleNamespace(
        cuda=SimpleNamespace(is_available=lambda: True, empty_cache=lambda: None)
    )
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setattr(config, "get_device_string", lambda: "cuda:0")
    monkeypatch.setattr(tts, "_f5tts_model", None)
    monkeypatch.setattr(tts, "_kokoro_pipeline", object())

    class FakeF5TTS:
        def __init__(self, device):
            load_thread_id["id"] = threading.get_ident()
            loaded.set()
            assert release.wait(5), "test did not release the fake constructor"

    _install_fake_f5_modules(monkeypatch, f5tts_factory=FakeF5TTS)

    sample = tmp_path / "reference.wav"
    sample.write_bytes(b"RIFFxxxxWAVE")
    output_path = tmp_path / "preview.wav"

    async def scenario():
        ticks = 0

        async def ticker():
            nonlocal ticks
            while not release.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        task = asyncio.create_task(
            tts._synthesize_f5tts("Hello world.", output_path, 1.0, 0.7, sample)
        )
        ticker_task = asyncio.create_task(ticker())
        # Wait (off-loop) until the blocking constructor has started in a
        # worker thread, then keep the loop busy while it is still blocked.
        await asyncio.get_running_loop().run_in_executor(None, loaded.wait, 5)
        assert loaded.is_set()
        assert load_thread_id["id"] != threading.get_ident(), (
            "F5TTS constructor ran on the event loop thread"
        )
        ticks_when_loading = ticks
        for _ in range(5):
            await asyncio.sleep(0.02)
        assert ticks > ticks_when_loading, (
            "event loop was blocked while the F5-TTS model was loading"
        )
        release.set()
        with pytest.raises(RuntimeError, match="stop before real inference"):
            await task
        await ticker_task

    asyncio.run(scenario())
    # The previous Kokoro model was released for the F5-TTS load.
    assert tts._kokoro_pipeline is None


def test_f5_reference_transcription_keeps_whisper_on_cpu(tmp_path, monkeypatch):
    """Whisper reference transcription must never move tensors to CUDA.

    On a 3.5 GB vGPU slice, loading whisper-base onto CUDA next to F5-TTS
    risks VRAM exhaustion; CPU transcription of a short reference clip is a
    couple of seconds and frees that budget for synthesis.
    """
    import numpy as np
    import soundfile as sf

    calls = []

    class FakeTensor:
        def to(self, device):
            calls.append(f"input_features.to({device})")
            return self

    class FakeInputs:
        input_features = FakeTensor()

    class FakeProcessor:
        @classmethod
        def from_pretrained(cls, model_id):
            calls.append(f"processor.from_pretrained({model_id})")
            return cls()

        def __call__(self, audio, sampling_rate, return_tensors):
            return FakeInputs()

        def batch_decode(self, ids, skip_special_tokens=True):
            return ["Short ref."]

    class FakeWhisperModel:
        @classmethod
        def from_pretrained(cls, model_id):
            calls.append(f"model.from_pretrained({model_id})")
            return cls()

        def to(self, device):
            calls.append(f"model.to({device})")
            return self

        def generate(self, input_features):
            calls.append("model.generate")
            return object()

    fake_transformers = ModuleType("transformers")
    fake_transformers.WhisperProcessor = FakeProcessor
    fake_transformers.WhisperForConditionalGeneration = FakeWhisperModel
    monkeypatch.setitem(sys.modules, "transformers", fake_transformers)

    @contextlib.contextmanager
    def _null_no_grad():
        yield

    fake_torch = SimpleNamespace(
        cuda=SimpleNamespace(is_available=lambda: True, empty_cache=lambda: None),
        no_grad=_null_no_grad,
    )
    monkeypatch.setitem(sys.modules, "torch", fake_torch)

    reference_path = tmp_path / "reference.wav"
    sf.write(reference_path, np.zeros(16000, dtype="float32"), 16000)
    output_path = tmp_path / "out.wav"

    def fake_preprocess(path, text, show_info=None, **kwargs):
        return str(reference_path), []

    f5_utils = _install_fake_f5_modules(monkeypatch)
    f5_utils.preprocess_ref_audio_text = fake_preprocess

    class FakeF5Model:
        def infer(self, ref_file, ref_text, gen_text, speed, **kwargs):
            calls.append("f5.infer")
            return np.zeros(2400, dtype="float32"), 24000, None

    monkeypatch.setattr(tts, "_f5tts_model", FakeF5Model())
    monkeypatch.setattr(tts, "_whisper_model", None)
    monkeypatch.setattr(tts, "_whisper_processor", None)

    asyncio.run(tts._synthesize_f5tts("Hello.", output_path, 1.0, 0.7, reference_path))

    assert "model.generate" in calls, "reference transcription did not run"
    assert "f5.infer" in calls
    cuda_calls = [call for call in calls if "cuda" in call]
    assert cuda_calls == [], f"whisper/inference touched CUDA: {cuda_calls}"


def test_model_load_lock_is_shared_and_reusable():
    lock = tts._get_model_load_lock()
    assert lock is tts._get_model_load_lock()
    assert isinstance(lock, asyncio.Lock)