from __future__ import annotations

import shutil
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np

from .config import CHUNK_SEARCH_SECONDS, SAMPLE_RATE, bundled_base_dir


class MediaError(RuntimeError):
    pass


def find_ffmpeg() -> Path | None:
    found = shutil.which("ffmpeg")
    if found:
        return Path(found)
    local = bundled_base_dir() / "ffmpeg" / ("ffmpeg.exe" if sys.platform == "win32" else "ffmpeg")
    if local.exists():
        return local
    try:
        from imageio_ffmpeg import get_ffmpeg_exe

        return Path(get_ffmpeg_exe())
    except (ImportError, RuntimeError):
        return None


def decode_to_pcm16k(input_path: Path, ffmpeg_path: Path | None = None) -> tuple[np.ndarray, float]:
    ffmpeg = ffmpeg_path or find_ffmpeg()
    if not ffmpeg:
        raise MediaError("ffmpeg was not found. Run the Local SRT installer or install ffmpeg on your PATH.")
    if not input_path.exists():
        raise MediaError(f"Input file does not exist: {input_path}")

    # Raw 16-bit PCM straight from ffmpeg's stdout: the same samples a WAV file
    # would hold, without writing and re-reading a temporary file.
    cmd = [
        str(ffmpeg),
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-i",
        str(input_path),
        "-vn",
        "-ar",
        str(SAMPLE_RATE),
        "-ac",
        "1",
        "-f",
        "s16le",
        "-acodec",
        "pcm_s16le",
        "pipe:1",
    ]
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=creationflags,
        check=False,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.decode(errors="replace")
        last_line = next((line.strip() for line in reversed(stderr.splitlines()) if line.strip()), "unknown ffmpeg error")
        raise MediaError(f"ffmpeg failed: {last_line}")
    return pcm16_to_float32(proc.stdout)


def pcm16_to_float32(data: bytes) -> tuple[np.ndarray, float]:
    usable = len(data) - (len(data) % 2)
    audio = np.frombuffer(data[:usable], dtype="<i2").astype(np.float32) / 32768.0
    return audio, len(audio) / SAMPLE_RATE


def read_wav_float32(path: Path) -> tuple[np.ndarray, float]:
    with wave.open(str(path), "rb") as wav:
        if wav.getnchannels() != 1 or wav.getframerate() != SAMPLE_RATE:
            raise MediaError("Decoded WAV is not 16 kHz mono.")
        sample_width = wav.getsampwidth()
        frames = wav.readframes(wav.getnframes())
    if sample_width != 2:
        raise MediaError("Decoded WAV is not 16-bit PCM.")
    return pcm16_to_float32(frames)


def chunk_audio(
    audio: np.ndarray,
    max_seconds: float,
    search_seconds: float = CHUNK_SEARCH_SECONDS,
    window_ms: float = 100.0,
) -> list[tuple[float, np.ndarray]]:
    """Split audio into pieces of at most ``max_seconds``.

    Each cut is placed at the quietest point within ``search_seconds`` before
    the limit, so a cut rarely lands in the middle of a word. The pieces cover
    the audio exactly, with no gaps or overlaps.
    """
    total = len(audio)
    max_samples = max(1, int(max_seconds * SAMPLE_RATE))
    search = min(max_samples - 1, int(search_seconds * SAMPLE_RATE))
    window = max(1, int(window_ms / 1000 * SAMPLE_RATE))
    chunks: list[tuple[float, np.ndarray]] = []
    start = 0
    while total - start > max_samples:
        limit = start + max_samples
        left = limit - search
        boundary = limit
        if limit - left > window:
            energy = np.convolve(np.abs(audio[left:limit]), np.ones(window, dtype=np.float32), mode="valid")
            quietest = int(np.argmin(energy))
            boundary = left + quietest + int(np.argmin(np.abs(audio[left + quietest : left + quietest + window])))
        boundary = max(start + 1, min(boundary, limit))
        chunks.append((start / SAMPLE_RATE, audio[start:boundary]))
        start = boundary
    if start < total:
        chunks.append((start / SAMPLE_RATE, audio[start:total]))
    return chunks
