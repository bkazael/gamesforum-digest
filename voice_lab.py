#!/usr/bin/env python3
"""Compare ways of voicing one real passage, for voice stability (2026-12-25).

The hosts' voices drift inside a long speech call and jump between calls. Each variant voices
the same passage; the audio goes to samples/lab/ to be measured and listened to. A variant is
one or more calls to a speech model, with no retries, so the cost is exactly what is listed.
(Tried and dropped: temperature 0.3 on gemini-2.5-flash-preview-tts gives minutes of near silence.)

    GEMINI_API_KEY=... python voice_lab.py short,cool,solo,new
"""
import base64
import json
import pathlib
import subprocess
import sys
import urllib.error
import urllib.request

import audio_tools
import gamesforum_pipeline as P
import runtime
import speech

OUT = pathlib.Path(__file__).resolve().parent / "samples" / "lab"
API = "https://generativelanguage.googleapis.com/v1beta/"
NEW = "gemini-3.1-flash-tts-preview"

STYLE = {P.SPEAKER_A: "calm, warm, professional, conversational; natural unhurried pace",
         P.SPEAKER_B: "calm, deep, analytical, slightly skeptical, conversational; natural unhurried pace"}


def request(path, payload=None):
    req = urllib.request.Request(API + path, data=json.dumps(payload).encode() if payload else None,
                                 headers={"x-goog-api-key": P.GEMINI_API_KEY, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=270) as r:
        return json.loads(r.read())


def voice(text, model, solo=None, **config):
    who = {P.SPEAKER_A: P.VOICE_A, P.SPEAKER_B: P.VOICE_B}
    conf = lambda v: {"prebuiltVoiceConfig": {"voiceName": v}}
    cfg = ({"voiceConfig": conf(who[solo])} if solo else {"multiSpeakerVoiceConfig": {"speakerVoiceConfigs": [
        {"speaker": s, "voiceConfig": conf(v)} for s, v in who.items()]}})
    prompt = (f"Synthesize the following conversation as speech.\nDo not read any instructions aloud.\n\n"
              f"# DIRECTOR'S NOTES\n{P.DIRECTION}\n\nTRANSCRIPT:\n{text}")
    parts = [{"text": prompt}]
    if "3.8" in model:
        # These models are told who says each part, and how, outside the text; nothing to misread aloud.
        lines = [l.split(": ", 1) for l in text.split("\n")] if not solo else [(solo, text)]
        parts = [{"text": t, "speechMetadata": {"speaker": s, "style": STYLE[s]}} for s, t in lines]
    got = request(f"models/{model}:generateContent", {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": cfg, **config}})
    part = got["candidates"][0]["content"]["parts"][0]["inlineData"]
    return audio_tools.decode_pcm(base64.b64decode(part["data"]), part.get("mimeType", "audio/L16;rate=24000"))


def heard(name):
    """What a listener would write down, against the script: does the voice read the text as is?"""
    b64 = base64.b64encode((OUT / f"{name}.mp3").read_bytes()).decode()
    got = request("models/gemini-3.5-flash-lite:generateContent", {"contents": [{"parts": [
        {"inlineData": {"mimeType": "audio/mpeg", "data": b64}},
        {"text": "Transcribe this Hebrew audio verbatim, one line per speaker turn, each starting with F: "
                 "(female voice) or M: (male voice). English names in Latin letters. Text only."}]}]})
    text = "".join(p.get("text", "") for p in got["candidates"][0]["content"]["parts"])
    (OUT / f"{name}.txt").write_text(text, encoding="utf-8")
    print(f"heard {name}: {len(text.split())} words", flush=True)


def episode(date):
    """The whole published script through the production voicing code, checks and retakes included.
    Nothing is published; compare the result with episodes/<date>.mp3."""
    turns = [dict(zip(("speaker", "text"), l.split(": ", 1))) for l in
             (P.DIGESTS / f"{date}-script.md").read_text(encoding="utf-8").splitlines() if ": " in l]
    OUT.mkdir(parents=True, exist_ok=True)
    P.synthesize_audio(turns, OUT / "e.wav", OUT / f"episode-{date}.mp3")
    full = OUT / f"episode-{date}.mp3"              # a test copy: small, it goes into git
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(full), "-b:a", "40k", str(OUT / "small.mp3")], check=True)
    (OUT / "small.mp3").replace(full)


def male_voices(names):
    """The same short exchange with her voice as it is and a different male voice each time,
    through the production request. One speech call per name."""
    lines = [l for l in (P.DIGESTS / "2026-12-21-script.md").read_text(encoding="utf-8").splitlines()
             if l.startswith((P.SPEAKER_A + ": ", P.SPEAKER_B + ": "))]
    text = "\n".join(lines[5:13])
    out = OUT.parent / "male"
    out.mkdir(parents=True, exist_ok=True)
    for name in names:
        P.VOICE_B = name
        try:
            got = request(f"models/{P.TTS_MODEL}:generateContent", P.tts_payload(text, P.TTS_MODEL))
            part = got["candidates"][0]["content"]["parts"][0]["inlineData"]
            pcm = audio_tools.decode_pcm(base64.b64decode(part["data"]), part.get("mimeType", "audio/L16;rate=24000"))
        except urllib.error.HTTPError as e:
            print(f"{name}: HTTP {e.code} {e.read().decode(errors='replace')[:300]}", flush=True)
            continue
        except Exception as e:                      # noqa: BLE001
            print(f"{name}: {type(e).__name__} {e}", flush=True)
            continue
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", "-",
                        "-b:a", "96k", str(out / f"{name}.mp3")], input=pcm, check=True)
        print(f"{name}: {len(text)} chars, {len(pcm) / 48000:.0f}s", flush=True)


def main():
    if sys.argv[1].startswith("male:"):
        return male_voices(sys.argv[1][5:].split(","))
    if sys.argv[1].startswith("episode:"):
        return episode(sys.argv[1][8:])
    if sys.argv[1].startswith("heard:"):
        return [heard(n) for n in sys.argv[1][6:].split(",")]
    print("speech models:", [m["name"] for m in request("models?pageSize=1000")["models"] if "tts" in m["name"]])
    path = P.DIGESTS / "2026-12-07-script.md"
    turns = [dict(zip(("speaker", "text"), l.split(": ", 1)))
             for l in path.read_text(encoding="utf-8").splitlines() if l.startswith((P.SPEAKER_A + ": ", P.SPEAKER_B + ": "))]
    glossary = runtime.load_profile().get("speech", {}).get("replacements", {})
    turns = speech.merge_same_speaker(speech.prepare_turns(turns, glossary))
    passage = audio_tools.chunks_for_turns(turns, 3800)[2]
    lines = [dict(zip(("speaker", "text"), l.split(": ", 1))) for l in passage.split("\n")]
    short = audio_tools.chunks_for_turns(lines, 1300)
    old = P.TTS_MODEL
    solo = lambda s: "\n\n".join(l["text"] for l in lines if l["speaker"] == s)
    variants = {
        "short": [(c, old, None, {}) for c in short],
        "solo": [(solo(s), old, s, {}) for s in (P.SPEAKER_A, P.SPEAKER_B)],
        "new": [(passage, NEW, None, {})],
        "g38": [(passage, "gemini-3.8-flash-tts", None, {})],
        "g38short": [(c, "gemini-3.8-flash-tts", None, {}) for c in short[:3]],
        "g38solo": [(solo(s), "gemini-3.8-flash-tts", s, {}) for s in (P.SPEAKER_A, P.SPEAKER_B)],
        "lite38": [(passage, "gemini-3.8-flash-lite-tts", None, {})],
        "lite38short": [(c, "gemini-3.8-flash-lite-tts", None, {}) for c in short[:3]],
    }
    OUT.mkdir(parents=True, exist_ok=True)
    for name in sys.argv[1].split(","):
        for i, (text, model, one, config) in enumerate(variants[name], 1):
            try:
                pcm = voice(text, model, one, **config)
            except urllib.error.HTTPError as e:
                print(f"{name} {i}: HTTP {e.code} {e.read().decode(errors='replace')[:600]}", flush=True)
                continue
            except Exception as e:                      # noqa: BLE001
                print(f"{name} {i}: {type(e).__name__} {e}", flush=True)
                continue
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", "-",
                            "-b:a", "64k", str(OUT / f"{name}-{i}.mp3")], input=pcm, check=True)
            print(f"{name} {i}: {len(text)} chars, {len(pcm) / 48000:.0f}s", flush=True)


if __name__ == "__main__":
    main()
