from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from local_srt.captions import _opencc_converter, convert_chinese
from local_srt.config import SAMPLE_RATE
from local_srt.media import chunk_audio, pcm16_to_float32


class ChunkTests(unittest.TestCase):
    def test_short_audio_is_one_chunk(self):
        audio = np.ones(SAMPLE_RATE * 3, dtype=np.float32)
        chunks = chunk_audio(audio, 10)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0][0], 0.0)

    def test_cuts_at_the_quiet_point_before_the_limit(self):
        audio = np.ones(SAMPLE_RATE * 25, dtype=np.float32)
        quiet = int(SAMPLE_RATE * 8.5)
        audio[quiet : quiet + SAMPLE_RATE // 5] = 0.0
        chunks = chunk_audio(audio, 10, search_seconds=3)
        first_offset, first = chunks[0]
        self.assertEqual(first_offset, 0.0)
        self.assertGreaterEqual(len(first), quiet)
        self.assertLessEqual(len(first), quiet + SAMPLE_RATE // 5)

    def test_chunks_cover_audio_exactly_and_respect_the_limit(self):
        rng = np.random.default_rng(1)
        audio = rng.standard_normal(SAMPLE_RATE * 47).astype(np.float32)
        chunks = chunk_audio(audio, 10, search_seconds=2)
        self.assertTrue(all(len(chunk) <= SAMPLE_RATE * 10 for _offset, chunk in chunks))
        np.testing.assert_array_equal(np.concatenate([chunk for _offset, chunk in chunks]), audio)
        position = 0
        for offset, chunk in chunks:
            self.assertAlmostEqual(offset, position / SAMPLE_RATE)
            position += len(chunk)

    def test_pcm16_to_float32(self):
        data = np.array([0, 16384, -32768], dtype="<i2").tobytes() + b"\x01"
        audio, seconds = pcm16_to_float32(data)
        np.testing.assert_allclose(audio, [0.0, 0.5, -1.0])
        self.assertAlmostEqual(seconds, 3 / SAMPLE_RATE)


class ConverterTests(unittest.TestCase):
    def test_converter_is_built_once(self):
        _opencc_converter.cache_clear()
        convert_chinese("这是测试", "traditional")
        convert_chinese("这是测试", "traditional")
        self.assertEqual(_opencc_converter.cache_info().misses, 1)
        self.assertEqual(convert_chinese("测试", "preserve"), "测试")


if __name__ == "__main__":
    unittest.main()
