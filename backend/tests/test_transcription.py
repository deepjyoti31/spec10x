"""
Audio and video transcription. ffmpeg runs for real; only the model is stubbed.
"""

import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from google.genai import types

import app.services.transcription as transcription
from app.services.transcription import transcribe


def _record(path, *sources, seconds=3):
    inputs = [arg for source in sources for arg in ("-f", "lavfi", "-t", str(seconds), "-i", source)]
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", *inputs, "-shortest", str(path)],
        check=True,
    )
    return str(path)


def _reply(text, finish_reason=types.FinishReason.STOP):
    return SimpleNamespace(text=text, candidates=[SimpleNamespace(finish_reason=finish_reason)])


TONE, PICTURE = "sine=frequency=440", "testsrc=size=64x64:rate=5"


@pytest.mark.parametrize(
    "name, sources", [("a.mp3", [TONE]), ("a.wav", [TONE]), ("a.mp4", [PICTURE, TONE])]
)
def test_sends_only_small_audio(tmp_path, mock_genai_client_global, name, sources):
    models = mock_genai_client_global.models
    models.generate_content.return_value = _reply("Ana: Hello.")

    assert transcribe(_record(tmp_path / name, *sources)) == "Ana: Hello."

    audio = models.generate_content.call_args.kwargs["contents"][0].inline_data
    assert audio.mime_type == "audio/mp3"
    assert 0 < len(audio.data) < 30_000  # 3 seconds at 32 kbit/s


def test_long_recordings_are_joined_with_context(tmp_path, mock_genai_client_global):
    models = mock_genai_client_global.models
    models.generate_content.side_effect = [
        _reply("Ana: First."), _reply("NO_SPEECH"), _reply("Ana: Last."),
    ]
    with patch.object(transcription, "PART_SECONDS", 2):
        text = transcribe(_record(tmp_path / "long.wav", TONE, seconds=5.5))

    assert text == "Ana: First.\nAna: Last."
    prompts = [call.kwargs["contents"][1] for call in models.generate_content.call_args_list]
    assert "Ana: First." not in prompts[0]
    assert "Ana: First." in prompts[2]


def test_refuses_a_cut_off_transcript(tmp_path, mock_genai_client_global):
    mock_genai_client_global.models.generate_content.return_value = _reply(
        "Ana: And then", types.FinishReason.MAX_TOKENS
    )
    with pytest.raises(ValueError, match="cut off"):
        transcribe(_record(tmp_path / "a.wav", TONE))


def test_silence_and_broken_files_explain_themselves(tmp_path, mock_genai_client_global):
    mock_genai_client_global.models.generate_content.return_value = _reply("NO_SPEECH")
    with pytest.raises(ValueError, match="No speech"):
        transcribe(_record(tmp_path / "a.wav", TONE))

    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not a video")
    with pytest.raises(ValueError, match="could not be read"):
        transcribe(str(broken))

    with pytest.raises(ValueError, match="no sound"):
        transcribe(_record(tmp_path / "mute.mp4", PICTURE))


def test_missing_ffmpeg_is_named(tmp_path):
    with patch.object(transcription.subprocess, "run", side_effect=FileNotFoundError):
        with pytest.raises(RuntimeError, match="ffmpeg"):
            transcribe(str(tmp_path / "a.mp3"))
