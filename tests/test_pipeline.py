from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from local_srt import pipeline
from local_srt.captions import SimpleAlignmentItem


class FakeBackend:
    instances = []

    def __init__(self, batch_size=1, **kwargs):
        self.loaded = False
        self.calls = 0
        self.batch_sizes = []
        self.batch_size = batch_size
        self.seconds_per_audio_second = None
        self.progress = None
        FakeBackend.instances.append(self)

    def load(self):
        self.loaded = True

    def transcribe_chunk(self, chunk, *, language=None):
        self.calls += 1
        assert self.loaded
        return SimpleNamespace(
            text="Hello.",
            alignment_items=[
                SimpleAlignmentItem("Hello", 0.0, 0.2),
            ],
        )

    def transcribe_batch(self, chunks, *, language=None):
        self.batch_sizes.append(len(chunks))
        return [self.transcribe_chunk(chunk, language=language) for chunk in chunks]


class PipelineTests(unittest.TestCase):
    def test_progress_only_reports_measured_percentages(self):
        original_decode = pipeline.decode_to_pcm16k
        original_chunk = pipeline.chunk_audio
        original_backend = pipeline.QwenBackend
        try:
            pipeline.decode_to_pcm16k = lambda _path: (np.zeros(32_000, dtype=np.float32), 2.0)
            pipeline.chunk_audio = lambda _audio, _seconds: [
                (0.0, np.zeros(16_000, dtype=np.float32)),
                (1.0, np.zeros(16_000, dtype=np.float32)),
            ]
            pipeline.QwenBackend = FakeBackend
            FakeBackend.instances = []
            events = []
            with tempfile.TemporaryDirectory() as tmpdir:
                output_path = Path(tmpdir) / "output.srt"
                pipeline.transcribe_file(
                    Path(tmpdir) / "input.wav",
                    output_path,
                    device="cpu",
                    progress=events.append,
                )
                content = output_path.read_text(encoding="utf-8")
                self.assertEqual(content.count("Hello\n"), 2)
                self.assertNotIn("Hello.", content)
            progress_events = [event for event in events if event.get("type") == "progress"]
            busy_events = [event for event in progress_events if event.get("mode") == "indeterminate"]
            measured_events = [event for event in progress_events if event.get("mode") == "determinate"]
            self.assertTrue(busy_events)
            self.assertTrue(all("percent" not in event for event in busy_events))
            measured_percents = [event["percent"] for event in measured_events]
            self.assertEqual(measured_percents, sorted(measured_percents))
            self.assertEqual(sorted(set(measured_percents)), [50, 99, 100])
            first_completed_chunk = next(event for event in measured_events if event["percent"] == 50)
            self.assertEqual(first_completed_chunk["completed_audio_seconds"], 1.0)
            self.assertEqual(first_completed_chunk["total_audio_seconds"], 2.0)
            self.assertTrue(any(event["stage"] == "Reading audio" for event in busy_events))
            self.assertTrue(any(event["stage"] == "Loading the speech models" for event in busy_events))
            self.assertTrue(any(event["stage"] == "Saving subtitles" for event in measured_events))
            self.assertEqual(FakeBackend.instances[0].calls, 2)
        finally:
            pipeline.decode_to_pcm16k = original_decode
            pipeline.chunk_audio = original_chunk
            pipeline.QwenBackend = original_backend

    def test_single_chunk_stays_indeterminate_until_audio_is_finished(self):
        original_decode = pipeline.decode_to_pcm16k
        original_chunk = pipeline.chunk_audio
        original_backend = pipeline.QwenBackend
        try:
            audio = np.zeros(16_000, dtype=np.float32)
            pipeline.decode_to_pcm16k = lambda _path: (audio, 1.0)
            pipeline.chunk_audio = lambda _audio, _seconds: [(0.0, audio)]
            pipeline.QwenBackend = FakeBackend
            events = []
            with tempfile.TemporaryDirectory() as tmpdir:
                pipeline.transcribe_file(
                    Path(tmpdir) / "input.wav",
                    Path(tmpdir) / "output.srt",
                    device="cpu",
                    progress=events.append,
                )

            progress_events = [event for event in events if event.get("type") == "progress"]
            first_measured = next(index for index, event in enumerate(progress_events) if "percent" in event)
            self.assertTrue(all(event["mode"] == "indeterminate" for event in progress_events[:first_measured]))
            self.assertTrue(all(event["percent"] >= 99 for event in progress_events[first_measured:]))
        finally:
            pipeline.decode_to_pcm16k = original_decode
            pipeline.chunk_audio = original_chunk
            pipeline.QwenBackend = original_backend

    def test_reuses_given_backend_and_batches_chunks(self):
        original_decode = pipeline.decode_to_pcm16k
        original_chunk = pipeline.chunk_audio
        try:
            pipeline.decode_to_pcm16k = lambda _path: (np.zeros(48_000, dtype=np.float32), 3.0)
            pipeline.chunk_audio = lambda _audio, _seconds: [
                (float(i), np.zeros(16_000, dtype=np.float32)) for i in range(3)
            ]
            backend = FakeBackend(batch_size=2)
            with tempfile.TemporaryDirectory() as tmpdir:
                for name in ("a", "b"):
                    pipeline.transcribe_file(
                        Path(tmpdir) / f"{name}.wav",
                        Path(tmpdir) / f"{name}.srt",
                        device="cpu",
                        backend=backend,
                    )
                    self.assertEqual((Path(tmpdir) / f"{name}.srt").read_text(encoding="utf-8").count("Hello\n"), 3)
            self.assertEqual(backend.batch_sizes, [2, 1, 2, 1])
        finally:
            pipeline.decode_to_pcm16k = original_decode
            pipeline.chunk_audio = original_chunk

    def test_reports_eta_once_speed_is_known(self):
        original_decode = pipeline.decode_to_pcm16k
        original_chunk = pipeline.chunk_audio
        try:
            pipeline.decode_to_pcm16k = lambda _path: (np.zeros(32_000, dtype=np.float32), 2.0)
            pipeline.chunk_audio = lambda _audio, _seconds: [
                (0.0, np.zeros(16_000, dtype=np.float32)),
                (1.0, np.zeros(16_000, dtype=np.float32)),
            ]
            events = []
            with tempfile.TemporaryDirectory() as tmpdir:
                pipeline.transcribe_file(
                    Path(tmpdir) / "a.wav", Path(tmpdir) / "a.srt", device="cpu",
                    progress=events.append, backend=FakeBackend(),
                )
            self.assertTrue(any("eta_seconds" in event for event in events if event.get("percent") == 50))
            self.assertTrue(all(event.get("phase") for event in events if event.get("type") == "progress"))
        finally:
            pipeline.decode_to_pcm16k = original_decode
            pipeline.chunk_audio = original_chunk


if __name__ == "__main__":
    unittest.main()
