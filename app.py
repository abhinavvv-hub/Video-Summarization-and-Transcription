"""Web server. Run with: python app.py"""

import os
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from core.errors import PipelineError
from core.jobs import Busy, JobManager
from core.speech import LANGUAGES, Transcriber
from core.summary import DEFAULT_MODEL, Summarizer

MAX_UPLOAD_MB = 500
EXTENSIONS = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg")
KEYS = ("CANARY_API_KEY", "OLLAMA_API_KEY")

load_dotenv(Path(__file__).with_name(".env"))


def default_manager() -> JobManager:
    return JobManager(
        make_transcriber=lambda language: Transcriber(os.environ["CANARY_API_KEY"], language),
        make_summarizer=lambda: Summarizer(
            os.environ["OLLAMA_API_KEY"], os.environ.get("OLLAMA_MODEL") or DEFAULT_MODEL
        ),
    )


def create_app(manager: JobManager | None = None, require_keys: bool = True) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024
    jobs = manager or default_manager()

    def missing_keys() -> list[str]:
        return [key for key in KEYS if not os.environ.get(key)] if require_keys else []

    def error(message: str, status: int):
        return jsonify(error=message), status

    @app.before_request
    def block_cross_site_writes():
        # Other websites can't set this header without a CORS preflight, which
        # we never approve, so they can't spend your API quota.
        if request.method in ("POST", "DELETE") and request.headers.get("X-Requested-With") != "fetch":
            return error("Request blocked.", 403)

    @app.after_request
    def security_headers(response):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; media-src blob:; img-src 'self' data:; "
            "base-uri 'none'; frame-ancestors 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(HTTPException)
    def http_error(exc):
        if exc.code == 413:
            return error(f"That file is larger than {MAX_UPLOAD_MB} MB.", 413)
        return error(exc.description, exc.code)

    @app.errorhandler(Busy)
    def busy(_):
        return error("Too many recordings are being processed. Try again shortly.", 429)

    @app.errorhandler(PipelineError)
    def bad_input(exc):
        return error(str(exc), 400)

    @app.get("/")
    def index():
        return render_template(
            "index.html",
            languages=LANGUAGES,
            extensions=",".join(EXTENSIONS),
            max_mb=MAX_UPLOAD_MB,
            missing=missing_keys(),
        )

    @app.post("/api/jobs")
    def create_job():
        if missing_keys():
            return error(f"Add {' and '.join(missing_keys())} to .env, then restart.", 503)
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            return error("Choose a file first.", 400)
        suffix = Path(upload.filename).suffix.lower()
        if suffix not in EXTENSIONS:
            return error("That file type isn't supported.", 400)
        language = request.form.get("language", "en-US")
        if language not in LANGUAGES:
            return error("That language isn't supported.", 400)
        # Keep non-English names readable; the name is never used as a path.
        name = upload.filename.replace("\\", "/").rsplit("/", 1)[-1][:200]
        return jsonify(id=jobs.create(upload, name, suffix, language)), 202

    @app.get("/api/jobs/<job_id>")
    def get_job(job_id):
        job = jobs.snapshot(job_id)
        return jsonify(job) if job else error("That recording is no longer available.", 404)

    @app.delete("/api/jobs/<job_id>")
    def delete_job(job_id):
        jobs.delete(job_id)
        return "", 204

    @app.post("/api/jobs/<job_id>/summary")
    def retry_summary(job_id):
        if not jobs.retry_summary(job_id):
            return error("The summary can't be retried for this recording.", 409)
        return "", 202

    return app


if __name__ == "__main__":
    create_app().run(
        host="127.0.0.1",
        port=int(os.environ.get("PORT", 5000)),
        debug=False,
        threaded=True,
    )
