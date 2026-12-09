from __future__ import annotations

import io
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import soundfile as sf

import service


class MingServiceTests(unittest.TestCase):
    def test_float_model_output_is_returned_as_pcm_wav(self) -> None:
        class FakeMingModel:
            def synthesize(self, *, output_path: str, **_kwargs) -> None:
                sf.write(output_path, [0.25, -0.25] * 200, 44100, subtype="FLOAT")

        with tempfile.TemporaryDirectory() as directory:
            prompt = service.VoicePrompt(Path(directory) / "reference.wav", "Reference", None)
            with (
                patch.object(service, "model", FakeMingModel()),
                patch.dict(service.profiles, {"test": prompt}),
            ):
                result = service.synthesize(service.SynthesizeRequest(profileId="test", text="Preview"))

        self.assertEqual(result.media_type, "audio/wav")
        with wave.open(io.BytesIO(result.body), "rb") as audio:
            self.assertEqual(audio.getsampwidth(), 2)
            self.assertEqual(audio.getframerate(), 44100)
            self.assertEqual(audio.getnframes(), 400)
            self.assertEqual(audio.readframes(2), b"\x00\x20\x00\xe0")
