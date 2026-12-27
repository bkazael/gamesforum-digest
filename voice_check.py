"""Does a voiced chunk really contain the two hosts' two voices?

Why (2026-11-16): the episode is voiced in several calls, and the speech model gave one
of them (minutes 5-8.5) two voices in the same low register; the listener heard the voices
change and then "one person asking and answering herself". Nothing in the pipeline listens,
so nothing noticed.

The check is a pitch measurement, no model: with a female and a male voice the pitch of
the voiced frames spreads from about 75-90 Hz (10th percentile) to 220-270 Hz (90th).
Measured on three published episodes, good passages never fell below 200 at the top; the
bad one sat at 182 with its bottom at 108. A chunk whose spread is too narrow is voiced
again (synthesize_audio), and the widest take is kept.

That check alone missed the other fault (owner, 2026-12-25: "the hosts' voices changed several
times"): both voices were there, but not the SAME two voices. In the 12-07 episode her pitch
moved about 3.4 semitones between chunks, 2.7 on 12-14, 2.2 on 12-21 and under 0.5 on 11-30. So each
chunk is also compared with the episode's first one (registers, shift).

Needs numpy; without it the check is skipped with a warning (the production code is
otherwise stdlib-only, so the workflow installs numpy explicitly).
"""
from __future__ import annotations

import math

HIGH_MIN_HZ = 195.0      # 90th percentile of voiced pitch must reach the female register
LOW_MAX_HZ = 102.0       # 10th percentile must reach the male register
MIN_GAP = 2.5            # semitones between his voice and hers (Orus sits about 4 below Kore)
MAX_SHIFT = 2.0          # semitones a host may move from the episode's first chunk
MIN_PHRASES = 8
MIN_VOICED_FRAMES = 150  # below this there is not enough speech to judge


def available() -> bool:
    try:
        import numpy  # noqa: F401
        return True
    except ImportError:
        return False


def _track(pcm: bytes, rate: int = 24000) -> list[float] | None:
    """Pitch in Hz every 50 ms of 16-bit mono PCM (0.0 where unvoiced), or None without numpy."""
    try:
        import numpy as np
    except ImportError:
        return None
    x = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2").astype(np.float32) / 32768
    step = max(1, rate // 8000)                    # 8 kHz is plenty for 70-320 Hz
    x, r = x[::step], rate // step
    n, hop = int(0.04 * r), int(0.05 * r)
    lo, hi = int(r / 320), int(r / 70)
    pitches = []
    for s in range(0, len(x) - n - hi, hop):
        f = x[s:s + n]
        if float(np.sqrt((f * f).mean())) < 0.02:
            pitches.append(0.0)
            continue
        f = f - f.mean()
        seg = x[s:s + n + hi]
        seg = seg - seg.mean()
        ac = np.array([float((f * seg[lag:lag + n]).sum()) for lag in range(lo, hi)])
        k = int(ac.argmax())
        # A steady voice matches itself just as well after two periods: take the single one.
        half = (lo + k) // 2 - lo
        if half >= 1:
            near = half - 1 + int(ac[half - 1:half + 3].argmax())
            if ac[near] > 0.9 * ac[k]:
                k = near
        if ac[k] / (float((f * f).sum()) + 1e-9) > 0.45:
            pitches.append(r / (lo + k))
        else:
            pitches.append(0.0)
    return pitches


def pitch_percentiles(pcm: bytes, rate: int = 24000) -> tuple[float, float, int] | None:
    """(10th percentile, 90th percentile, voiced frames) of the pitch in 16-bit mono PCM,
    or None when numpy is missing or there is too little voiced audio."""
    track = _track(pcm, rate)
    if track is None:
        return None
    import numpy as np
    pitches = [p for p in track if p]
    if len(pitches) < MIN_VOICED_FRAMES:
        return None
    return (float(np.percentile(pitches, 10)), float(np.percentile(pitches, 90)), len(pitches))


def registers(pcm: bytes, rate: int = 24000) -> tuple[float, float] | None:
    """(his pitch, her pitch) in Hz: the voiced phrases split into a low and a high group.
    None when it cannot be measured (no numpy, or too few phrases for two voices)."""
    track = _track(pcm, rate)
    if track is None or sum(1 for p in track if p) < MIN_VOICED_FRAMES:
        return None
    import numpy as np
    phrases, current, gap = [], [], 0
    for p in track + [0.0] * 8:
        if p:
            current.append(p)
            gap = 0
        else:
            gap += 1
            if gap > 6 and current:
                if len(current) >= 12:
                    phrases.append((float(np.median(current)), len(current)))
                current = []
    if len(phrases) < MIN_PHRASES:
        return None
    pitch = np.log2([p for p, _ in phrases])
    weight = np.array([n for _, n in phrases], dtype=float)
    low, high = np.percentile(pitch, 20), np.percentile(pitch, 80)
    for _ in range(30):
        upper = abs(pitch - high) < abs(pitch - low)
        if upper.all() or not upper.any():
            return None
        low = np.average(pitch[~upper], weights=weight[~upper])
        high = np.average(pitch[upper], weights=weight[upper])
    return float(2 ** low), float(2 ** high)


def shift(reference: tuple[float, float] | None, got: tuple[float, float] | None) -> float:
    """How far the hosts' voices moved from the reference, in semitones: the larger of the two."""
    if not reference or not got:
        return 0.0
    return max(abs(12 * math.log2(g / r)) for g, r in zip(got, reference))


def judge(pcm: bytes, both_speak: bool = True, rate: int = 24000) -> tuple[bool, str, float]:
    """(ok, note, spread). A chunk in which only one host speaks is not judged."""
    if not both_speak:
        return True, "one speaker only, not judged", 0.0
    got = pitch_percentiles(pcm, rate)
    if got is None:
        return True, "not measured (numpy missing or too little speech)", 0.0
    low, high, _ = got
    ok = high >= HIGH_MIN_HZ and low <= LOW_MAX_HZ
    # Where phrases can be told apart, the distance between the two voices is the better judge:
    # the bad chunk of 2026-11-16 measures 3.6 semitones, so with a male voice as high as Orus the gap only catches two
    # near-identical voices; drift is caught by comparing each chunk with the first (shift).
    hosts = registers(pcm, rate)
    if hosts:
        ok = 12 * math.log2(hosts[1] / hosts[0]) >= MIN_GAP
    return ok, f"pitch {low:.0f}-{high:.0f} Hz", high - low
