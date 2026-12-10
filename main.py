"""Command line version: python main.py lecture.mp4 [--language hi-IN]"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

from app import EXTENSIONS, KEYS, default_manager
from core.errors import PipelineError
from core.speech import LANGUAGES


class _LocalFile:
    def __init__(self, path: Path):
        self.path = path

    def save(self, target: Path) -> None:
        target.write_bytes(self.path.read_bytes())


def main() -> int:
    parser = argparse.ArgumentParser(description="Transcribe and summarize a recording.")
    parser.add_argument("file", type=Path)
    parser.add_argument("--language", default="en-US", choices=LANGUAGES, metavar="CODE")
    args = parser.parse_args()
    if not args.file.is_file() or args.file.suffix.lower() not in EXTENSIONS:
        parser.error(f"not a supported media file: {args.file}")

    missing = [key for key in KEYS if not os.environ.get(key)]
    if missing:
        parser.error(f"add {' and '.join(missing)} to .env")

    manager = default_manager()
    try:
        job_id = manager.create(_LocalFile(args.file), args.file.name, args.file.suffix.lower(), args.language)
    except PipelineError as error:
        print(error, file=sys.stderr)
        return 1
    last = None
    while True:
        job = manager.snapshot(job_id)
        progress = (job["status"], job["done_chunks"])
        if progress != last:
            print(f"{job['status']} {job['done_chunks']}/{job['total_chunks']}", file=sys.stderr)
            last = progress
        if job["status"] in ("done", "failed", "cancelled"):
            break
        time.sleep(0.5)

    if job["status"] != "done":
        print(job["error"], file=sys.stderr)
        return 1
    print(json.dumps(
        {"summary": job["summary"], "summary_error": job["summary_error"], "segments": job["segments"]},
        indent=2, ensure_ascii=False,
    ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
