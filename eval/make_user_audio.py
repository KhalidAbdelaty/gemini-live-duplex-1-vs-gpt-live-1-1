"""Synthesize the scripted user turns with offline Windows TTS (System.Speech).

Neither provider's voice is used, so neither model hears its own vendor's TTS.
The generated 16 kHz and 24 kHz PCM WAVs are committed under eval/audio/, so you
only need Windows to regenerate them. ffmpeg handles resampling.
"""

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCENARIO = json.loads((ROOT / "eval" / "scenario.json").read_text(encoding="utf-8"))
OUT = ROOT / "eval" / "audio"


def synthesize(text: str, wav_path: Path) -> None:
    script = (
        "Add-Type -AssemblyName System.Speech;"
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
        f"$s.SelectVoice('{SCENARIO['voice']}'); $s.Rate = {SCENARIO['rate']};"
        f"$s.SetOutputToWaveFile('{wav_path}');"
        f"$s.Speak(@'\n{text}\n'@); $s.Dispose()"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", script], check=True)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for turn in SCENARIO["turns"]:
        src = OUT / f"{turn['id']}_src.wav"
        synthesize(turn["text"], src)
        for rate in (16000, 24000):
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-ac", "1",
                 "-ar", str(rate), "-sample_fmt", "s16", str(OUT / f"{turn['id']}_{rate // 1000}k.wav")],
                check=True,
            )
        src.unlink()
        print("wrote", turn["id"])


if __name__ == "__main__":
    main()
