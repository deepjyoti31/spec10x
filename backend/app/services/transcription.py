"""
Audio and video transcription using Gemini.

ffmpeg reduces any recording to small mono speech audio, split into parts. Only
that audio is sent to the model, and only the transcript is kept in the database.
"""

from __future__ import annotations

import logging
import subprocess
import tempfile
from pathlib import Path

from google import genai
from google.genai import types

from app.core.config import get_settings

logger = logging.getLogger(__name__)

# Half an hour of speech is about 7,000 tokens of text, far below the model's
# output limit, so a part's transcript cannot be cut off.
PART_SECONDS = 30 * 60
FFMPEG_TIMEOUT_SECONDS = 30 * 60
# Ending of the previous part sent with the next, to keep speaker names stable.
CONTEXT_CHARS = 1500

PROMPT = """Transcribe this recording of a customer interview word for word, in the language spoken.

- Start a new line whenever the speaker changes, as "Name: what they said".
- Use a speaker's real name if it is said in the recording, otherwise "Speaker 1", "Speaker 2" and so on.
- Do not summarize, translate, correct or leave anything out. Write [inaudible] where you cannot make out the words.
- Return only the transcript. If nobody speaks, return exactly NO_SPEECH."""

CONTINUATION_PROMPT = """

This is a later part of the same recording. Keep using the same speaker names. The previous part ended with:

{context}"""


def _split_audio(file_path: str, folder: Path) -> list[Path]:
    try:
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-loglevel", "error",
                "-i", file_path,
                "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k",
                "-f", "segment", "-segment_time", str(PART_SECONDS),
                str(folder / "part_%04d.mp3"),
            ],
            check=True,
            capture_output=True,
            timeout=FFMPEG_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "Transcribing audio and video needs ffmpeg, which is not installed on the worker."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Reading this recording took too long.") from exc
    except subprocess.CalledProcessError as exc:
        logger.error(f"ffmpeg failed: {exc.stderr.decode(errors='replace')[-1000:]}")
        raise ValueError(
            "This recording could not be read. It may be damaged or have no sound."
        ) from exc
    return sorted(folder.glob("part_*.mp3"))


def _transcribe_part(client: genai.Client, model: str, audio: bytes, context: str) -> str:
    prompt = PROMPT + (CONTINUATION_PROMPT.format(context=context) if context else "")
    response = client.models.generate_content(
        model=model,
        contents=[types.Part.from_bytes(data=audio, mime_type="audio/mp3"), prompt],
        config=types.GenerateContentConfig(temperature=0.0, max_output_tokens=65536),
    )
    candidates = response.candidates or []
    if candidates and candidates[0].finish_reason == types.FinishReason.MAX_TOKENS:
        raise ValueError("The transcription was cut off, so it was not saved.")
    text = (response.text or "").strip()
    return "" if text == "NO_SPEECH" else text


def transcribe(file_path: str) -> str:
    """Transcribe an audio or video file into speaker-labeled text."""
    settings = get_settings()
    parts: list[str] = []
    with tempfile.TemporaryDirectory(prefix="spec10x-audio-") as folder:
        audio_parts = _split_audio(file_path, Path(folder))
        client = genai.Client(
            vertexai=True,
            project=settings.gcp_project_id,
            location=settings.gcp_location,
        )
        for number, audio_part in enumerate(audio_parts, start=1):
            logger.info(f"Transcribing part {number} of {len(audio_parts)}")
            context = parts[-1][-CONTEXT_CHARS:] if parts else ""
            text = _transcribe_part(
                client, settings.gemini_model, audio_part.read_bytes(), context
            )
            if text:
                parts.append(text)
    if not parts:
        raise ValueError("No speech was found in this recording.")
    return "\n".join(parts)
