"""Speech-to-text with NVIDIA Canary (hosted Riva gRPC API)."""

import sys
import time

import grpc
import riva.client

from .audio import SAMPLE_RATE
from .errors import Cancelled, PipelineError

SERVER = "grpc.nvcf.nvidia.com:443"
FUNCTION_ID = "b0e8b4a5-217c-40b7-9b96-17d84e666317"
ATTEMPTS = 3
REQUEST_TIMEOUT = 180

LANGUAGES = {
    "en-US": "English (US)", "en-GB": "English (UK)", "hi-IN": "Hindi",
    "ar-AR": "Arabic", "zh-CN": "Chinese", "cs-CZ": "Czech", "da-DK": "Danish",
    "nl-NL": "Dutch", "fr-FR": "French", "de-DE": "German", "he-IL": "Hebrew",
    "it-IT": "Italian", "ja-JP": "Japanese", "ko-KR": "Korean",
    "nb-NO": "Norwegian", "pl-PL": "Polish", "pt-BR": "Portuguese (Brazil)",
    "pt-PT": "Portuguese (Portugal)", "ru-RU": "Russian",
    "es-ES": "Spanish (Spain)", "es-US": "Spanish (US)", "sv-SE": "Swedish",
    "th-TH": "Thai", "tr-TR": "Turkish",
}

# Errors that will fail the same way for every chunk.
_FATAL = {
    grpc.StatusCode.UNAUTHENTICATED: "NVIDIA rejected the API key. Check CANARY_API_KEY in .env.",
    grpc.StatusCode.PERMISSION_DENIED: "This NVIDIA key can't use Canary. Check CANARY_API_KEY and your quota.",
    grpc.StatusCode.NOT_FOUND: "The Canary service wasn't found. NVIDIA may have changed its function ID.",
}


class ChunkFailed(Exception):
    """One chunk could not be transcribed, even after retrying."""


class Transcriber:
    def __init__(self, api_key: str, language: str):
        self._auth = riva.client.Auth(
            uri=SERVER,
            use_ssl=True,
            metadata_args=[
                ("authorization", f"Bearer {api_key}"),
                ("function-id", FUNCTION_ID),
            ],
        )
        self._service = riva.client.ASRService(self._auth)
        self._config = riva.client.RecognitionConfig(
            encoding=riva.client.AudioEncoding.LINEAR_PCM,
            sample_rate_hertz=SAMPLE_RATE,
            language_code=language,
            max_alternatives=1,
            enable_automatic_punctuation=True,
        )

    def close(self) -> None:
        self._auth.channel.close()

    def transcribe(self, audio: bytes, cancel) -> str:
        for attempt in range(1, ATTEMPTS + 1):
            if cancel.is_set():
                raise Cancelled()
            try:
                response = self._request(audio, cancel)
            except grpc.RpcError as error:
                code = error.code()
                if code in _FATAL:
                    raise PipelineError(_FATAL[code]) from error
                reason = f"{code}: {error.details()}"
            except grpc.FutureTimeoutError:
                reason = "request timed out"
            else:
                return " ".join(
                    result.alternatives[0].transcript.strip()
                    for result in response.results
                    if result.alternatives
                ).strip()

            print(f"Canary attempt {attempt}/{ATTEMPTS} failed: {reason}", file=sys.stderr)
            if attempt < ATTEMPTS and cancel.wait(2 ** attempt):
                raise Cancelled()
        raise ChunkFailed(reason)

    def _request(self, audio: bytes, cancel):
        """One request that stays responsive to cancellation."""
        future = self._service.offline_recognize(audio, self._config, future=True)
        deadline = time.monotonic() + REQUEST_TIMEOUT
        while True:
            try:
                return future.result(timeout=0.25)
            except grpc.FutureTimeoutError:
                if cancel.is_set():
                    future.cancel()
                    raise Cancelled() from None
                if time.monotonic() > deadline:
                    future.cancel()
                    raise
