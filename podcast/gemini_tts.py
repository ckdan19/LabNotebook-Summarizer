"""Voice a two-host script with the Gemini text-to-speech API (stdlib HTTP only).

Unlike Kokoro, Gemini voices both hosts in one request, so a host's delivery can respond
to the turn before it. Used by ``podcast render --engine gemini`` for comparing engines.
The API key is read from the GEMINI_API_KEY environment variable and sent only as a
request header.
"""

import base64
import io
import json
import os
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

from text_to_speech.audio import AudioSegment, write_wav

ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/interactions"
DEFAULT_MODEL = "gemini-3.8-flash-tts"
DEFAULT_VOICES = {"HOST_A": "Aoede", "HOST_B": "Charon"}
DEFAULT_STYLE = "relaxed and conversational, a scientist talking with a colleague"
SAMPLE_RATE = 24000
# One request voices a run of turns together. Kept small enough that a failed request is
# cheap to retry; the docs give no hard limit.
BATCH_CHARS = 2500
BATCH_PAUSE = 0.5
RETRY_STATUS = (429, 500, 502, 503, 504)


class GeminiError(RuntimeError):
    pass


def batch_turns(segments: List[Dict], max_chars: int = BATCH_CHARS) -> List[List[Dict]]:
    """Group consecutive turns into requests, starting a new one at each new story."""
    batches: List[List[Dict]] = []
    size = 0
    for segment in segments:
        length = len(segment["text"])
        if batches and not segment.get("new_story") and size + length <= max_chars:
            batches[-1].append(segment)
            size += length
        else:
            batches.append([segment])
            size = length
    return batches


def build_request(turns: List[Dict], hosts: Dict[str, str], voices: Dict[str, str],
                  model: str, style: str) -> Dict[str, Any]:
    content = []
    for turn in turns:
        meta = {"type": "speech_metadata", "speaker": hosts[turn["speaker"]]}
        if style:
            meta["style"] = style
        content.append({"type": "text", "text": turn["text"], "annotations": [meta]})
    used = sorted({turn["speaker"] for turn in turns})
    if len(used) == 1:
        speech_config: Any = [{"voice": voices[used[0]]}]
    else:
        speech_config = {"speakers": [{"speaker": hosts[s], "voice": voices[s]} for s in used]}
    return {
        "model": model,
        "input": [{"type": "user_input", "content": content}],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": speech_config},
    }


def _find_audio(node: Any) -> Iterator[str]:
    """Yield base64 audio payloads anywhere in the response, in order."""
    if isinstance(node, dict):
        if node.get("type") == "audio" and isinstance(node.get("data"), str):
            yield node["data"]
        for value in node.values():
            yield from _find_audio(value)
    elif isinstance(node, list):
        for value in node:
            yield from _find_audio(value)


def decode_audio(response: Dict[str, Any]) -> AudioSegment:
    """Return the response's audio as mono PCM16. Accepts a WAV file or raw 24 kHz PCM."""
    raw = b"".join(base64.b64decode(data) for data in _find_audio(response))
    if not raw:
        raise GeminiError("Gemini returned no audio: {}".format(json.dumps(response)[:400]))
    if raw[:4] != b"RIFF":
        return AudioSegment(raw[: len(raw) // 2 * 2], SAMPLE_RATE)
    with wave.open(io.BytesIO(raw), "rb") as handle:
        if handle.getsampwidth() != 2:
            raise GeminiError("Gemini returned {}-byte samples, not 16-bit.".format(
                handle.getsampwidth()))
        frames = handle.readframes(handle.getnframes())
        channels, rate = handle.getnchannels(), handle.getframerate()
    if channels == 2:  # keep the left channel
        frames = b"".join(frames[i:i + 2] for i in range(0, len(frames), 4))
    elif channels != 1:
        raise GeminiError("Gemini returned {} audio channels.".format(channels))
    return AudioSegment(frames, rate)


def _post(body: Dict[str, Any], api_key: str, *, timeout: int = 300, retries: int = 3,
          opener: Callable = urllib.request.urlopen, sleep: Callable = time.sleep) -> Dict:
    request = urllib.request.Request(
        ENDPOINT, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
    )
    for attempt in range(retries + 1):
        try:
            with opener(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            if exc.code in RETRY_STATUS and attempt < retries:
                sleep(5 * (attempt + 1))
                continue
            raise GeminiError("Gemini TTS request failed (HTTP {}): {}".format(
                exc.code, detail)) from None
        except urllib.error.URLError as exc:
            if attempt < retries:
                sleep(5 * (attempt + 1))
                continue
            raise GeminiError("Gemini TTS request failed: {}".format(exc.reason)) from None
    raise GeminiError("Gemini TTS request failed.")


def render_gemini_wav(
    segments: List[Dict],
    output: Path,
    *,
    hosts: Dict[str, str],
    voices: Optional[Dict[str, str]] = None,
    model: str = DEFAULT_MODEL,
    style: str = DEFAULT_STYLE,
    api_key: Optional[str] = None,
    post: Callable[[Dict[str, Any], str], Dict] = _post,
    progress: Optional[Callable[[int, int], None]] = None,
) -> int:
    """Voice ``segments`` into one mono WAV. Returns the number of API requests made."""
    api_key = api_key or os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        raise GeminiError("GEMINI_API_KEY is not set.")
    voices = {**DEFAULT_VOICES, **(voices or {})}
    batches = batch_turns(segments)

    def audio() -> Iterator[AudioSegment]:
        for index, turns in enumerate(batches, start=1):
            if progress is not None:
                progress(index, len(batches))
            yield decode_audio(post(build_request(turns, hosts, voices, model, style), api_key))

    write_wav(output, audio(), pause_seconds=BATCH_PAUSE)
    return len(batches)
