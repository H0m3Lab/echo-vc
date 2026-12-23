"""Echo-VC: split a long text into pieces the voice model reads well (one shared rule, used by the server).

A voice model sounds best on a few sentences at a time; very long input makes it rush, skip or repeat. The text
is split at paragraph breaks, then at sentence ends, and sentences are packed into pieces of up to MAX_CHARS.
A sentence longer than that is split at a comma/semicolon/colon/dash, and as a last resort between words.
Each piece remembers whether a paragraph ended after it (a longer pause when the audio is joined).

Mood tags: "[excited]" (or another mood below) reads what follows with that mood's reference recording, until the next
tag or the end of the paragraph; "[calm]" or "[/excited]" goes back to calm sooner. Tags are never read aloud; a word in
brackets that is not a mood stays text. A piece never mixes two moods.
"[pause 2s]" adds that many seconds of silence ("[pause]" = 1 s, "[pause 1.5s]" works), "[breath]" half a second; neither
changes the mood, several in a row add up (at most MAX_GAP seconds in one place).
"""
from __future__ import annotations

import re

MAX_CHARS = 400
MOODS = ("calm", "teaching", "excited", "question", "serious", "story", "preaching")
ALIASES = {"questions": "question", "heartfelt": "serious", "storytelling": "story", "emphasis": "preaching"}
GAPS = {"pause": 1.0, "breath": 0.5}   # seconds of extra silence
MAX_GAP = 10.0
# "[excited]", "[/excited]", "[pause 2s]" (a number only counts for pause / breath)
TAG = re.compile(r"\[\s*(/?)\s*([A-Za-z]+)(?:\s*(\d{1,3}(?:\.\d+)?)\s*(?:s|secs?|seconds?)?)?\s*\]", re.I)
# a dot after these is not a sentence end ("Dr. Smith", "e.g. this")
ABBREV = {"mr", "mrs", "ms", "dr", "st", "jr", "sr", "prof", "vs", "etc", "e.g", "i.e", "no", "vol", "ch", "fig",
          "mt", "ft", "approx", "dept", "inc", "ltd", "co", "gen", "rev", "sgt", "capt", "lt", "col", "u.s", "a.m", "p.m"}
# End marks (Latin and Chinese/Japanese), closing quotes or brackets, then a space.
SENT_END = re.compile(r"([.!?…。！？]+[\"'”’)\]]*)(\s+)")
# Where a too-long sentence may be cut: after a comma-like mark, or before a dash.
SOFT = re.compile(r"(?<=[,;:—–，、])\s+|\s+(?=[—–-]\s)")


# --- Cutting sentences ---
# One paragraph -> its sentences, without cutting after abbreviations, initials or list numbers.
# Proven: tests/test_server.py "no split after Dr./Mr.".
def sentences(par: str) -> list[str]:
    out, start = [], 0
    for m in SENT_END.finditer(par):
        before = par[start:m.start()].split()
        last = (before[-1] if before else "").lower().rstrip(".")
        if m.group(1) == "." and (last in ABBREV or re.fullmatch(r"[a-z]", last) or re.fullmatch(r"\d+", last)
                                  and m.end() < len(par) and par[m.end()].islower()):
            continue   # "Dr.", "J. Smith", "3. item" before a small letter
        out.append(par[start:m.end(1)].strip())
        start = m.end()
    tail = par[start:].strip()
    if tail:
        out.append(tail)
    return [s for s in out if s]


# Proven: tests/test_server.py "one huge sentence is split between words", "no spaces at all (some scripts) still
# split".
def hard_split(s: str, limit: int) -> list[str]:
    """A too-long sentence: split at soft punctuation, then between words, then (no spaces at all) every limit."""
    parts, cur = [], ""
    for piece in SOFT.split(s):
        piece = piece.strip()
        if not piece:
            continue
        if len(piece) > limit:
            if cur:
                parts.append(cur)
                cur = ""
            words, w = piece.split(), ""
            for word in words:
                while len(word) > limit:   # one "word" longer than a piece (no spaces: some scripts, URLs)
                    if w:
                        parts.append(w)
                        w = ""
                    parts.append(word[:limit])
                    word = word[limit:]
                if w and len(w) + 1 + len(word) > limit:
                    parts.append(w)
                    w = word
                else:
                    w = f"{w} {word}".strip()
            if w:
                parts.append(w)
            continue
        if cur and len(cur) + 1 + len(piece) > limit:
            parts.append(cur)
            cur = piece
        else:
            cur = f"{cur} {piece}".strip()
    if cur:
        parts.append(cur)
    return parts


# --- Tags ---
# The mood a tag word stands for (aliases included), or None when it is plain text.
def mood_of(word: str) -> str | None:
    w = word.lower()
    w = ALIASES.get(w, w)
    return w if w in MOODS else None


def mood_parts(par: str) -> list[tuple[str, str, float]]:
    """One paragraph -> [(mood, text, extra silence after it)] in order; starts calm, mood tags switch, [pause] and
    [breath] add silence, tags removed. Silence before any text is dropped."""
    out, mood, pos, gap = [], "calm", 0, 0.0
    def close(end):
        nonlocal gap
        text = re.sub(r"\s+", " ", par[pos:end]).strip()
        if text:
            out.append([mood, text, 0.0])
    for m in TAG.finditer(par):
        word, num = m.group(2).lower(), m.group(3)
        if word in GAPS:   # "[/pause]" means nothing: just removed
            close(m.start())
            if out and not m.group(1):
                secs = float(num) if num and word == "pause" else GAPS[word]
                out[-1][2] = round(min(MAX_GAP, out[-1][2] + secs), 2)
            pos = m.end()
            continue
        if num:
            continue   # "[excited 2]": not a tag, just text
        new = mood_of(word)
        if not new:
            continue   # [Music], [sic]: just text
        close(m.start())
        mood = "calm" if m.group(1) else new
        pos = m.end()
    close(len(par))
    return [tuple(x) for x in out]


# The moods a text needs, so the server can check that the voice has a recording for each.
def moods_used(chunks: list[dict]) -> list[str]:
    return sorted({c.get("mood", "calm") for c in chunks})


def unknown_tags(text: str) -> list[str]:
    """One-word [brackets] that are not moods (probably a typo; they are read aloud)."""
    bad = {m.group(0) for m in TAG.finditer(text)
           if (m.group(3) and m.group(2).lower() != "pause") or (not m.group(3) and m.group(2).lower() not in GAPS and not mood_of(m.group(2)))}
    # "[pause 1,5s]", "[pause 2 minutes]": meant as a pause but not understood, so read aloud
    bad |= {m.group(0) for m in re.finditer(r"\[\s*(?:pause|breath)\b[^\]]{0,30}\]", text, re.I) if not TAG.fullmatch(m.group(0))}
    return sorted(bad)


# --- The whole job: text -> pieces ---
# Proven: tests/test_server.py "text kept in order, nothing lost", "chunks never empty and <= 400 chars".
def chunk(text: str, limit: int = MAX_CHARS) -> list[dict]:
    """[{"text": ..., "pause": "s" | "p", "mood": ..., "gap": extra seconds (only when > 0)}]: "p" = a paragraph ends
    after this piece. Never an empty piece."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[​-‏‪-‮⁦-⁩﻿]", "", text)   # invisible/direction marks
    pars = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\n\s*\n", text)]
    out: list[dict] = []
    for par in (p for p in pars if p):
        before = len(out)
        # a paragraph that is only "[pause 3s]": silence after the last piece. "[Music]" is no tag of ours: read aloud
        if out and not mood_parts(par):
            for _, _, g in mood_parts("x " + par):
                out[-1]["gap"] = round(min(MAX_GAP, out[-1].get("gap", 0) + g), 2)
            continue
        for mood, part_text, gap in mood_parts(par):
            pieces: list[str] = []
            for s in sentences(part_text):
                for part in (hard_split(s, limit) if len(s) > limit else [s]):
                    if pieces and len(pieces[-1]) + 1 + len(part) <= limit:   # whole sentences, packed up to the limit
                        pieces[-1] = f"{pieces[-1]} {part}"
                    else:
                        pieces.append(part)
            out += [{"text": p, "pause": "s", "mood": mood} for p in pieces]
            if gap and pieces:
                out[-1]["gap"] = gap
        if len(out) > before:
            out[-1]["pause"] = "p"
    return out
