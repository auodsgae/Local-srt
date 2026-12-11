from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from local_srt import qwen_backend


class FakeOOM(RuntimeError):
    pass


class FakeModel:
    def __init__(self, limit):
        self.limit = limit
        self.max_inference_batch_size = 4
        self.calls = []

    def transcribe(self, audio, language, return_time_stamps):
        self.calls.append(len(audio))
        if len(audio) > self.limit:
            raise FakeOOM("CUDA out of memory")
        return [SimpleNamespace(language="Chinese", text="好", time_stamps=[]) for _ in audio]


class BackendTests(unittest.TestCase):
    def test_halves_the_batch_when_gpu_memory_runs_out(self):
        backend = qwen_backend.QwenBackend(device="cuda", cache_dir=Path(tempfile.mkdtemp()))
        backend._model = FakeModel(limit=1)
        backend._torch = SimpleNamespace(cuda=SimpleNamespace(OutOfMemoryError=FakeOOM, empty_cache=lambda: None))
        backend.device = "cuda"
        backend.batch_size = 4
        chunks = [np.zeros(16_000, dtype=np.float32) for _ in range(4)]
        results = backend.transcribe_batch(chunks)
        self.assertEqual(len(results), 4)
        self.assertEqual(backend.batch_size, 1)
        self.assertIsNotNone(backend.seconds_per_audio_second)

    def test_falls_back_to_cpu_without_cuda(self):
        events = []
        original = qwen_backend.assert_runtime_ready

        def ready(device):
            if device == "cuda":
                raise qwen_backend.BackendError("CUDA is unavailable.")
            return "CPU"

        qwen_backend.assert_runtime_ready = ready
        try:
            self.assertEqual(qwen_backend.resolve_device("cuda", events.append), "cpu")
        finally:
            qwen_backend.assert_runtime_ready = original
        self.assertEqual(events[0]["type"], "device")
        self.assertEqual(events[0]["device"], "cpu")

    def test_uses_local_folder_once_download_is_marked_complete(self):
        cache = Path(tempfile.mkdtemp())
        repo = cache / "models--Org--Model"
        snapshot = repo / "snapshots" / "abc"
        snapshot.mkdir(parents=True)
        (repo / "refs").mkdir()
        (repo / "refs" / "main").write_text("abc")
        (snapshot / "config.json").write_text("{}")
        (repo / qwen_backend.DOWNLOAD_MARKER).touch()
        self.assertEqual(Path(qwen_backend.ensure_model("Org/Model", cache, "model", lambda _e: None)), snapshot)


if __name__ == "__main__":
    unittest.main()
