"""Local, bounded second pass for holes in Russian dictation.

All offsets are relative to one trimmed 16 kHz mono WAV part. Never read the
history or upload audio here. At most one window per dictation is decoded.
"""
import io
import re
import wave
from typing import NamedTuple

import voice_engines as ve


class Gap(NamedTuple):
    first: int       # first suspect word in the cloud transcript
    stop: int        # exclusive, equal to first for a missing interval
    start: float     # seconds of audio to inspect, including context
    end: float
    numeric: bool


_WORD = re.compile(r"\d+(?:[.,:]\d+)*|[^\W\d_]+")
_ANCHOR = 4


def _words(text):
    return [w.lower().replace("ё", "е") for w in _WORD.findall(text)]


def _segments(segments, words, duration):
    """Map segment times only if their words cover the actual returned text."""
    result = []
    pos, prev = 0, 0.
    try:
        for seg in segments:
            a, b = float(seg["start"]), float(seg["end"])
            if not (0 <= a <= b <= duration + 1 and a >= prev - 0.5):
                return []
            tokens = _words(seg["text"])
            if not tokens:
                continue
            end = pos + len(tokens)
            if words[pos:end] != tokens:
                return []
            result.append((pos, end, a, min(duration, b)))
            pos, prev = end, b
    except (TypeError, KeyError, ValueError, OverflowError):
        return []
    return result if pos == len(words) else []


def detect(text, segments, levels):
    """Use the recorder's 50 ms RMS frames so a pause alone is not a gap."""
    duration = len(levels) / 20
    if duration < 12 or not text:
        return None
    words = _words(text)
    if len(words) < _ANCHOR * 2:
        return None
    timeline = _segments(segments, words, duration)
    floor = max(0.002, min(0.006, max(levels) * 0.045))

    def active(a, b):
        frames = levels[max(0, int(a * 20)):int(b * 20)]
        # A steady hum by itself is not evidence of a missing phrase.
        if not frames or max(frames) < 1.5 * min(frames):
            return 0.
        return sum(x >= floor for x in frames) / 20

    # A collapsed span sometimes leaves only several adjacent numbers with
    # a repeated value. This signal also works with older, untimed responses.
    spans = list(_WORD.finditer(text))
    for i in range(_ANCHOR, len(words) - _ANCHOR - 2):
        triple = words[i:i+3]
        if not (all(w.isdecimal() for w in triple) and len(set(triple)) == 2
                and (triple[0] == triple[1] or triple[1] == triple[2])):
            continue
        if not all(text[spans[k].end():spans[k+1].start()].isspace() for k in (i, i+1)):
            continue
        if duration < 30 or len(text) / duration > 13:
            continue
        # Neighbouring segments bracket even badly timed placeholder digits.
        before = [b for _, j, _, b in timeline if j <= i]
        after = [a for j, _, a, _ in timeline if j >= i + 3]
        if before and after:
            if after[0] - before[-1] >= 6 and active(before[-1], after[0]) < 4.5:
                continue
            center = (before[-1] + after[0]) / 2
        else:
            center = duration * spans[i].start() / len(text)
        center = round(center / 10) * 10
        a, b = max(0., center - 30), min(duration, center + 30)
        if active(a, b) >= 10:
            return Gap(i, i+3, a, b, True)

    # Inspect missing time between segments and unusually sparse segments.
    # A second pass must be able to check the words on BOTH sides.
    candidates = []
    for k, (i, j, a, b) in enumerate(timeline):
        if k:
            candidates.append((i, i, timeline[k-1][3], a))
        candidates.append((i, j, a, b))
    best, score = None, 0
    for i, j, a, b in candidates:
        if i < _ANCHOR or j + _ANCHOR > len(words) or not 6 <= b-a <= 40:
            continue
        speech = active(a, b)
        if speech >= 4.5 and speech - 2 * (j-i) > score:
            score = speech - 2 * (j-i)
            best = Gap(i, j, max(0., a-9), min(duration, b+9), False)
    return best


def _near(a, b):
    # Allow one missing letter in a long anchor word, never in numbers.
    if len(a) > len(b):
        a, b = b, a
    return (len(a) >= 6 and len(b) == len(a)+1 and a.isalpha() and b.isalpha()
            and any(a == b[:i] + b[i+1:] for i in range(len(b))))


def _unique(words, key):
    hits = []
    for i in range(len(words)-len(key)+1):
        diff = [(a, b) for a, b in zip(words[i:i+len(key)], key) if a != b]
        if not diff or (len(diff) == 1 and _near(*diff[0])):
            hits.append(i)
    return hits[0] if len(hits) == 1 else None


def merge(source, gap, local):
    """Copy only the supported insertion. Leave both original flanks untouched."""
    local = ve.clean_transcript(local)
    before, found = _words(source), _words(local)
    i, j = gap.first, gap.stop
    left, right = before[i-_ANCHOR:i], before[j:j+_ANCHOR]
    if len(left) != _ANCHOR or len(right) != _ANCHOR:
        return None
    if _unique(before, left) != i-_ANCHOR or _unique(before, right) != j:
        return None
    a, b = _unique(found, left), _unique(found, right)
    if a is None or b is None:
        return None
    a += _ANCHOR
    added = found[a:b]
    if not (j-i+5 <= len(added) <= (gap.end-gap.start)*4):
        return None
    if len(set(added)) < 6 or len(set(added)) < len(added)*0.45:
        return None
    # Every surviving token must still occur in order. Only a repeated
    # placeholder number may collapse, never a normal word or negation.
    old = before[i:j]
    if gap.numeric:
        old = [v for n, v in enumerate(old) if not n or old[n-1] != v]
    it = iter(added)
    if not all(word in it for word in old):
        return None
    numbers = [v for v in added if v[0].isdigit()]
    expected = [v for v in old if v[0].isdigit()]
    if expected and numbers[:len(expected)] != expected:
        return None
    # Do not accept another amount or a second number series when replacing
    # a numeric fragment. A single small count can occur in the missing speech.
    extra = numbers[len(expected):]
    if expected and extra and (len(extra) != 1 or not re.fullmatch("[1-9]", extra[0])):
        return None
    cloud_spans = list(_WORD.finditer(source))
    local_spans = list(_WORD.finditer(local))
    # Retain punctuation after the left anchor and before the right anchor
    # from just one version, without swallowing either anchor word.
    prefix = source[:cloud_spans[i].start()].rstrip()
    suffix = source[cloud_spans[j].start():]
    # Refuse a cut through a signed value, currency, fraction or hyphenated word.
    if any(re.search(r"[^\s.,!?:;…]", between) for between in (
            source[cloud_spans[i-1].end():cloud_spans[i].start()],
            source[cloud_spans[j-1].end():cloud_spans[j].start()],
            local[local_spans[a-1].end():local_spans[a].start()],
            local[local_spans[b-1].end():local_spans[b].start()])):
        return None
    insert = local[local_spans[a].start():local_spans[b].start()].strip()
    if not insert or ve._REFUSAL.search(insert) or ve.transform_requested(insert):
        return None
    if re.search(r"[+−–—-]\s*\d", insert):
        return None
    if expected and extra and re.search(
            r"\b" + extra[0] + r"\s*(?:%|[$€₽]|евро|руб\w*|доллар\w*)", insert, re.I):
        return None
    if prefix.endswith((".", "!", "?")) and insert[0].islower():
        insert = insert[0].upper() + insert[1:]
    if suffix[0].isupper() and insert[-1].isalnum() and prefix.endswith((".", "!", "?")):
        insert += "."
    return prefix + " " + insert + " " + suffix


def window(wav, gap):
    with wave.open(io.BytesIO(wav), "rb") as f:
        if (f.getnchannels(), f.getsampwidth(), f.getframerate()) != (1, 2, 16000):
            raise ValueError("unexpected recording format")
        f.setpos(int(gap.start * 16000))
        data = f.readframes(round((gap.end-gap.start) * 16000))
    out = io.BytesIO()
    with wave.open(out, "wb") as f:
        f.setparams((1, 2, 16000, 0, "NONE", ""))
        f.writeframes(data)
    return out.getvalue()


def transcribe(root, wav, gap):
    worker = ve.WhisperLocal(root, lambda _: None, recovery=True)
    model = next((m for m in ("large-v3-turbo-q5_0", "small", "base")
                  if worker.is_installed(m)), None)
    if not model:
        return ""
    try:
        return worker.transcribe(window(wav, gap), model, "ru")
    finally:
        worker.stop()
