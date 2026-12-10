"""Audio extraction and splitting (ffmpeg + the standard library)."""

import io
import shutil
import subprocess
import sys
import time
import wave
from array import array
from dataclasses import dataclass
from pathlib import Path

from .errors import Cancelled, PipelineError

SAMPLE_RATE = 16_000
BYTES_PER_SAMPLE = 2
# 60 s of 16 kHz mono PCM is ~1.9 MB, safely under gRPC's usual 4 MB limit.
MAX_CHUNK_SECONDS = 60
# How far back from the limit to look for a pause to cut at.
SEARCH_SECONDS = 10
WINDOW_SECONDS = 0.1
MAX_DURATION_SECONDS = 5 * 60 * 60

# Only real media containers: stops a disguised playlist from making
# ffmpeg read other files or URLs.
FORMATS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,wav,mp3,aac,flac,ogg"


@dataclass(frozen=True)
class Chunk:
    start_frame: int
    end_frame: int

    @property
    def start(self) -> float:
        return self.start_frame / SAMPLE_RATE

    @property
    def end(self) -> float:
        return self.end_frame / SAMPLE_RATE


def extract_audio(source: Path, target: Path, cancel) -> None:
    """Convert any supported media file to 16 kHz mono 16-bit WAV."""
    if shutil.which("ffmpeg") is None:
        raise PipelineError("ffmpeg is not installed or not on your PATH.")

    command = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-protocol_whitelist", "file,pipe",
        "-format_whitelist", FORMATS,
        "-i", str(source),
        "-map", "0:a:0", "-vn",
        "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le",
        # One extra second so that "too long" can be detected below.
        "-t", str(MAX_DURATION_SECONDS + 1),
        str(target),
    ]
    log_path = target.with_suffix(".log")
    with open(log_path, "wb") as log:
        process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=log)
        try:
            while process.poll() is None:
                if cancel.is_set():
                    raise Cancelled()
                time.sleep(0.1)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

    if process.returncode != 0:
        message = log_path.read_text(errors="replace")
        print(f"ffmpeg failed:\n{message}", file=sys.stderr)
        if "matches no streams" in message:
            raise PipelineError("This file has no audio track.")
        raise PipelineError("Couldn't read this file. It may be damaged or not really audio/video.")


def read_pcm(path: Path) -> array:
    with wave.open(str(path), "rb") as wav:
        samples = array("h")
        samples.frombytes(wav.readframes(wav.getnframes()))
    if sys.byteorder == "big":
        samples.byteswap()
    if not samples:
        raise PipelineError("This file has no audio.")
    if len(samples) > MAX_DURATION_SECONDS * SAMPLE_RATE:
        raise PipelineError(f"Recordings longer than {MAX_DURATION_SECONDS // 3600} hours aren't supported.")
    return samples


def _quietest_cut(samples: array, low: int, high: int) -> int:
    """Middle of the quietest short window inside samples[low:high]."""
    window = int(WINDOW_SECONDS * SAMPLE_RATE)
    best_energy, best_cut = None, high
    # Scan backwards so that ties keep the longest chunk.
    for start in range(high - window, low - 1, -window):
        energy = sum(map(abs, samples[start:start + window]))
        if best_energy is None or energy < best_energy:
            best_energy, best_cut = energy, start + window // 2
    return best_cut


def split_on_pauses(samples: array) -> list[Chunk]:
    """Cut into chunks of at most MAX_CHUNK_SECONDS, preferring pauses
    so that words are not sliced in half."""
    limit = MAX_CHUNK_SECONDS * SAMPLE_RATE
    search = SEARCH_SECONDS * SAMPLE_RATE
    chunks, start = [], 0
    while len(samples) - start > limit:
        cut = _quietest_cut(samples, start + limit - search, start + limit)
        chunks.append(Chunk(start, cut))
        start = cut
    chunks.append(Chunk(start, len(samples)))
    return chunks


def wav_bytes(samples: array, chunk: Chunk) -> bytes:
    piece = samples[chunk.start_frame:chunk.end_frame]
    if sys.byteorder == "big":
        piece.byteswap()
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(BYTES_PER_SAMPLE)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(piece.tobytes())
    return buffer.getvalue()


def waveform(samples: array, bars: int = 120) -> list[float]:
    """Loudness per bar, scaled to 0..1, for drawing in the browser."""
    bars = min(bars, len(samples))
    levels = []
    for i in range(bars):
        piece = samples[i * len(samples) // bars:(i + 1) * len(samples) // bars]
        # Every 8th sample is plenty for a picture and 8x faster.
        sparse = piece[::8]
        levels.append(sum(map(abs, sparse)) / len(sparse))
    peak = max(levels) or 1
    return [round(level / peak, 3) for level in levels]
