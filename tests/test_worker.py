from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import io
import json
from types import SimpleNamespace
from unittest import mock

from local_srt import pipeline, qwen_backend, worker
from local_srt.worker import build_parser, default_output_path


class WorkerTests(unittest.TestCase):
    def test_default_output_path(self):
        self.assertEqual(default_output_path(Path("clip.mp4")), Path("clip.srt"))

    def test_transcribe_arguments(self):
        args = build_parser().parse_args(
            [
                "transcribe",
                "--input",
                "clip.mp4",
                "--output",
                "clip.srt",
                "--language",
                "auto",
                "--model",
                "1.7b",
                "--device",
                "cpu",
                "--script",
                "traditional",
                "--caption-style",
                "natural",
            ]
        )
        self.assertEqual(args.command, "transcribe")
        self.assertEqual(args.model, "1.7b")
        self.assertEqual(args.device, "cpu")

    def test_serve_keeps_one_backend_for_several_files(self):
        created = []

        class Backend:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                created.append(self)

            def matches(self, model, device):
                return (model, device) == (self.kwargs["model_size"], self.kwargs["device"])

        def fake_transcribe(input_path, output_path, *, progress, backend, **_kwargs):
            progress({"type": "progress", "stage": "Working"})
            return output_path, 0.5

        requests = [
            {"id": 1, "input": "a.wav", "output": "a.srt", "model": "1.7b", "device": "cpu"},
            {"id": 2, "input": "b.wav", "output": "b.srt", "model": "1.7b", "device": "cpu"},
        ]
        stdin = SimpleNamespace(buffer=io.BytesIO("".join(json.dumps(r) + "\n" for r in requests).encode()))
        stdout = io.StringIO()
        with mock.patch.object(qwen_backend, "QwenBackend", Backend), \
                mock.patch.object(pipeline, "transcribe_file", fake_transcribe), \
                mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stdout", stdout):
            self.assertEqual(worker.main(["serve"]), 0)
        events = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(len(created), 1)
        self.assertEqual(events[0]["type"], "ready")
        results = [event for event in events if event["type"] == "result"]
        self.assertEqual([event["job"] for event in results], [1, 2])
        self.assertTrue(all("job" in event for event in events[1:]))


if __name__ == "__main__":
    unittest.main()
