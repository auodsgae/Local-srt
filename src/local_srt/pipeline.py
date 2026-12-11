from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Callable

from .captions import SimpleAlignmentItem, build_natural_captions, convert_chinese
from .config import MAX_ALIGN_CHUNK_SECONDS, SAMPLE_RATE
from .media import chunk_audio, decode_to_pcm16k
from .qwen_backend import QwenBackend
from .srt import Subtitle, write_srt

ProgressCallback = Callable[[dict], None]


def _emit_progress(
    emit: ProgressCallback,
    input_path: Path,
    stage: str,
    *,
    percent: int | None = None,
    phase: str = "transcribe",
    **details: object,
) -> None:
    event: dict[str, object] = {
        "type": "progress",
        "file": str(input_path),
        "phase": phase,
        "mode": "indeterminate" if percent is None else "determinate",
        "stage": stage,
        **details,
    }
    if percent is not None:
        event["percent"] = max(0, min(100, percent))
    emit(event)


def _fallback_caption(text: str, start: float, end: float, script: str) -> list[Subtitle]:
    text = convert_chinese(text.strip(), script)
    return [Subtitle(start, end, text)] if text else []


class _ProgressTicker:
    """Moves the progress bar while one batch of audio is being transcribed.

    The estimate uses the speed measured on earlier batches (or earlier files
    in the same session) and never passes 95% of the batch, so the bar does not
    run ahead of the real work.
    """

    def __init__(self, report: Callable[[float], None], expected_seconds: float | None) -> None:
        self._report = report
        self._expected = expected_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "_ProgressTicker":
        if self._expected and self._expected > 2:
            self._thread = threading.Thread(target=self._run, name="progress", daemon=True)
            self._thread.start()
        return self

    def _run(self) -> None:
        assert self._expected
        started = time.monotonic()
        while not self._stop.wait(1.0):
            self._report(min(0.95, (time.monotonic() - started) / self._expected))

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()


def transcribe_file(
    input_path: Path,
    output_path: Path,
    *,
    language: str = "auto",
    model_size: str = "1.7b",
    device: str = "cuda",
    script: str = "traditional",
    caption_style: str = "natural",
    progress: ProgressCallback | None = None,
    backend: QwenBackend | None = None,
) -> tuple[Path, float]:
    emit = progress or (lambda _event: None)
    started = time.perf_counter()
    emit({"type": "status", "message": "Decoding media with ffmpeg"})
    _emit_progress(emit, input_path, "Reading audio")
    audio, duration = decode_to_pcm16k(input_path)
    chunks = chunk_audio(audio, MAX_ALIGN_CHUNK_SECONDS)
    if not chunks:
        raise RuntimeError("No audio samples were decoded from the input file.")

    if backend is None:
        backend = QwenBackend(model_size=model_size, device=device, progress=emit)
    else:
        backend.progress = emit
    _emit_progress(emit, input_path, "Loading the speech models", phase="load")
    backend.load()

    total_samples = len(audio)
    total_seconds = total_samples / SAMPLE_RATE
    lock = threading.Lock()
    state = {"percent": 0, "done": 0}
    transcribe_started = time.monotonic()

    def report(completed_samples: float, final: bool = False) -> None:
        with lock:
            percent = min(99, int(completed_samples * 100 / total_samples))
            if percent <= state["percent"] and not final:
                return
            state["percent"] = max(state["percent"], percent)
            done_seconds = completed_samples / SAMPLE_RATE
            details: dict[str, object] = {
                "completed_audio_seconds": round(done_seconds, 3),
                "total_audio_seconds": round(total_seconds, 3),
            }
            elapsed = time.monotonic() - transcribe_started
            if done_seconds > 0 and elapsed > 0:
                details["eta_seconds"] = int(elapsed * (total_seconds - done_seconds) / done_seconds)
            _emit_progress(
                emit,
                input_path,
                f"Transcribing ({_format_clock(done_seconds)} of {_format_clock(total_seconds)})",
                percent=state["percent"],
                **details,
            )

    if backend.seconds_per_audio_second is None:
        _emit_progress(emit, input_path, f"Transcribing ({_format_clock(0)} of {_format_clock(total_seconds)})")
    else:
        report(0, final=True)

    subtitles: list[Subtitle] = []
    completed_samples = 0
    batch_size = max(1, backend.batch_size)
    index = 0
    while index < len(chunks):
        batch = chunks[index : index + batch_size]
        batch_samples = sum(len(chunk) for _offset, chunk in batch)
        speed = backend.seconds_per_audio_second
        expected = speed * batch_samples / SAMPLE_RATE if speed else None
        base = completed_samples
        with _ProgressTicker(lambda share: report(base + share * batch_samples), expected):
            results = backend.transcribe_batch([chunk for _offset, chunk in batch], language=language)
        for (offset, chunk), result in zip(batch, results):
            if result.alignment_items and caption_style == "natural":
                subtitles.extend(
                    build_natural_captions(
                        result.alignment_items,
                        transcript_text=result.text,
                        offset_seconds=offset,
                        script=script,
                    )
                )
            elif result.text.strip():
                subtitles.extend(_fallback_caption(result.text, offset, offset + len(chunk) / SAMPLE_RATE, script))
        completed_samples += batch_samples
        index += len(batch)
        report(completed_samples)
        # A smaller batch after running short of GPU memory applies from here.
        batch_size = max(1, backend.batch_size)

    if not subtitles:
        raise RuntimeError("No speech text was detected.")

    _emit_progress(emit, input_path, "Saving subtitles", percent=100)
    write_srt(output_path, subtitles)
    _emit_progress(emit, input_path, "Done", percent=100)
    return output_path, time.perf_counter() - started


def _format_clock(seconds: float) -> str:
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def transcript_to_subtitles_for_tests(items: list[tuple[str, float, float]], offset: float = 0.0) -> list[Subtitle]:
    align = [SimpleAlignmentItem(text=t, start_time=s, end_time=e) for t, s, e in items]
    return build_natural_captions(align, offset_seconds=offset, script="preserve")
