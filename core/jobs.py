"""Background jobs: each upload is processed on a worker thread and the
browser polls for its progress. State lives in memory (single process)."""

import atexit
import queue
import shutil
import tempfile
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import audio
from .errors import Cancelled, PipelineError
from .speech import ChunkFailed

ACTIVE = ("queued", "extracting", "transcribing", "summarizing")
MAX_ACTIVE = 5
KEEP_SECONDS = 6 * 60 * 60


@dataclass
class Job:
    filename: str
    language: str
    folder: Path
    source: Path
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: str = "queued"
    duration: float = 0.0
    waveform: list = field(default_factory=list)
    done_chunks: int = 0
    total_chunks: int = 0
    segments: list = field(default_factory=list)
    summary: dict | None = None
    summary_error: str | None = None
    error: str | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    updated: float = field(default_factory=time.monotonic)


class Busy(Exception):
    pass


class JobManager:
    def __init__(self, make_transcriber, make_summarizer, workers: int = 2):
        self._make_transcriber = make_transcriber
        self._make_summarizer = make_summarizer
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._queue: queue.Queue = queue.Queue()
        self._root = Path(tempfile.mkdtemp(prefix="lecture-notes-"))
        atexit.register(shutil.rmtree, self._root, ignore_errors=True)
        for _ in range(workers):
            threading.Thread(target=self._work, daemon=True).start()

    # -- called from request threads -------------------------------------

    def create(self, upload, filename: str, suffix: str, language: str) -> str:
        with self._lock:
            self._forget_old()
            self._check_capacity()
        folder = Path(tempfile.mkdtemp(dir=self._root))
        # The stored name is ours; the user's name is only ever displayed.
        source = folder / f"source{suffix}"
        try:
            upload.save(source)
            if source.stat().st_size == 0:
                raise PipelineError("That file is empty.")
            job = Job(filename=filename, language=language, folder=folder, source=source)
            with self._lock:
                self._check_capacity()
                self._jobs[job.id] = job
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        self._queue.put((job, self._process))
        return job.id

    def snapshot(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            return {
                "id": job.id,
                "filename": job.filename,
                "language": job.language,
                "status": job.status,
                "duration": job.duration,
                "waveform": job.waveform,
                "done_chunks": job.done_chunks,
                "total_chunks": job.total_chunks,
                "segments": list(job.segments),
                "summary": job.summary,
                "summary_error": job.summary_error,
                "error": job.error,
            }

    def delete(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.pop(job_id, None)
        if job is None:
            return False
        job.cancel.set()  # the worker removes the files
        return True

    def retry_summary(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != "done" or not job.summary_error:
                return False
            self._check_capacity()
            job.status, job.summary_error = "summarizing", None
        self._queue.put((job, self._summarize))
        return True

    # -- internals -------------------------------------------------------

    def _check_capacity(self) -> None:
        if sum(job.status in ACTIVE for job in self._jobs.values()) >= MAX_ACTIVE:
            raise Busy()

    def _forget_old(self) -> None:
        cutoff = time.monotonic() - KEEP_SECONDS
        for job_id, job in list(self._jobs.items()):
            if job.status not in ACTIVE and job.updated < cutoff:
                del self._jobs[job_id]

    def _update(self, job: Job, **changes) -> None:
        with self._lock:
            for name, value in changes.items():
                setattr(job, name, value)
            job.updated = time.monotonic()

    def _work(self) -> None:
        while True:
            job, step = self._queue.get()
            try:
                if job.cancel.is_set():
                    raise Cancelled()
                step(job)
            except Cancelled:
                self._update(job, status="cancelled")
            except PipelineError as error:
                self._update(job, status="failed", error=str(error))
            except Exception:
                traceback.print_exc()
                self._update(job, status="failed",
                             error="Something unexpected went wrong. The terminal has details.")
            finally:
                shutil.rmtree(job.folder, ignore_errors=True)

    def _process(self, job: Job) -> None:
        self._update(job, status="extracting")
        wav_path = job.folder / "audio.wav"
        audio.extract_audio(job.source, wav_path, job.cancel)
        samples = audio.read_pcm(wav_path)
        chunks = audio.split_on_pauses(samples)
        self._update(
            job,
            status="transcribing",
            duration=len(samples) / audio.SAMPLE_RATE,
            waveform=audio.waveform(samples),
            total_chunks=len(chunks),
        )

        transcriber = self._make_transcriber(job.language)
        failures = 0
        try:
            for number, chunk in enumerate(chunks, 1):
                if job.cancel.is_set():
                    raise Cancelled()
                try:
                    text, failed = transcriber.transcribe(audio.wav_bytes(samples, chunk), job.cancel), False
                except ChunkFailed:
                    text, failed = "", True
                    failures += 1
                    # Don't grind through a whole lecture when the service is down.
                    if failures == number and failures >= 2:
                        break
                if text or failed:
                    segment = {"start": chunk.start, "end": chunk.end, "text": text, "failed": failed}
                    with self._lock:
                        job.segments.append(segment)
                self._update(job, done_chunks=number)
        finally:
            transcriber.close()

        if not any(segment["text"] for segment in job.segments):
            if failures:
                raise PipelineError("Transcription failed. Check your connection and try again.")
            raise PipelineError("No speech was found. Check that you picked the right spoken language.")
        self._summarize(job)

    def _summarize(self, job: Job) -> None:
        self._update(job, status="summarizing")
        transcript = "\n".join(s["text"] for s in job.segments if s["text"])
        try:
            summary = self._make_summarizer().summarize(transcript, job.cancel)
        except PipelineError as error:
            # Keep the transcript; only the summary needs another try.
            self._update(job, status="done", summary_error=str(error))
            return
        except Cancelled:
            raise
        except Exception:
            traceback.print_exc()
            self._update(job, status="done", summary_error="The summary failed unexpectedly.")
            return
        self._update(job, status="done", summary=summary)
