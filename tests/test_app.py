import io
import math
import shutil
import subprocess
import sys
import threading
import time
from array import array
from pathlib import Path
from types import SimpleNamespace

import grpc
import ollama
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import create_app  # noqa: E402
from core import audio, speech, summary  # noqa: E402
from core.errors import Cancelled, PipelineError  # noqa: E402
from core.jobs import JobManager  # noqa: E402

HEADERS = {"X-Requested-With": "fetch"}
NOTES = ('{"title":"T","overview":"O","key_takeaways":["a"],'
         '"important_points":[{"topic":"x","details":"y"}],'
         '"actionable_advice":[],"final_summary":"F"}')


class NoWait(threading.Event):
    """Skips retry back-off in tests."""

    def wait(self, timeout=None):
        return self.is_set()


def tone(seconds, amplitude=8000):
    return array("h", (int(amplitude * math.sin(i / 5)) for i in range(int(seconds * audio.SAMPLE_RATE))))


# ---------- audio ----------

def test_split_cuts_at_the_pause_and_loses_nothing():
    samples = tone(55) + array("h", [0] * audio.SAMPLE_RATE) + tone(30)
    chunks = audio.split_on_pauses(samples)
    assert 55 <= chunks[0].end <= 56
    assert chunks[0].start_frame == 0 and chunks[-1].end_frame == len(samples)
    assert all(a.end_frame == b.start_frame for a, b in zip(chunks, chunks[1:]))


@pytest.mark.parametrize("seconds", [0.01, 59.9, 60, 60.001, 120, 301])
def test_split_respects_limit(seconds):
    samples = array("h", [0] * int(seconds * audio.SAMPLE_RATE))
    chunks = audio.split_on_pauses(samples)
    assert sum(c.end_frame - c.start_frame for c in chunks) == len(samples)
    assert all(0 < c.end_frame - c.start_frame <= 60 * audio.SAMPLE_RATE for c in chunks)


def test_waveform_handles_silence_and_tiny_input():
    assert audio.waveform(array("h", [0] * 1000)) == [0] * 120
    assert len(audio.waveform(array("h", [5, -5, 5]))) == 3


# ---------- ffmpeg ----------

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def make_media(path, *args):
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", *args, str(path)], check=True)
    return path


@needs_ffmpeg
@pytest.mark.parametrize("ext", ["mp4", "mov", "mkv", "webm", "avi", "mp3", "wav", "m4a", "aac", "flac", "ogg"])
def test_every_advertised_format_is_readable(tmp_path, ext):
    source = make_media(tmp_path / f"a.{ext}", "-f", "lavfi", "-i", "sine=duration=2")
    audio.extract_audio(source, tmp_path / "out.wav", threading.Event())
    assert 1.8 < len(audio.read_pcm(tmp_path / "out.wav")) / audio.SAMPLE_RATE < 2.3


@needs_ffmpeg
def test_video_without_audio(tmp_path):
    source = make_media(tmp_path / "v.mp4", "-f", "lavfi", "-i", "color=duration=1:size=64x64")
    with pytest.raises(PipelineError, match="no audio"):
        audio.extract_audio(source, tmp_path / "out.wav", threading.Event())


@needs_ffmpeg
def test_playlist_disguised_as_video_is_rejected(tmp_path):
    secret = make_media(tmp_path / "secret.wav", "-f", "lavfi", "-i", "sine=duration=1")
    fake = tmp_path / "evil.mp4"
    fake.write_text(f"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\n{secret}\n#EXT-X-ENDLIST\n")
    with pytest.raises(PipelineError):
        audio.extract_audio(fake, tmp_path / "out.wav", threading.Event())


# ---------- speech ----------

class RpcError(grpc.RpcError):
    def __init__(self, code):
        self._code = code

    def code(self):
        return self._code

    def details(self):
        return "boom"


def transcriber_with(outcomes):
    transcriber = speech.Transcriber("key", "en-US")

    def request(audio_bytes, cancel):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        result = SimpleNamespace(alternatives=[SimpleNamespace(transcript=outcome)])
        return SimpleNamespace(results=[result])

    transcriber._request = request
    return transcriber


def test_speech_retries_then_succeeds():
    t = transcriber_with([RpcError(grpc.StatusCode.UNAVAILABLE), " hello "])
    assert t.transcribe(b"", NoWait()) == "hello"


def test_speech_gives_up():
    t = transcriber_with([RpcError(grpc.StatusCode.UNAVAILABLE)] * 3)
    with pytest.raises(speech.ChunkFailed):
        t.transcribe(b"", NoWait())


def test_speech_bad_key_is_not_retried():
    t = transcriber_with([RpcError(grpc.StatusCode.UNAUTHENTICATED)])
    with pytest.raises(PipelineError, match="CANARY_API_KEY"):
        t.transcribe(b"", NoWait())


# ---------- summary ----------

def test_parse_notes_tolerates_fences_and_wrong_types():
    reply = 'Sure {not json}\n```json\n{"overview":"o","key_takeaways":"no","important_points":["p",{}]}\n```'
    notes = summary.parse_notes(reply)
    assert notes["overview"] == "o" and notes["key_takeaways"] == []
    assert notes["important_points"] == [{"topic": "", "details": "p"}]


@pytest.mark.parametrize("reply", ["", "hello", "{}", '{"overview": 3}', "[1]", '{"overview":"cut'])
def test_parse_notes_rejects_junk(reply):
    with pytest.raises(ValueError):
        summary.parse_notes(reply)


@pytest.mark.parametrize("text", ["word " * 20000, "x" * 70000, "पाठ। " * 12000])
def test_split_text_keeps_all_content(text):
    parts = summary.split_text(text)
    assert all(len(p) <= summary.PART_CHARS for p in parts)
    assert "".join(parts).replace(" ", "") == text.replace(" ", "")


class FakeChat:
    def __init__(self, replies):
        self.replies, self.prompts = replies, []

    def chat(self, model, messages):
        self.prompts.append(messages[-1]["content"])
        reply = self.replies(len(self.prompts))
        if isinstance(reply, Exception):
            raise reply
        return SimpleNamespace(message=SimpleNamespace(content=reply))


def test_long_transcript_is_condensed_not_truncated():
    client = FakeChat(lambda n: NOTES if n > 3 else f"notes {n}")
    text = "START " + "word " * 11000 + "THE-END"
    summary.Summarizer("k", client=client).summarize(text, NoWait())
    assert len(client.prompts) == 4
    assert "THE-END" in client.prompts[2]
    assert "notes 3" in client.prompts[3]


def test_summary_retries_server_errors_and_bad_json():
    replies = {1: ollama.ResponseError("busy", 503), 2: "garbage", 3: NOTES}
    result = summary.Summarizer("k", client=FakeChat(replies.get)).summarize("hi", NoWait())
    assert result["title"] == "T"


def test_summary_bad_key():
    client = FakeChat(lambda n: ollama.ResponseError("no", 401))
    with pytest.raises(PipelineError, match="OLLAMA_API_KEY"):
        summary.Summarizer("k", client=client).summarize("hi", NoWait())
    assert len(client.prompts) == 1


# ---------- web app and jobs ----------

class FakeTranscriber:
    def __init__(self, behaviour):
        self.behaviour = behaviour

    def transcribe(self, data, cancel):
        return self.behaviour(cancel)

    def close(self):
        pass


def build(behaviour=lambda cancel: "hello", summarize=lambda: summary.parse_notes(NOTES)):
    manager = JobManager(
        lambda language: FakeTranscriber(behaviour),
        lambda: SimpleNamespace(summarize=lambda text, cancel: summarize()),
    )
    return create_app(manager, require_keys=False).test_client()


def wav_upload(seconds=1.0, name="talk.wav"):
    samples = tone(seconds)
    data = audio.wav_bytes(samples, audio.Chunk(0, len(samples)))
    return {"file": (io.BytesIO(data), name), "language": "en-US"}


def start(client, **kwargs):
    response = client.post("/api/jobs", data=wav_upload(**kwargs), headers=HEADERS)
    assert response.status_code == 202, response.json
    return response.json["id"]


def finish(client, job_id):
    for _ in range(300):
        job = client.get(f"/api/jobs/{job_id}").json
        if job["status"] in ("done", "failed", "cancelled"):
            return job
        time.sleep(0.02)
    raise AssertionError("job did not finish")


@needs_ffmpeg
def test_full_flow_with_non_english_filename():
    client = build()
    job = finish(client, start(client, name="भाषण.wav"))
    assert job["status"] == "done" and job["summary"]["title"] == "T"
    assert job["filename"] == "भाषण.wav" and job["segments"][0]["text"] == "hello"


@needs_ffmpeg
def test_failed_part_is_reported_not_dropped():
    calls = []

    def behaviour(cancel):
        calls.append(1)
        if len(calls) == 2:
            raise speech.ChunkFailed("x")
        return "ok"

    client = build(behaviour)
    job = finish(client, start(client, seconds=150))
    assert job["status"] == "done"
    assert [s["failed"] for s in job["segments"]] == [False, True, False]


@needs_ffmpeg
def test_summary_failure_keeps_transcript_and_can_be_retried():
    attempts = []

    def summarize():
        attempts.append(1)
        if len(attempts) == 1:
            raise PipelineError("down")
        return summary.parse_notes(NOTES)

    client = build(summarize=summarize)
    job_id = start(client)
    job = finish(client, job_id)
    assert job["summary_error"] == "down" and job["segments"]
    assert client.post(f"/api/jobs/{job_id}/summary", headers=HEADERS).status_code == 202
    assert finish(client, job_id)["summary"]["title"] == "T"
    assert client.post(f"/api/jobs/{job_id}/summary", headers=HEADERS).status_code == 409


@needs_ffmpeg
def test_silence_and_damaged_files_fail_clearly():
    client = build(lambda cancel: "")
    assert "No speech" in finish(client, start(client))["error"]
    data = {"file": (io.BytesIO(b"not a video"), "x.mp4")}
    job_id = client.post("/api/jobs", data=data, headers=HEADERS).json["id"]
    assert "Couldn't read" in finish(client, job_id)["error"]


@needs_ffmpeg
def test_simultaneous_uploads_do_not_mix():
    client = build()
    ids = [start(client, name=f"{n}.wav") for n in range(4)]
    jobs = [finish(client, i) for i in ids]
    assert [j["status"] for j in jobs] == ["done"] * 4
    assert [j["filename"] for j in jobs] == ["0.wav", "1.wav", "2.wav", "3.wav"]


@needs_ffmpeg
def test_cancel_stops_the_worker_and_queue_has_a_limit():
    stopped = threading.Semaphore(0)

    def behaviour(cancel):
        cancel.wait(10)
        stopped.release()
        raise Cancelled()

    client = build(behaviour)
    ids = [start(client) for _ in range(5)]
    assert client.post("/api/jobs", data=wav_upload(), headers=HEADERS).status_code == 429
    # Wait until both workers are inside the transcriber.
    for _ in range(500):
        if sum(client.get(f"/api/jobs/{i}").json["status"] == "transcribing" for i in ids) == 2:
            break
        time.sleep(0.01)
    time.sleep(0.1)
    for job_id in ids:
        assert client.delete(f"/api/jobs/{job_id}", headers=HEADERS).status_code == 204
        assert client.get(f"/api/jobs/{job_id}").status_code == 404
    assert stopped.acquire(timeout=5)
    # Cancelled jobs free their slots.
    new_id = start(client)
    client.delete(f"/api/jobs/{new_id}", headers=HEADERS)


@pytest.mark.parametrize("data,status", [
    ({}, 400),
    ({"file": (io.BytesIO(b""), "a.mp4")}, 400),
    ({"file": (io.BytesIO(b"x"), "a.exe")}, 400),
    ({"file": (io.BytesIO(b"x"), "a.mp4"), "language": "xx"}, 400),
])
def test_bad_uploads(data, status):
    response = build().post("/api/jobs", data=data, headers=HEADERS)
    assert response.status_code == status and response.json["error"]


def test_security_and_page():
    client = build()
    assert client.post("/api/jobs").status_code == 403
    page = client.get("/")
    assert page.status_code == 200 and "Content-Security-Policy" in page.headers
    assert client.get("/api/jobs/nope").status_code == 404
