"""FastAPI backend for personal, privacy-first vocal isolation using Demucs."""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import wave
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Literal, Optional

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("vocal_extractor")

BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"
JOBS_ROOT = Path(tempfile.gettempdir()) / "vocal_extractor_jobs"

ALLOWED_EXTENSIONS = {".mp3", ".wav", ".m4a", ".flac", ".ogg"}
ALLOWED_FORMATS = {"mp3", "wav"}
MAX_UPLOAD_BYTES = 150 * 1024 * 1024  # 150 MB safety cap
JOB_TTL_SECONDS = 30 * 60  # Auto-clean after 30 minutes
CLEANUP_INTERVAL_SECONDS = 60

MEDIA_TYPES = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
}


@dataclass
class JobState:
    job_id: str
    original_filename: str
    safe_stem: str
    output_format: Literal["mp3", "wav"]
    trim_silence: bool
    job_dir: Path
    original_path: Path
    vocals_path: Optional[Path] = None
    status: str = "queued"
    stage: str = "Queued for processing"
    progress: int = 0
    duration_seconds: Optional[float] = None
    vocals_duration_seconds: Optional[float] = None
    device: str = "cpu"
    error: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    completed_at: Optional[float] = None
    cleaned: bool = False


_jobs: Dict[str, JobState] = {}
_jobs_lock = threading.Lock()
# Single worker ensures Demucs jobs don't contend for RAM/VRAM on personal hardware.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="demucs-worker")


def get_device_info() -> tuple[str, str, bool]:
    """Detect whether CUDA is available for PyTorch/Demucs."""
    if importlib.util.find_spec("torch") is None:
        return "cpu", "CPU (PyTorch not installed)", False
    try:
        import torch  # noqa: PLC0415

        if torch.cuda.is_available():
            gpu_name = torch.cuda.get_device_name(0)
            return "cuda", gpu_name, True
        return "cpu", "CPU", False
    except Exception as exc:  # pragma: no cover - defensive fallback
        logger.warning("CUDA probe failed, falling back to CPU: %s", exc)
        return "cpu", "CPU", False


def is_ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


def is_ffprobe_available() -> bool:
    return shutil.which("ffprobe") is not None


def is_demucs_available() -> bool:
    return importlib.util.find_spec("demucs") is not None


def sanitize_stem(filename: str) -> str:
    stem = Path(filename).stem
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")
    return cleaned[:64] or "track"


def _delete_job_dir(job_id: str) -> None:
    """Remove a job's temporary files from disk and mark it cleaned."""
    job_dir: Optional[Path] = None
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is not None:
            job_dir = job.job_dir
            job.cleaned = True
            job.vocals_path = None
    if job_dir and job_dir.exists():
        shutil.rmtree(job_dir, ignore_errors=True)
        logger.info("Cleaned temporary files for job %s", job_id)


def _sweep_expired_jobs() -> None:
    now = time.time()
    expired_ids: list[str] = []
    with _jobs_lock:
        for job_id, job in list(_jobs.items()):
            age = now - job.created_at
            is_active = job.status in {"queued", "preparing", "separating", "encoding"}
            if not is_active and age >= JOB_TTL_SECONDS:
                expired_ids.append(job_id)
            elif is_active and age >= JOB_TTL_SECONDS * 2:
                expired_ids.append(job_id)

    for job_id in expired_ids:
        _delete_job_dir(job_id)
        with _jobs_lock:
            _jobs.pop(job_id, None)

    # Also sweep orphaned folders left over from previous runs.
    if JOBS_ROOT.exists():
        for entry in JOBS_ROOT.iterdir():
            if not entry.is_dir():
                continue
            try:
                mtime = entry.stat().st_mtime
                if (now - mtime) >= JOB_TTL_SECONDS:
                    with _jobs_lock:
                        known = entry.name in _jobs
                    if not known:
                        shutil.rmtree(entry, ignore_errors=True)
                        logger.info("Swept orphaned temp folder %s", entry.name)
            except OSError:
                continue


async def _cleanup_loop() -> None:
    while True:
        try:
            await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
            _sweep_expired_jobs()
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("Cleanup sweeper error: %s", exc)


@asynccontextmanager
async def lifespan(_: FastAPI):
    JOBS_ROOT.mkdir(parents=True, exist_ok=True)
    _sweep_expired_jobs()
    cleanup_task = asyncio.create_task(_cleanup_loop())
    device, device_name, cuda_available = get_device_info()
    logger.info(
        "Vocal Extractor ready | device=%s (%s) | cuda=%s | ffmpeg=%s | demucs=%s",
        device,
        device_name,
        cuda_available,
        is_ffmpeg_available(),
        is_demucs_available(),
    )
    try:
        yield
    finally:
        cleanup_task.cancel()
        try:
            await cleanup_task
        except asyncio.CancelledError:
            pass
        _executor.shutdown(wait=False, cancel_futures=True)


app = FastAPI(
    title="Vocal Extractor",
    description="Personal mobile-first vocal isolation powered by Demucs and FFmpeg.",
    version="1.0.0",
    lifespan=lifespan,
)

# Permissive CORS lets a locally installed PWA talk to a remote Google Colab HTTPS tunnel.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


def _update_job(job_id: str, **kwargs) -> None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        for key, value in kwargs.items():
            setattr(job, key, value)


def _probe_duration(audio_path: Path) -> Optional[float]:
    if not is_ffprobe_available():
        return None
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(audio_path),
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return round(float(proc.stdout.strip()), 2)
    except Exception:
        return None
    return None


def _run_subprocess_checked(cmd: list[str], error_prefix: str) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        tail = detail.splitlines()[-1] if detail else f"exit code {proc.returncode}"
        raise RuntimeError(f"{error_prefix}: {tail}")


def _run_demucs_with_progress(
    job_id: str, input_wav: Path, demucs_out: Path, device: str
) -> None:
    cmd = [
        sys.executable,
        "-m",
        "demucs",
        "--two-stems=vocals",
        "-n",
        "htdemucs",
        "-d",
        device,
        "-o",
        str(demucs_out),
        str(input_wav),
    ]
    logger.info("Job %s running: %s", job_id, " ".join(cmd))

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        universal_newlines=True,
    )

    last_lines: list[str] = []
    pct_pattern = re.compile(r"(\d{1,3})%\|")

    if proc.stderr is not None:
        buffer = ""
        while True:
            chunk = proc.stderr.read(64)
            if not chunk:
                break
            buffer += chunk
            parts = re.split(r"[\r\n]+", buffer)
            buffer = parts.pop() if parts else ""
            for line in parts:
                stripped = line.strip()
                if not stripped:
                    continue
                last_lines.append(stripped)
                if len(last_lines) > 15:
                    last_lines.pop(0)
                match = pct_pattern.search(stripped)
                if match:
                    raw_pct = max(0, min(100, int(match.group(1))))
                    # Map Demucs 0-100% into overall 18-88% range
                    mapped = 18 + int(raw_pct * 0.70)
                    _update_job(
                        job_id,
                        progress=mapped,
                        stage=f"Isolating vocals with htdemucs ({raw_pct}%)",
                    )

    stdout_rest = proc.stdout.read() if proc.stdout else ""
    returncode = proc.wait()
    if returncode != 0:
        err_text = " | ".join(last_lines[-3:]) if last_lines else stdout_rest.strip()
        raise RuntimeError(
            f"Demucs separation failed: {err_text or f'exit code {returncode}'}"
        )


def _fade_edges(chunk, fade_in: bool = False, fade_out: bool = False, fade_samples: int = 0):
    import numpy as np  # noqa: PLC0415

    if fade_samples <= 0 or chunk.shape[0] == 0:
        return chunk
    out = chunk.astype(np.float32, copy=True)
    if fade_in:
        n = min(fade_samples, out.shape[0])
        out[:n] *= np.linspace(0.0, 1.0, n, dtype=np.float32)[:, None]
    if fade_out:
        n = min(fade_samples, out.shape[0])
        out[-n:] *= np.linspace(1.0, 0.0, n, dtype=np.float32)[:, None]
    return np.clip(np.rint(out), -32768, 32767).astype(np.int16)


def _remove_vocal_rumble(wav_path: Path) -> None:
    """Apply a steep 100 Hz high-pass filter to remove kick/bass thudding from isolated vocals."""
    cleaned_wav = wav_path.with_suffix(".cleaned.wav")
    _run_subprocess_checked(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(wav_path),
            "-af",
            "highpass=f=100,highpass=f=100",
            "-c:a",
            "pcm_s16le",
            str(cleaned_wav),
        ],
        "Vocal rumble cleanup failed",
    )
    cleaned_wav.replace(wav_path)


def _compress_long_silences(
    wav_path: Path, max_silence_sec: float = 1.0, threshold_db: float = -36.0
) -> tuple[float, float]:
    """Mute faint non-vocal bleed and shorten gaps longer than max_silence_sec down to max_silence_sec."""
    import numpy as np  # noqa: PLC0415

    with wave.open(str(wav_path), "rb") as wf:
        n_channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sample_rate = wf.getframerate()
        n_frames_total = wf.getnframes()
        raw_bytes = wf.readframes(n_frames_total)

    if sampwidth != 2 or n_frames_total == 0 or sample_rate <= 0:
        dur = round(n_frames_total / sample_rate, 2) if sample_rate > 0 else 0.0
        return dur, dur

    samples = np.frombuffer(raw_bytes, dtype=np.int16).reshape(-1, n_channels)
    total_samples = samples.shape[0]
    orig_dur = total_samples / sample_rate

    win_size = max(1, int(sample_rate * 0.05))  # 50ms analysis frames
    pad_len = (-total_samples) % win_size
    norm = samples.astype(np.float32) / 32768.0
    if pad_len:
        norm = np.pad(norm, ((0, pad_len), (0, 0)), mode="constant")

    frames = norm.reshape(-1, win_size, n_channels)
    mono_frames = frames.mean(axis=2)

    # Measure energy in the core vocal band (200 Hz - 5000 Hz) so low thuds don't count as vocals.
    hann = np.hanning(win_size).astype(np.float32)
    win_energy = float(np.sum(hann * hann)) or 1.0
    freqs = np.fft.rfftfreq(win_size, d=1.0 / sample_rate)
    vocal_mask = (freqs >= 200.0) & (freqs <= 5000.0)
    if np.any(vocal_mask):
        spectrum = np.fft.rfft(mono_frames * hann[None, :], axis=1)
        band_power = 2.0 * np.sum(np.abs(spectrum[:, vocal_mask]) ** 2, axis=1) / (win_size * win_energy)
        vocal_rms = np.sqrt(np.maximum(band_power, 0.0))
    else:
        vocal_rms = np.sqrt(np.mean(mono_frames * mono_frames, axis=1))

    silence_thresh = 10.0 ** (threshold_db / 20.0)
    bleed_thresh = 10.0 ** (-26.0 / 20.0)
    is_silent = vocal_rms < silence_thresh

    # Suppress isolated <250ms faint bleed/thud blips inside silent passages.
    n_win = len(is_silent)
    idx = 0
    while idx < n_win:
        if not is_silent[idx]:
            end = idx
            while end < n_win and not is_silent[end]:
                end += 1
            if (end - idx) < 5 and float(vocal_rms[idx:end].max()) < bleed_thresh:
                is_silent[idx:end] = True
            idx = end
        else:
            idx += 1

    # Extract contiguous silent runs in sample coordinates.
    silent_runs: list[tuple[int, int]] = []
    idx = 0
    while idx < n_win:
        if is_silent[idx]:
            end = idx
            while end < n_win and is_silent[end]:
                end += 1
            s_idx = idx * win_size
            e_idx = min(total_samples, end * win_size)
            if e_idx > s_idx:
                silent_runs.append((s_idx, e_idx))
            idx = end
        else:
            idx += 1

    max_sil_samples = max(1, int(max_silence_sec * sample_rate))
    edge_samples = min(int(0.25 * sample_rate), max_sil_samples // 4)
    fade_samples = min(int(0.05 * sample_rate), max(1, edge_samples // 2))
    short_gate_min = int(0.35 * sample_rate)
    short_edge = int(0.10 * sample_rate)

    out_chunks: list[np.ndarray] = []
    cursor = 0
    modified_any = False

    for s_idx, e_idx in silent_runs:
        if s_idx > cursor:
            out_chunks.append(samples[cursor:s_idx])

        gap_len = e_idx - s_idx
        if gap_len <= max_sil_samples:
            if gap_len >= short_gate_min:
                # Mute residual thuds/hum inside 0.35s-1.0s pauses without changing timing.
                modified_any = True
                if s_idx == 0:
                    out_chunks.append(np.zeros((gap_len, n_channels), dtype=np.int16))
                elif e_idx == total_samples:
                    tail = _fade_edges(
                        samples[s_idx : s_idx + short_edge],
                        fade_out=True,
                        fade_samples=short_edge,
                    )
                    out_chunks.append(tail)
                    out_chunks.append(np.zeros((gap_len - short_edge, n_channels), dtype=np.int16))
                else:
                    mid_zeros = gap_len - (2 * short_edge)
                    head = _fade_edges(
                        samples[s_idx : s_idx + short_edge],
                        fade_out=True,
                        fade_samples=min(fade_samples, short_edge),
                    )
                    tail = _fade_edges(
                        samples[e_idx - short_edge : e_idx],
                        fade_in=True,
                        fade_samples=min(fade_samples, short_edge),
                    )
                    out_chunks.append(head)
                    if mid_zeros > 0:
                        out_chunks.append(np.zeros((mid_zeros, n_channels), dtype=np.int16))
                    out_chunks.append(tail)
            else:
                out_chunks.append(samples[s_idx:e_idx])
        else:
            modified_any = True
            if s_idx == 0 and e_idx == total_samples:
                # Entire track had no vocals above threshold; keep 1s of clean silence.
                out_chunks.append(np.zeros((max_sil_samples, n_channels), dtype=np.int16))
            elif s_idx == 0:
                # Leading instrumental intro: keep 1s clean silence before first vocal.
                out_chunks.append(np.zeros((max_sil_samples, n_channels), dtype=np.int16))
            elif e_idx == total_samples:
                # Trailing instrumental outro: fade out cleanly into 1s max silence.
                tail = _fade_edges(
                    samples[s_idx : s_idx + edge_samples],
                    fade_out=True,
                    fade_samples=edge_samples,
                )
                out_chunks.append(tail)
                out_chunks.append(np.zeros((max_sil_samples - edge_samples, n_channels), dtype=np.int16))
            else:
                # Mid-song instrumental break: 0.25s tail + 0.5s clean silence + 0.25s pre-roll = 1.0s.
                head = _fade_edges(
                    samples[s_idx : s_idx + edge_samples],
                    fade_out=True,
                    fade_samples=edge_samples,
                )
                mid_sil = max(0, max_sil_samples - (2 * edge_samples))
                tail = _fade_edges(
                    samples[e_idx - edge_samples : e_idx],
                    fade_in=True,
                    fade_samples=edge_samples,
                )
                out_chunks.append(head)
                if mid_sil > 0:
                    out_chunks.append(np.zeros((mid_sil, n_channels), dtype=np.int16))
                out_chunks.append(tail)

        cursor = e_idx

    if cursor < total_samples:
        out_chunks.append(samples[cursor:total_samples])

    if not modified_any:
        return round(orig_dur, 2), round(orig_dur, 2)

    combined = np.concatenate(out_chunks, axis=0) if out_chunks else np.zeros((0, n_channels), dtype=np.int16)
    tmp_wav = wav_path.with_suffix(".trimmed.wav")
    with wave.open(str(tmp_wav), "wb") as wf:
        wf.setnchannels(n_channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(combined.tobytes())
    tmp_wav.replace(wav_path)

    new_dur = combined.shape[0] / sample_rate
    return round(orig_dur, 2), round(new_dur, 2)


def _process_job(job_id: str) -> None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        original_path = job.original_path
        job_dir = job.job_dir
        output_format = job.output_format
        trim_silence = job.trim_silence
        safe_stem = job.safe_stem

    try:
        if not is_ffmpeg_available():
            raise RuntimeError(
                "FFmpeg is not installed or not on PATH. Install FFmpeg to decode and export audio."
            )
        if not is_demucs_available():
            raise RuntimeError(
                "Demucs is not installed on the server. Run: pip install -r backend/requirements.txt"
            )

        device, device_name, _ = get_device_info()
        _update_job(
            job_id,
            status="preparing",
            stage="Preparing audio with FFmpeg...",
            progress=8,
            device=device,
        )

        duration = _probe_duration(original_path)
        if duration is not None:
            _update_job(job_id, duration_seconds=duration)

        # Normalize to 44.1kHz stereo WAV so Demucs handles .m4a, .ogg, .flac, and .mp3 reliably.
        prepared_wav = job_dir / "prepared_input.wav"
        _run_subprocess_checked(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(original_path),
                "-vn",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(prepared_wav),
            ],
            "Audio decoding failed (file may be corrupted or unsupported)",
        )

        _update_job(
            job_id,
            status="separating",
            stage=f"Loading htdemucs on {device_name}...",
            progress=16,
        )

        demucs_out = job_dir / "demucs_out"
        demucs_out.mkdir(parents=True, exist_ok=True)
        _run_demucs_with_progress(job_id, prepared_wav, demucs_out, device)

        expected_vocals = demucs_out / "htdemucs" / prepared_wav.stem / "vocals.wav"
        if not expected_vocals.exists():
            matches = list(demucs_out.rglob("vocals.wav"))
            if not matches:
                raise RuntimeError("Demucs finished without producing vocals.wav")
            expected_vocals = matches[0]

        vocals_duration: Optional[float] = None
        if trim_silence:
            _update_job(
                job_id,
                status="encoding",
                stage="Removing thudding noise & trimming blank gaps (>1s → 1s)...",
                progress=89,
            )
            _remove_vocal_rumble(expected_vocals)
            orig_d, trimmed_d = _compress_long_silences(expected_vocals, max_silence_sec=1.0)
            vocals_duration = trimmed_d
            logger.info(
                "Job %s noise clean + silence trim: %.2fs -> %.2fs", job_id, orig_d, trimmed_d
            )

        _update_job(
            job_id,
            status="encoding",
            stage=f"Encoding isolated vocals as .{output_format}...",
            progress=92,
        )

        final_vocals = job_dir / f"{safe_stem}_vocals.{output_format}"
        if output_format == "mp3":
            _run_subprocess_checked(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(expected_vocals),
                    "-codec:a",
                    "libmp3lame",
                    "-b:a",
                    "256k",
                    str(final_vocals),
                ],
                "MP3 encoding failed",
            )
        else:
            shutil.move(str(expected_vocals), str(final_vocals))

        # Clean up intermediate WAV and Demucs workspace right away to save disk space.
        prepared_wav.unlink(missing_ok=True)
        shutil.rmtree(demucs_out, ignore_errors=True)

        if vocals_duration is None:
            vocals_duration = _probe_duration(final_vocals)

        _update_job(
            job_id,
            status="completed",
            stage="Vocals isolated and ready",
            progress=100,
            vocals_path=final_vocals,
            vocals_duration_seconds=vocals_duration,
            completed_at=time.time(),
        )
        logger.info("Job %s completed successfully (%s)", job_id, final_vocals.name)

    except Exception as exc:
        logger.exception("Job %s failed: %s", job_id, exc)
        _update_job(
            job_id,
            status="failed",
            stage="Separation failed",
            error=str(exc),
            completed_at=time.time(),
        )


def _get_job_or_404(job_id: str) -> JobState:
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise HTTPException(status_code=400, detail="Invalid job identifier.")
    with _jobs_lock:
        job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail="Job expired or not found. Temporary files are cleared after download or 30 minutes.",
        )
    return job


@app.get("/api/health")
async def health_check():
    device, device_name, cuda_available = get_device_info()
    ffmpeg_ok = is_ffmpeg_available()
    demucs_ok = is_demucs_available()
    return {
        "status": "ok",
        "device": device,
        "device_name": device_name,
        "cuda_available": cuda_available,
        "ffmpeg_available": ffmpeg_ok,
        "demucs_available": demucs_ok,
        "ttl_minutes": JOB_TTL_SECONDS // 60,
    }


@app.post("/api/separate")
async def create_separation_job(
    file: UploadFile = File(...),
    output_format: str = Form("mp3"),
    trim_silence: bool = Form(True),
):
    if not is_ffmpeg_available():
        raise HTTPException(
            status_code=503,
            detail="FFmpeg is missing on the server. Please install FFmpeg and restart the backend.",
        )
    if not is_demucs_available():
        raise HTTPException(
            status_code=503,
            detail="Demucs is not installed on the server. Run pip install -r backend/requirements.txt.",
        )

    fmt = output_format.strip().lower().lstrip(".")
    if fmt not in ALLOWED_FORMATS:
        raise HTTPException(
            status_code=400,
            detail="Unsupported output format. Choose 'mp3' or 'wav'.",
        )

    raw_name = Path(file.filename or "audio.mp3").name
    ext = Path(raw_name).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '{ext or 'unknown'}'. Supported formats: .mp3, .wav, .m4a, .flac, .ogg",
        )

    job_id = uuid.uuid4().hex
    job_dir = JOBS_ROOT / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    original_path = job_dir / f"original{ext}"

    bytes_written = 0
    try:
        with original_path.open("wb") as out_fp:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                bytes_written += len(chunk)
                if bytes_written > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB upload limit.",
                    )
                out_fp.write(chunk)
    except HTTPException:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=f"Failed to save upload: {exc}") from exc
    finally:
        await file.close()

    if bytes_written == 0:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    device, _, _ = get_device_info()
    job = JobState(
        job_id=job_id,
        original_filename=raw_name,
        safe_stem=sanitize_stem(raw_name),
        output_format=fmt,  # type: ignore[arg-type]
        trim_silence=trim_silence,
        job_dir=job_dir,
        original_path=original_path,
        device=device,
    )
    with _jobs_lock:
        _jobs[job_id] = job

    _executor.submit(_process_job, job_id)
    return JSONResponse(
        status_code=202,
        content={
            "job_id": job_id,
            "status": job.status,
            "stage": job.stage,
            "device": device,
        },
    )


@app.get("/api/jobs/{job_id}")
async def get_job_status(job_id: str):
    job = _get_job_or_404(job_id)
    return {
        "job_id": job.job_id,
        "original_filename": job.original_filename,
        "output_format": job.output_format,
        "trim_silence": job.trim_silence,
        "status": job.status,
        "stage": job.stage,
        "progress": job.progress,
        "duration_seconds": job.duration_seconds,
        "vocals_duration_seconds": job.vocals_duration_seconds,
        "device": job.device,
        "error": job.error,
        "cleaned": job.cleaned,
    }


@app.get("/api/jobs/{job_id}/audio/{track}")
async def stream_job_audio(job_id: str, track: Literal["vocals", "original"]):
    job = _get_job_or_404(job_id)
    if job.cleaned:
        raise HTTPException(
            status_code=410,
            detail="Temporary files for this track were already cleaned after download.",
        )

    if track == "vocals":
        if job.status != "completed" or job.vocals_path is None or not job.vocals_path.exists():
            raise HTTPException(status_code=404, detail="Isolated vocals are not ready yet.")
        target = job.vocals_path
    else:
        if not job.original_path.exists():
            raise HTTPException(status_code=404, detail="Original audio file is no longer available.")
        target = job.original_path

    media_type = MEDIA_TYPES.get(target.suffix.lower(), "application/octet-stream")
    return FileResponse(path=target, media_type=media_type)


@app.get("/api/jobs/{job_id}/download")
async def download_vocals(job_id: str, background_tasks: BackgroundTasks):
    job = _get_job_or_404(job_id)
    if job.cleaned:
        raise HTTPException(
            status_code=410,
            detail="This file was already downloaded and cleaned from the server.",
        )
    if job.status != "completed" or job.vocals_path is None or not job.vocals_path.exists():
        raise HTTPException(status_code=404, detail="Isolated vocals are not ready for download.")

    target = job.vocals_path
    download_name = f"{job.safe_stem}_vocals.{job.output_format}"
    media_type = MEDIA_TYPES.get(target.suffix.lower(), "application/octet-stream")

    # Auto-clean temporary uploaded and separated files right after the download response completes.
    background_tasks.add_task(_delete_job_dir, job_id)
    return FileResponse(
        path=target,
        media_type=media_type,
        filename=download_name,
        background=background_tasks,
    )


if FRONTEND_DIR.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")

