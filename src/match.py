"""Track matching between Spotify exports and Traktor collection entries.

The scoring is deliberately forgiving: Spotify titles carry remix/feat
annotations that DJ libraries usually strip, artist lists differ by order and
separators, and Unicode gets mangled in file names.  A pair must pass a
threshold on a weighted score of title + artist similarity (plus duration when
both sides have it).

Two-stage pipeline:

1. *Candidate generation* uses a shared token index.  Tokens are taken from
   the title and the artist, because DJ file titles are often
   ``Artist - Title`` while Spotify exports only carry the bare title (or the
   reverse).  Tokens that appear across too much of the library are pruned.
2. Every candidate pair is scored (title + artist + optional duration) and
   assigned greedily best-first, 1:1.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from parse import SpotifyTrack, TraktorTrack

# ---------------------------------------------------------------------------
# tuning
# ---------------------------------------------------------------------------

DURATION_SCALE = 12.0  # a 12 s difference counts as a full mismatch
MIN_SCORE = 0.72       # minimum weighted score for a match
MIN_TITLE = 0.60       # minimum title similarity for a match
TOKEN_DOC_FREQ_LIMIT = 120

# words that carry no identifying power on their own in a song title
_STOP = {
    "the", "a", "an", "and", "or", "of", "in", "on", "to", "for", "with", "feat", "ft",
    "remix", "mix", "edit", "version", "original", "extended", "radio", "vip", "official",
    "video", "audio", "lyrics", "visualizer", "prod", "free", "download", "track",
}

# ---------------------------------------------------------------------------
# normalisation
# ---------------------------------------------------------------------------

_FEAT = re.compile(r"\s*(?:feat\.?|ft\.?|featuring)\s+.*$", re.I)
_BRACKETS = re.compile(r"[\(\[\{].*?[\)\]\}]")
_NON_WORD = re.compile(r"[^a-z0-9]+")
# artist separators: "A, B", "A & B", "A / B", "A x B" (the x only between two
# words of 2+ chars so names ending in a single letter like "Artist X" survive)
_ARTIST_SEP = re.compile(
    r"\s*(?:,|;|/|\+|&|\bfeat\.?\b|\bft\.?\b|\bwith\b|\band\b|\bvs\.?\b)\s*"
    r"|(?<=\w{2})\s+x\s+(?=\w{2})",
    re.I,
)


def fold(text: str) -> str:
    """Lowercase, strip accents, unify quotes/dashes, collapse whitespace."""
    if not text:
        return ""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.replace("\u2019", "'").replace("\u2018", "'")
    text = text.replace("\u2013", "-").replace("\u2014", "-")
    text = text.replace("\u00a0", " ")
    return re.sub(r"\s+", " ", text).strip().lower()


def title_key(text: str) -> str:
    text = fold(text)
    text = _FEAT.sub("", text)
    return _NON_WORD.sub(" ", text).strip()


def title_base(text: str) -> str:
    """Title without anything in brackets / after a dash - weak fallback."""
    text = fold(text)
    text = _FEAT.sub("", text)
    text = _BRACKETS.sub(" ", text)
    text = re.split(r"\s+-\s+", text)[0]
    return _NON_WORD.sub(" ", text).strip()


_ARTIST_NOISE = {"artist", "music", "dj", "official", "the", "and", "feat", "ft"}

# "A x B" collaboration marker: keep it from mangling names ending in a single
# letter ("Artist X"), so it only counts when between two real words.
_ARTIST_SEP_COLLAB = re.compile(r"(?<=\w)\s+x\s+(?=\w)", re.I)


def artist_tokens(text: str) -> set[str]:
    text = fold(text)
    text = _FEAT.sub("", text)
    parts = [p for p in _ARTIST_SEP.split(text) if p and p.strip()]
    tokens: set[str] = set()
    for part in parts:
        part = _NON_WORD.sub(" ", part).strip()
        if not part:
            continue
        if part.startswith("the "):
            part = part[4:]
        tokens.add(part)
    return tokens


def _sim(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def _artist_words(tokens: set[str]) -> set[str]:
    return {w for t in tokens for w in t.split() if w not in _ARTIST_NOISE}


def artist_similarity(left: set[str], right: set[str]) -> float:
    """Best pairwise overlap between two artist-token sets."""
    if not left or not right:
        return 0.0
    best = 0.0
    for a in left:
        for b in right:
            if a == b:
                return 1.0
            # a shorter artist name contained in a longer one ("Friction" in
            # "Friction & Camo") is a strong hint, but only when it is a whole
            # word and long enough to not be noise
            if (len(a) >= 4 and a in b.split()) or (len(b) >= 4 and b in a.split()):
                best = max(best, 0.9)
            else:
                best = max(best, _sim(a, b))
    # Multi-word names that only share a generic word score high by ratio
    # ("artist x" vs "artist y"); fall back to the non-noise words so the
    # distinguishing part decides.
    if best > 0.6:
        lw, rw = _artist_words(left), _artist_words(right)
        if lw or rw:
            if lw and rw:
                shared = lw & rw
                best = min(best, max(_sim(" ".join(sorted(lw)), " ".join(sorted(rw))),
                                     0.6 + 0.4 * len(shared) / max(len(lw), len(rw)) if shared else 0.0))
            else:
                # one side has no distinctive words left: can't judge by ratio
                best = min(best, 0.6)
    return best


def title_similarity(a: str, b: str) -> float:
    full = _sim(title_key(a), title_key(b))
    base = _sim(title_base(a), title_base(b))
    return max(full, base * 0.92)


def split_title_dash(text: str) -> tuple[str, str] | None:
    """``"Artist - Title"`` -> (left, right) on the folded text, else None."""
    folded = fold(text)
    if " - " not in folded:
        return None
    left, right = folded.split(" - ", 1)
    return left.strip(), right.strip()


# ---------------------------------------------------------------------------
# scoring
# ---------------------------------------------------------------------------

@dataclass
class Candidate:
    spotify_index: int
    traktor_index: int
    score: float
    title_sim: float
    artist_sim: float
    duration_sim: float


def score_pair(spotify_title: str, spotify_artist: str, spotify_seconds: float,
               traktor_title: str, traktor_artist: str, traktor_seconds: float
               ) -> tuple[float, float, float, float]:
    """Score how likely the two entries are the same track.

    Returns ``(score, title_sim, artist_sim, duration_sim)``.

    Beyond comparing title with title and artist with artist, ``Artist - Title``
    forms are split: the part that matches the other side's title is used as
    the title and the other part counts as an artist token.  That is what
    makes ``"Artist A - Alpha"`` (file title) match
    ``title="Alpha", artist="Artist A"`` and vice versa.
    """
    t_sim = title_similarity(traktor_title, spotify_title)
    a_sim = artist_similarity(artist_tokens(traktor_artist), artist_tokens(spotify_artist))

    # -- symmetric "Artist - Title" understanding ---------------------------
    def combined(title_with_dash: str, other_title: str, other_artist: str
                 ) -> tuple[float, float] | None:
        """Compare a ``Artist - Title`` title against the other side.

        Either half can be the title: ``Artist - Title`` puts it on the
        right, while ``Title - Remixer`` puts it on the left.  Returns
        ``(title_sim, artist_sim)`` for the best orientation, or None when
        neither half looks like the other title.
        """
        parts = split_title_dash(title_with_dash)
        if parts is None:
            return None
        left, right = parts
        other_tokens = artist_tokens(other_artist)
        best: tuple[float, float, float] | None = None
        for cand_title, cand_artist in ((right, left), (left, right)):
            ts = max(
                _sim(title_key(cand_title), title_key(other_title)),
                _sim(title_base(cand_title), title_base(other_title)),
            )
            if ts < MIN_TITLE:
                continue
            asym = artist_similarity(artist_tokens(cand_artist), other_tokens)
            total = 0.55 * ts + 0.30 * asym
            if best is None or total > best[0]:
                best = (total, ts, asym)
        return None if best is None else (best[1], best[2])

    for title_with_dash, other_title, other_artist in (
        (spotify_title, traktor_title, traktor_artist),
        (traktor_title, spotify_title, spotify_artist),
    ):
        got = combined(title_with_dash, other_title, other_artist)
        if got is not None and 0.55 * got[0] + 0.30 * got[1] > 0.55 * t_sim + 0.30 * a_sim:
            t_sim = max(t_sim, got[0])
            a_sim = max(a_sim, got[1])

    d_sim = 0.5
    if spotify_seconds and traktor_seconds:
        diff = abs(traktor_seconds - spotify_seconds)
        d_sim = max(0.0, 1.0 - diff / DURATION_SCALE)
    score = 0.55 * t_sim + 0.30 * a_sim + 0.15 * d_sim
    return score, t_sim, a_sim, d_sim


# ---------------------------------------------------------------------------
# candidate index
# ---------------------------------------------------------------------------

def _tokens(text: str) -> list[str]:
    return [tok for tok in title_key(text).split() if len(tok) >= 3 and tok not in _STOP]


def _short_tokens(text: str) -> list[str]:
    """2-letter words that _tokens drops ("Dr No", "Go", "Oh").

    Only used as a *fallback* candidate key, so a title made of short words
    still finds its library entries.
    """
    return [tok for tok in title_key(text).split() if len(tok) == 2]


def _query_tokens(spotify_title: str, spotify_artist: str) -> set[str]:
    toks: set[str] = set()
    for text in (spotify_title, f"{spotify_artist} {spotify_title}", title_base(spotify_title)):
        toks.update(_tokens(text))
    return toks


@dataclass
class TitleIndex:
    """Token index over the candidate list, shared by all queries."""

    tracks: list[TraktorTrack]
    seconds: list[float]
    token: dict[str, list[int]] = field(default_factory=dict)
    short_token: dict[str, list[int]] = field(default_factory=dict)

    def candidates(self, spotify_title: str, spotify_artist: str) -> list[int]:
        hits: list[int] = []
        seen: set[int] = set()
        for tok in _query_tokens(spotify_title, spotify_artist):
            for j in self.token.get(tok, ()):
                if j not in seen:
                    seen.add(j)
                    hits.append(j)
        if not hits:
            # titles made only of short/stop words ("Dr No") have no normal
            # token: fall back to the 2-letter words, and finally to the whole
            # candidate list (usually a few dozen to a few hundred entries)
            shorts: set[str] = set()
            for text in (spotify_title, title_base(spotify_title),
                         f"{spotify_artist} {spotify_title}"):
                shorts.update(_short_tokens(text))
            for tok in shorts:
                for j in self.short_token.get(tok, ()):
                    if j not in seen:
                        seen.add(j)
                        hits.append(j)
            if not hits:
                hits = list(range(len(self.tracks)))
        return hits


def build_title_index(candidates: list[TraktorTrack],
                      seconds: list[float] | None = None) -> TitleIndex:
    if seconds is None:
        seconds = [tr.playtime for tr in candidates]
    postings: dict[str, list[int]] = {}
    short_postings: dict[str, list[int]] = {}
    for j, tr in enumerate(candidates):
        # index both the title and the artist: the artist field may be empty
        # while the title is "Artist - Title", and vice versa
        words = set(_tokens(tr.title)) | set(_tokens(tr.artist))
        for tok in words:
            postings.setdefault(tok, []).append(j)
        for tok in set(_short_tokens(tr.title)) | set(_short_tokens(tr.artist)):
            short_postings.setdefault(tok, []).append(j)
    limit = max(TOKEN_DOC_FREQ_LIMIT, len(candidates) // 10)
    postings = {tok: js for tok, js in postings.items() if len(js) <= limit}
    # short words are only a fallback: allow a generous posting limit
    short_limit = max(400, len(candidates) // 2)
    short_postings = {tok: js for tok, js in short_postings.items() if len(js) <= short_limit}
    return TitleIndex(tracks=candidates, seconds=seconds, token=postings,
                      short_token=short_postings)


def match_tracks(spotify_tracks: list[SpotifyTrack], index: TitleIndex,
                 threshold: float = MIN_SCORE) -> dict[int, Candidate]:
    """Greedy best-first 1:1 assignment of Spotify tracks to library tracks.

    Returns ``{spotify_index: Candidate}`` for every matched Spotify track.
    """
    pool: list[Candidate] = []
    for i, sp in enumerate(spotify_tracks):
        for j in index.candidates(sp.title, sp.artist):
            tr = index.tracks[j]
            score, t_sim, a_sim, d_sim = score_pair(
                sp.title, sp.artist, 0.0,
                tr.title, tr.artist, index.seconds[j],
            )
            if score >= threshold and t_sim >= MIN_TITLE:
                pool.append(Candidate(i, j, score, t_sim, a_sim, d_sim))

    pool.sort(key=lambda c: (c.score, c.title_sim), reverse=True)
    used_sp: set[int] = set()
    used_cand: set[int] = set()
    result: dict[int, Candidate] = {}
    for c in pool:
        if c.spotify_index in used_sp or c.traktor_index in used_cand:
            continue
        used_sp.add(c.spotify_index)
        used_cand.add(c.traktor_index)
        result[c.spotify_index] = c
    return result
