"""Zero-token tests for the voice fixes of 2026-11-16: the pitch check that catches a chunk without
two distinct voices, re-voicing such a chunk, no two turns in a row by one speaker, and vowel marks."""
import math
import pathlib
import struct
import sys
import tempfile
import types
from unittest.mock import patch

import gamesforum_pipeline as P
import nikud as N
import speech
import voice_check as V

FAILS = []


def check(name, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + name + (f"  -- {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def voice(freqs, seconds=8, rate=24000):
    """Alternating one-second stretches of buzzy tones at the given pitches (16-bit mono PCM)."""
    out = bytearray()
    for sec in range(seconds):
        f = freqs[sec % len(freqs)]
        for i in range(rate):
            t = i / rate
            v = sum(math.sin(2 * math.pi * f * h * t) / h for h in (1, 2, 3))
            out += struct.pack("<h", int(9000 * v / 1.8))
    return bytes(out)


TWO = voice([85, 235])          # a male and a female register
SAME = voice([150, 165])        # what the bad chunk of 2026-11-16 looked like

# ---------------------------------------------------------------- the pitch check
if not V.available():
    check("numpy is installed for the voice check (requirements-dev.txt)", False)
else:
    ok, note, spread = V.judge(TWO)
    check("two distinct voices pass", ok and spread > 100, note)
    ok2, note2, spread2 = V.judge(SAME)
    check("two voices in the same register fail", not ok2 and spread2 < spread, note2)
    check("a chunk where only one host speaks is not judged", V.judge(SAME, both_speak=False)[0])
    check("too little speech is not judged (never a false alarm)", V.judge(b"\0\0" * 24000)[0])

    # ------------------------------------------------------------ a bad chunk is voiced again
    takes = []

    def tts(text, tries=4):
        takes.append(text)
        return SAME if len(takes) == 1 else TWO

    def ffmpeg_ok(cmd, **kw):
        pathlib.Path(cmd[-1]).write_bytes(b"mp3")
        return types.SimpleNamespace(returncode=0, stderr="")

    turns = [{"speaker": "Dana", "text": "שלום לכולם."}, {"speaker": "Yoni", "text": "היי דנה."}]
    with tempfile.TemporaryDirectory() as tmp, patch.object(P, "gemini_tts_chunk", tts), \
            patch.object(P.subprocess, "run", ffmpeg_ok), patch.object(P, "VOICE_REPORT", []) as report:
        P.synthesize_audio(turns, pathlib.Path(tmp) / "e.wav", pathlib.Path(tmp) / "e.mp3")
        check("a chunk without two distinct voices is voiced again, and the retake is recorded",
              len(takes) == 2 and len(report) == 1 and report[0]["chunk"] == 1, f"{len(takes)} takes, {report}")
    takes.clear()

    def always_bad(text, tries=4):
        takes.append(text)
        return SAME

    with tempfile.TemporaryDirectory() as tmp, patch.object(P, "gemini_tts_chunk", always_bad), \
            patch.object(P.subprocess, "run", ffmpeg_ok), patch.object(P, "VOICE_REPORT", []):
        P.synthesize_audio(turns, pathlib.Path(tmp) / "e.wav", pathlib.Path(tmp) / "e.mp3")
        check("retakes are bounded: three takes, then the best one ships (an episode is never blocked)",
              len(takes) == 1 + P.VOICE_RETRIES, str(len(takes)))

# ---------------------------------------------------------------- the same two voices all through (2026-12-25)
    def talk(low, high, n=8):
        """n one-second phrases, alternating hosts, with a pause after each."""
        return b"".join(voice([f], 1) + b"\0\0" * 12000 for f in [low, high] * (n // 2))

    BASE, SAME_HOSTS, DRIFTED = talk(98, 180), talk(100, 176), talk(96, 145)
    base = V.registers(BASE)
    check("the two hosts' pitches are measured", base and abs(base[0] - 98) < 3 and abs(base[1] - 180) < 6, str(base))
    check("the same hosts pass, a host who drifted 3.7 semitones does not",
          V.shift(base, V.registers(SAME_HOSTS)) < V.MAX_SHIFT < V.shift(base, V.registers(DRIFTED)))
    check("what cannot be measured never counts as a change", V.shift(base, None) == 0.0 == V.shift(None, base))

    two_chunks = [{"speaker": s, "text": "מילה " * 420} for s in ("Dana", "Yoni", "Dana", "Yoni")]

    def run(sequence, used=0, **kw):
        """Voice a two-chunk script with these takes; returns (number of calls, report)."""
        made = []

        def fake(text, tries=4):
            made.append(text)
            return sequence[min(len(made), len(sequence)) - 1]

        with tempfile.TemporaryDirectory() as tmp, patch.object(P, "gemini_tts_chunk", fake), \
                patch.object(P, "TTS_CHUNK_CHAR_LIMIT", 4400), patch.object(P.llm, "used_today", lambda m: used), \
                patch.object(P.subprocess, "run", ffmpeg_ok), patch.object(P, "VOICE_REPORT", []) as rep:
            P.synthesize_audio(two_chunks, pathlib.Path(tmp) / "e.wav", pathlib.Path(tmp) / "e.mp3", **kw)
            return len(made), list(rep)

    calls, rep = run([BASE, DRIFTED, SAME_HOSTS])
    check("a chunk whose host drifted from the first chunk is voiced again",
          calls == 3 and [r["chunk"] for r in rep] == [2] and "moved" in rep[0]["note"], f"{calls} {rep}")
    calls, rep = run([BASE, DRIFTED, SAME_HOSTS], used=P.llm.TTS_DAILY_LIMIT)
    check("no retake once the day's speech quota is used up", calls == 2 and len(rep) == 1, f"{calls} {rep}")

# ---------------------------------------------------------------- the request, and never a new model mid-episode
body = P.tts_payload("Dana: שלום.\nYoni: היי: מה נשמע?", "gemini-3.8-flash-tts")
parts = body["contents"][0]["parts"]
check("the 3.x speech model is told who says each line, and gets only the words as text",
      [(p["speechMetadata"]["speaker"], p["text"]) for p in parts] == [("Dana", "שלום."), ("Yoni", "היי: מה נשמע?")], str(parts))
check("no temperature is sent (a low one gives silence)", "temperature" not in body["generationConfig"])
check("an older preview model still gets the names inside the text",
      "Yoni: ב" in P.tts_payload("Dana: א\nYoni: ב", "gemini-2.5-flash-preview-tts")["contents"][0]["parts"][0]["text"])
DAILY = "Quota exceeded: generate_content_free_tier_requests, limit: 10, requests per day"
with patch.dict(P._tts_state, {"fallback_used": False, "locked": True}):
    try:
        P._switch_tts_model(429, DAILY)
        check("a half-voiced episode waits for the next quota day", False, "it switched")
    except P.GeminiQuotaExhausted:
        check("a half-voiced episode waits for the next quota day", not P._tts_state["fallback_used"])
with patch.dict(P._tts_state, {"fallback_used": False, "locked": False}):
    check("before anything is voiced, or on the last chance, the second model takes over", P._switch_tts_model(429, DAILY))

# ---------------------------------------------------------------- one speaker never twice in a row
merged = speech.merge_same_speaker([
    {"speaker": "Dana", "text": "סוף הסיפור."}, {"speaker": "Yoni", "text": "מסקנה."},
    {"speaker": "Yoni", "text": "וקישור לסיפור הבא."}, {"speaker": "Dana", "text": "פתיחה."}])
check("consecutive turns of one speaker are joined for the voice",
      [t["speaker"] for t in merged] == ["Dana", "Yoni", "Dana"] and merged[1]["text"] == "מסקנה. וקישור לסיפור הבא.")
sent = []
with tempfile.TemporaryDirectory() as tmp, patch.object(P, "gemini_tts_chunk", lambda text, tries=4: (sent.append(text), TWO)[1]), \
        patch.object(P.subprocess, "run", lambda cmd, **kw: (pathlib.Path(cmd[-1]).write_bytes(b"mp3"),
                                                              types.SimpleNamespace(returncode=0, stderr=""))[1]):
    P.synthesize_audio([{"speaker": "Dana", "text": "א."}, {"speaker": "Yoni", "text": "ב."},
                        {"speaker": "Yoni", "text": "ג."}, {"speaker": "Dana", "text": "ד."}],
                       pathlib.Path(tmp) / "e.wav", pathlib.Path(tmp) / "e.mp3")
lines = sent[0].split("\n")
check("the speech model never receives two lines in a row by the same host",
      all(a.split(":")[0] != b.split(":")[0] for a, b in zip(lines, lines[1:])), sent[0])

# ---------------------------------------------------------------- vowel marks
script = [{"speaker": "Dana", "text": "החברה פרסמה ספר חדש, והמספר עלה."}, {"speaker": "Yoni", "text": "זה דבר טוב."}]
items = [{"turn": 1, "word": "החברה", "vocalized": "הַחֶבְרָה"}, {"turn": 1, "word": "ספר", "vocalized": "סֵפֶר"},
         {"turn": 1, "word": "עלה", "vocalized": "עלו"},          # different letters
         {"turn": 2, "word": "חדש", "vocalized": "חָדָשׁ"},        # not in that turn
         {"turn": 9, "word": "x", "vocalized": "y"},              # no such turn
         {"turn": 1, "word": "ספר", "vocalized": "סָפַר"}]         # a second reading of the same word
words = N.accept(script, items)
check("a pointed form is accepted only with the same letters, in its own turn, once per word",
      words == [{"turn": 1, "word": "החברה", "vocalized": "הַחֶבְרָה"}, {"turn": 1, "word": "ספר", "vocalized": "סֵפֶר"}], str(words))
spoken = N.apply(script, words)
check("the pointed word replaces the whole word only (not the letters inside a longer word)",
      spoken[0]["text"] == "הַחֶבְרָה פרסמה סֵפֶר חדש, והמספר עלה." and script[0]["text"].startswith("החברה"))
check("removing the marks gives back the published text", N.strip_marks(spoken[0]["text"]) == script[0]["text"])
check("a failed call never raises and points nothing",
      N.vocalize(script, call=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("503")), model="m") == [])
check("no list means the plain script is voiced", N.apply(script, None) == script)

check("the vowel-mark call is told to list few words and to leave out ordinary ones",
      "When in doubt,\nleave the word out" in N.nikud_prompt(script) and N.MAX_WORDS <= 30)

print("\n" + ("ALL PASS" if not FAILS else f"FAILED: {FAILS}"))
sys.exit(1 if FAILS else 0)
