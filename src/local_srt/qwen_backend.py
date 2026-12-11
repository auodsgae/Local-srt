from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np

from .config import (
    ASR_MODELS,
    DEFAULT_ALIGNER_MODEL,
    GPU_BATCH_SIZE,
    MAX_NEW_TOKENS,
    SAMPLE_RATE,
    model_cache_dir,
)

ProgressCallback = Callable[[dict], None]

DOWNLOAD_MARKER = ".localsrt-complete"


class BackendError(RuntimeError):
    pass


@dataclass(frozen=True)
class TranscriptionChunk:
    language: str
    text: str
    alignment_items: list


def _select_torch_dtype(torch, device: str):
    if device == "cpu":
        return torch.float32
    major, _minor = torch.cuda.get_device_capability(0)
    return torch.bfloat16 if major >= 8 else torch.float16


def assert_runtime_ready(device: str) -> str:
    try:
        import torch
    except Exception as exc:
        raise BackendError("PyTorch is not installed. Run the Local SRT installer again.") from exc
    if device == "cpu":
        return "CPU"
    if device != "cuda":
        raise BackendError(f"Unsupported device: {device}")
    if not torch.cuda.is_available():
        raise BackendError("CUDA is unavailable. This needs an NVIDIA GPU, a current driver and the GPU runtime.")
    return torch.cuda.get_device_name(0)


def resolve_device(requested: str, emit: ProgressCallback) -> str:
    """Return the device to use, falling back to the CPU when CUDA cannot run."""
    if requested != "cuda":
        assert_runtime_ready(requested)
        return requested
    try:
        assert_runtime_ready("cuda")
        return "cuda"
    except BackendError as exc:
        assert_runtime_ready("cpu")
        emit(
            {
                "type": "device",
                "device": "cpu",
                "message": f"The NVIDIA GPU is not available, so the CPU is used instead. {exc}",
            }
        )
        return "cpu"


def _configure_hf_environment(cache_dir: Path) -> None:
    os.environ.setdefault("HF_HOME", str(cache_dir / "huggingface"))
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")


def _repo_cache_dir(cache_dir: Path, repo_id: str) -> Path:
    return cache_dir / ("models--" + repo_id.replace("/", "--"))


def _downloaded_bytes(repo_dir: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(repo_dir / "blobs"):
        for name in files:
            try:
                total += os.stat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def _format_gb(size: float) -> str:
    return f"{size / 1_000_000_000:.1f} GB"


def ensure_model(repo_id: str, cache_dir: Path, label: str, emit: ProgressCallback) -> str:
    """Download a model once, reporting progress, and return its local folder.

    Loading from the local folder afterwards skips the network checks that
    loading by repository name makes on every start. If anything goes wrong
    the repository name is returned, which is how models were loaded before.
    """
    from huggingface_hub import snapshot_download

    repo_dir = _repo_cache_dir(cache_dir, repo_id)
    if (repo_dir / DOWNLOAD_MARKER).is_file():
        try:
            return snapshot_download(repo_id, cache_dir=str(cache_dir), local_files_only=True)
        except Exception:
            pass

    total: int | None = None
    try:
        from huggingface_hub import HfApi

        info = HfApi().model_info(repo_id, files_metadata=True)
        total = sum(sibling.size or 0 for sibling in info.siblings or []) or None
    except Exception:
        total = None

    result: dict[str, object] = {}

    def download() -> None:
        try:
            result["path"] = snapshot_download(repo_id, cache_dir=str(cache_dir))
        except BaseException as exc:  # noqa: BLE001 - re-raised below in the caller
            result["error"] = exc

    thread = threading.Thread(target=download, name=f"download {repo_id}", daemon=True)
    started = time.monotonic()
    initial = _downloaded_bytes(repo_dir)
    thread.start()
    while thread.is_alive():
        thread.join(0.5)
        if not thread.is_alive():
            break
        done = _downloaded_bytes(repo_dir)
        if done <= initial:
            continue
        event: dict[str, object] = {"type": "progress", "phase": "download"}
        if total:
            elapsed = time.monotonic() - started
            rate = (done - initial) / elapsed if elapsed > 0 else 0
            event.update(
                mode="determinate",
                percent=min(99, int(done * 100 / total)),
                stage=f"Downloading {label} ({_format_gb(done)} of {_format_gb(total)}, first use only)",
            )
            if rate > 0:
                event["eta_seconds"] = int(max(0, total - done) / rate)
        else:
            event.update(mode="indeterminate", stage=f"Downloading {label} ({_format_gb(done)}, first use only)")
        emit(event)

    if "error" in result:
        # Offline, but a copy loaded the old way may still be in the cache.
        return repo_id
    try:
        (repo_dir / DOWNLOAD_MARKER).touch()
    except OSError:
        pass
    return str(result["path"])


def _is_out_of_memory(torch, exc: BaseException) -> bool:
    oom = getattr(torch.cuda, "OutOfMemoryError", None)
    return (oom is not None and isinstance(exc, oom)) or "out of memory" in str(exc).lower()


class QwenBackend:
    def __init__(
        self,
        *,
        model_size: str = "1.7b",
        device: str = "cuda",
        cache_dir: Path | None = None,
        progress: ProgressCallback | None = None,
    ) -> None:
        self.model_size = model_size
        self.requested_device = device
        self.device = device
        self.cache_dir = cache_dir or model_cache_dir()
        self.progress = progress or (lambda _event: None)
        self.batch_size = 1
        # Seconds of processing per second of audio, learned while working. Used
        # to move the progress bar while a long piece of audio is in progress.
        self.seconds_per_audio_second: float | None = None
        self._model = None
        self._torch = None

    def _emit(self, event: dict) -> None:
        self.progress(event)

    def matches(self, model_size: str, device: str) -> bool:
        return self.model_size == model_size and self.requested_device == device

    def load(self) -> None:
        if self._model is not None:
            return
        if self.model_size not in ASR_MODELS:
            raise BackendError(f"Unsupported model size: {self.model_size}")

        self.device = resolve_device(self.requested_device, self._emit)
        if self.device == "cuda":
            self._emit({"type": "status", "message": f"Using NVIDIA GPU: {assert_runtime_ready('cuda')}"})
        else:
            self._emit({"type": "status", "message": "Using CPU. This can be much slower than GPU mode."})
        _configure_hf_environment(self.cache_dir)

        asr_source = ensure_model(ASR_MODELS[self.model_size], self.cache_dir, "the speech model", self._emit)
        aligner_source = ensure_model(DEFAULT_ALIGNER_MODEL, self.cache_dir, "the timing model", self._emit)

        try:
            import torch
            from qwen_asr import Qwen3ASRModel
        except Exception as exc:
            raise BackendError("qwen-asr could not be imported. Run the Local SRT installer again.") from exc

        self._emit({"type": "progress", "phase": "load", "mode": "indeterminate", "stage": "Loading the speech models"})
        dtype = _select_torch_dtype(torch, self.device)
        device_map = "cuda:0" if self.device == "cuda" else "cpu"
        self.batch_size = GPU_BATCH_SIZE if self.device == "cuda" else 1
        self._torch = torch
        self._model = Qwen3ASRModel.from_pretrained(
            asr_source,
            dtype=dtype,
            device_map=device_map,
            cache_dir=str(self.cache_dir),
            forced_aligner=aligner_source,
            forced_aligner_kwargs={
                "dtype": dtype,
                "device_map": device_map,
                "cache_dir": str(self.cache_dir),
            },
            max_inference_batch_size=self.batch_size,
            max_new_tokens=MAX_NEW_TOKENS,
        )

    def transcribe_chunk(self, audio: np.ndarray, *, language: str | None = None) -> TranscriptionChunk:
        return self.transcribe_batch([audio], language=language)[0]

    def transcribe_batch(self, audios: list[np.ndarray], *, language: str | None = None) -> list[TranscriptionChunk]:
        self.load()
        assert self._model is not None
        started = time.perf_counter()
        results = self._transcribe_with_memory_fallback(audios, language)
        elapsed = time.perf_counter() - started
        audio_seconds = sum(len(audio) for audio in audios) / SAMPLE_RATE
        if audio_seconds > 0:
            measured = elapsed / audio_seconds
            previous = self.seconds_per_audio_second
            self.seconds_per_audio_second = measured if previous is None else 0.5 * previous + 0.5 * measured
        return results

    def _transcribe_with_memory_fallback(self, audios: list[np.ndarray], language: str | None) -> list[TranscriptionChunk]:
        assert self._model is not None
        try:
            raw = self._model.transcribe(
                audio=[(audio, SAMPLE_RATE) for audio in audios],
                language=None if language in (None, "auto") else language,
                return_time_stamps=True,
            )
        except Exception as exc:
            torch = self._torch
            if torch is None or self.device != "cuda" or len(audios) == 1 or not _is_out_of_memory(torch, exc):
                raise
            torch.cuda.empty_cache()
            self.batch_size = max(1, len(audios) // 2)
            self._model.max_inference_batch_size = self.batch_size
            self._emit({"type": "status", "message": f"GPU memory is short, so {self.batch_size} piece(s) are transcribed at a time."})
            half = len(audios) // 2
            return self._transcribe_with_memory_fallback(audios[:half], language) + self._transcribe_with_memory_fallback(
                audios[half:], language
            )
        return [_to_chunk(result) for result in raw]


def _to_chunk(result) -> TranscriptionChunk:
    alignment = []
    timestamps = getattr(result, "time_stamps", None)
    if timestamps is not None:
        alignment = list(getattr(timestamps, "items", timestamps) or [])
    return TranscriptionChunk(
        language=str(getattr(result, "language", "") or ""),
        text=str(getattr(result, "text", "") or ""),
        alignment_items=alignment,
    )
