# Lecture Notes: video summarization and transcription

Upload a lecture, talk or meeting and get structured notes plus a timestamped
transcript. Speech-to-text uses NVIDIA Canary; the notes are written by an LLM on
Ollama Cloud.

- Live progress: the recording's waveform fills in as each part is transcribed
- Click a timestamp or the waveform to play from that moment
- 24 spoken languages, including English and Hindi
- Copy or download the result as Markdown
- Light and dark themes, works on phones

## Setup

Needs Python 3.10+ and [ffmpeg](https://ffmpeg.org/download.html) on your PATH.

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env             # then add your two API keys
python app.py                    # open http://127.0.0.1:5000
```

Command line: `python main.py lecture.mp4 --language en-US`

## How it works

1. ffmpeg converts the upload to 16 kHz mono audio.
2. The audio is split into parts of at most 60 seconds, cutting at the quietest
   moment near each limit so words aren't sliced in half.
3. Each part is transcribed, with retries. A part that still fails is shown as a
   gap instead of being dropped silently.
4. Long transcripts are condensed part by part, then summarized, so nothing is
   cut off.

Uploads are processed on background threads and deleted afterwards. Results are
held in memory, so they are lost when the app restarts.

## Tests

```bash
pip install pytest
pytest
```

The tests use fake speech and language services, so they need no API keys.

## Deploying

This is built for local, single-user use: it has no login. Job state is in memory,
so run one process (for example `gunicorn -w 1 --threads 8 "app:create_app()"`),
and put authentication in front before exposing it to others.
