"""
subtitle_cards.py - Unified word-level subtitle card builder shared by
/stickman (video shots) and /stickman-long (image shots).

Input: Whisper word timings in any of the shapes that exist in the repo
(see ``load_whisper_words``). Output: ``out/subtitle_cards.json``, a JSON array of

    {"id": 1, "clip_id": 3, "text": "you are sitting in the backseat of a car,",
     "start": 1.09, "end": 2.84,
     "words": [{"word": "you", "start": 1.14, "end": 1.26}, ...]}

Iron law: ``" ".join(w["word"] for w in words) == text`` for every card, because
``tools.subtitle_styles.render_card_overlays`` only uses the neural word timings
when ``len(card["words"]) == len(text.split())``.

Rules are the union of the two project implementations:
  * discipline ``master_english_with_bgm.py``: difflib script alignment (script text is
    the single source of truth, Whisper only supplies timing), pause split, sentence
    split, scored long-phrase split, min card length, next-card / clip-end clamps.
  * carsick ``build_subtitles.py``: single clause punctuation per card, conjunction
    break on wide cards, numeric token merging, number-word conversion, word end
    bridging (< 150 ms gap), pre/post roll.

Pipeline: ``group_words`` (where cards break) -> ``time_groups`` (when cards show).
``split_cards`` chains both for one word list; ``build_cards`` groups per shot and then
times every group of the project in one pass so cards never overlap across shots.
"""

from __future__ import annotations

import difflib
import glob
import json
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from PIL import Image, ImageDraw

from studio.manifest import Manifest, Shot, preroll_sec, resolve_asset_path
from studio.sentences import core_token, ends_sentence, is_title_prefix
from tools.subtitle_styles import DEFAULT_STYLE_ID, SubtitleStyle, get_style, load_font

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SENTENCE_END_CHARS = ".?!"
CLAUSE_PUNCT_CHARS = ",;:"
CLOSING_CHARS = "\"'”’)]"

# carsick: a card may break before one of these once it is already wide enough
CONJS = {"while", "that", "because", "before", "after", "where", "when", "which", "and", "but", "so"}
# discipline split_long scoring: never end a card on these / prefer starting one on these
DANGLING_WORDS = {"a", "an", "the", "of", "in", "on", "to", "into", "and", "or", "your", "my", "this",
                  "with", "right", "every", "busy", "cash", "metal", "back", "wide", "drop", "take"}
LEAD_IN_WORDS = {"without", "before", "with", "into", "where", "and", "but", "until", "inside",
                 "in", "to", "keeping", "toward", "taking", "right", "while", "when"}
CONJ_MIN_WORDS = 3
# _split_long: cutting between a title prefix and its name is worse than any balance gain
TITLE_CUT_PENALTY = 3.0
CONJ_MIN_WIDTH_PX = 450
MIN_WORD_SEC = 0.05          # a timed token never gets less than this
GHOST_CARD_SEC = 0.2         # cards shorter than this are reported (usually missing Whisper audio)

SMALL_NUMS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
    "ten": "10", "eleven": "11", "twelve": "12", "thirteen": "13",
    "fourteen": "14", "fifteen": "15", "sixteen": "16", "seventeen": "17",
    "eighteen": "18", "nineteen": "19", "twenty": "20", "thirty": "30",
    "forty": "40", "fifty": "50", "sixty": "60", "seventy": "70",
    "eighty": "80", "ninety": "90",
}
TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
ONES = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9}
# "one" is a pronoun far more often than a number in narration ("one of the", "no one")
DEFAULT_KEEP_NUMBER_WORDS = frozenset({"one"})

# Where a project keeps its Whisper output when manifest.audio.whisper_words is unset/missing
WHISPER_CANDIDATES = (
    "out/whisper_words.json",
    "whisper_words.json",
    "out/whisper_alignment_raw.json",
    "out/alignment/whisper_raw.json",
    "out/alignment",
)
DEFAULT_CARDS_FILE = os.path.join("out", "subtitle_cards.json")
# Per-clip TTS files start with a silence (adelay) that per-clip Whisper pins to 0.0.
# ``manifest.audio["tts_lead_sec"]`` declares the project's value; the SKILL / discipline
# value is 0.4 s (focused used 0.3), a flat whole-narration file has no lead.
TTS_LEAD_KEY = "tts_lead_sec"
DEFAULT_GROUPED_LEAD_SEC = 0.4
_PER_CLIP_FILE_RE = re.compile(r"^clip_?\d+$", re.IGNORECASE)

_GROUP_KEYS = ("pause_split_sec", "max_chars", "max_width_px", "max_punct", "conj_break", "conj_min_width_px", "merge_lead_chars")
_TIME_KEYS = ("pre_roll", "post_roll", "min_card_sec", "word_bridge_sec")

_NUM_CORE_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_NUM_CONT_RE = re.compile(r"[,.]\d+%?[,.;:!?]*")
_PERCENT_RE = re.compile(r"%[,.;:!?]*")
_HYPHEN_CONT_RE = re.compile(r"-[A-Za-z0-9][A-Za-z0-9-]*[,.;:!?]*")
_NUMBER_WORD_RE = re.compile(r"^([^A-Za-z0-9]*)([A-Za-z0-9-]+)([^A-Za-z0-9]*)$")
_ALNUM_RE = re.compile(r"[A-Za-z0-9]")


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

@dataclass
class Word:
    word: str
    start: float
    end: float
    clip_id: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {"word": self.word, "start": round(float(self.start), 3), "end": round(float(self.end), 3)}

    def copy(self) -> "Word":
        return Word(self.word, float(self.start), float(self.end), self.clip_id)


WordLike = Union[Word, Dict[str, Any]]
Span = Tuple[float, float]


def _as_word(item: WordLike, clip_id: Optional[int] = None) -> Word:
    if isinstance(item, Word):
        return item.copy()
    cid = item.get("clip_id", clip_id)
    return Word(str(item.get("word", "")), float(item.get("start", 0.0)), float(item.get("end", 0.0)),
                int(cid) if cid is not None else None)


def _as_words(items: Iterable[WordLike]) -> List[Word]:
    return [_as_word(w) for w in items]


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

def norm_token(tok: str) -> str:
    """Alignment key: lowercase alphanumerics plus % and apostrophe (discipline ``norm``)."""
    return re.sub(r"[^a-z0-9%']", "", tok.lower())


def _glue_bare_tokens(tokens: Sequence[str]) -> List[str]:
    """A display token with no letter or digit (",", "...", a lone quote) is glued to the
    previous token (or to the next one at the very start) so it never becomes its own
    karaoke word (``render_card_overlays`` highlights ``text.split()`` one by one)."""
    out: List[str] = []
    pending = ""
    for tok in tokens:
        if not any(ch.isalnum() for ch in tok):
            if out:
                out[-1] += tok
            else:
                pending += tok
            continue
        out.append(pending + tok)
        pending = ""
    if pending:
        if out:
            out[-1] += pending
        else:
            out.append(pending)
    return out


def _drop_comma_after_punct(m: "re.Match[str]") -> str:
    """"word. , Next" -> "word. Next". A period that does not end the sentence keeps its comma
    ("Dr., who", "7 a.m., then"); a real full stop still loses it ("No. , I left")."""
    word = m.group(1) + m.group(2)
    if m.group(2) == "." and not ends_sentence(word, m.group(3) or None):
        return word + ", "
    return word + " "


def sanitize_display_text(text: str) -> str:
    """Make script text safe for burning: strip inline Gemini 3.8 TTS vocal tags
    (<short pause>, <breath>, <sigh>, |backchannel|, etc.), convert em/en dashes and
    spaced hyphens to ", " (the repo forbids the em dash in anything written into a
    master), re-attach floating punctuation, and ensure no token is bare punctuation."""
    t = str(text or "")
    t = re.sub(r"<[a-zA-Z][^>]*>", " ", t)
    t = re.sub(r"\|[^|]+\|", " ", t)
    t = t.replace("\u2014", ", ").replace("\u2013", ", ")  # em dash, en dash
    t = re.sub(r"\s+-{1,2}\s+", ", ", t)
    t = re.sub(r"\s+([,;:.?!])", r"\1", t)  # "You sit , gritting" -> "You sit, gritting"
    t = re.sub(r"\s*,(\s*,)+", ",", t)
    t = re.sub(r",\s*([.?!;:])", r"\1", t)
    t = re.sub(r"(\S*?)([.?!;:])\s*,\s*(?=(\S*))", _drop_comma_after_punct, t)
    t = re.sub(r"^\s*,\s*", "", t)
    return " ".join(_glue_bare_tokens(t.split()))


def _sanitize_token(tok: str) -> str:
    """Token-level variant for Whisper words: only the dash rule and whitespace collapse
    (a leading comma such as ",000" must survive for ``merge_numeric_tokens``)."""
    t = str(tok or "").replace("\u2014", ", ").replace("\u2013", ", ")
    return re.sub(r"\s+", " ", t).strip()


def _core_token(tok: str) -> str:
    return tok.rstrip(CLOSING_CHARS)


def _ends_sentence(tok: str, next_tok: Optional[str] = None, prev_tok: Optional[str] = None) -> bool:
    """Sentence end per studio.sentences: "?"/"!" always; "Dr." never; ambiguous
    abbreviations ("U.S.", "a.m.", "No.") only when the next word is not lowercase/digit."""
    return ends_sentence(tok, next_tok, prev_tok)


def _bare_title(tok: str) -> bool:
    """"Dr." / "(Mrs." -> True; "Dr.," (a real clause break after the title) -> False."""
    return core_token(tok).endswith(".") and is_title_prefix(tok)


def _ends_clause(tok: str) -> bool:
    core = _core_token(tok)
    return bool(core) and core[-1] in CLAUSE_PUNCT_CHARS


def _char_weights(tokens: Sequence[str]) -> List[int]:
    return [max(1, len(re.sub(r"[^A-Za-z0-9]", "", t))) for t in tokens]


def _char_mass_split(tokens: Sequence[str], t0: float, t1: float) -> List[Span]:
    """Split [t0, t1] among tokens proportionally to their letter count."""
    weights = _char_weights(tokens)
    total = float(sum(weights))
    span = max(0.0, t1 - t0)
    out: List[Span] = []
    t = t0
    for i, wt in enumerate(weights):
        nxt = t1 if i == len(weights) - 1 else t + span * wt / total
        out.append((t, nxt))
        t = nxt
    return out


def _expand_multiword(words: List[Word]) -> List[Word]:
    """A token that carries whitespace (e.g. after dash sanitising) is split into
    several words sharing its time span by letter count, so text.split() == words."""
    out: List[Word] = []
    for w in words:
        parts = w.word.split()
        if not parts:
            continue
        if len(parts) == 1:
            out.append(Word(parts[0], w.start, w.end, w.clip_id))
            continue
        for p, (s, e) in zip(parts, _char_mass_split(parts, w.start, w.end)):
            out.append(Word(p, s, e, w.clip_id))
    return out


def _attach_bare_punct(words: List[Word]) -> List[Word]:
    """A token without any letter/digit ("%", ",", "...") is glued onto the previous word."""
    out: List[Word] = []
    for w in words:
        if not _ALNUM_RE.search(w.word) and out:
            out[-1].word += w.word
            out[-1].end = max(out[-1].end, w.end)
            continue
        out.append(w)
    return out


# ---------------------------------------------------------------------------
# Whisper loading (the shapes that exist in the repo)
# ---------------------------------------------------------------------------

def detect_whisper_form(obj: Any) -> str:
    """'openai' (dict with segments/words), 'grouped' (per-clip items with clip_id+words),
    'flat' (list of {word,start,end}), or 'unknown'."""
    if isinstance(obj, dict):
        if "clip_id" in obj and "words" in obj:
            return "grouped"
        if "words" in obj or "segments" in obj:
            return "openai"
        return "unknown"
    if isinstance(obj, list):
        if not obj:
            return "flat"
        first = obj[0]
        if isinstance(first, dict) and "clip_id" in first and "words" in first:
            return "grouped"
        if isinstance(first, dict) and "word" in first:
            return "flat"
    return "unknown"


def _read_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _load_whisper_object(path: str) -> Any:
    """A file, or a directory of per-clip files (focused ``out/alignment/clipNN.json``).

    In a directory only ``clip<N>.json`` files are read when any exist: the merged
    ``whisper_raw.json`` / ``whisper_verified_raw.json`` that sit next to them repeat every
    clip and would triple the words. Without such files every grouped json is read. A
    clip_id supplied twice keeps the first file and prints a warning."""
    if not os.path.isdir(path):
        return _read_json(path)
    files = sorted(glob.glob(os.path.join(path, "*.json")))
    per_clip = [p for p in files if _PER_CLIP_FILE_RE.match(os.path.splitext(os.path.basename(p))[0])]
    if per_clip:
        per_clip.sort(key=lambda p: (int(re.sub(r"\D", "", os.path.basename(p)) or 0), p))
        files = per_clip
    items: List[Any] = []
    seen: Dict[int, str] = {}
    for p in files:
        obj = _read_json(p)
        if detect_whisper_form(obj) != "grouped":
            continue
        for g in (obj if isinstance(obj, list) else [obj]):
            cid = int(g["clip_id"])
            if cid in seen:
                print(f"[!] duplicate clip_id {cid} in {os.path.basename(p)} (already from {seen[cid]}), skipped")
                continue
            seen[cid] = os.path.basename(p)
            items.append(g)
    if not items:
        raise ValueError(f"No per-clip whisper json (clip_id + words) found in directory {path}")
    return items


def _flat_words_from_openai(obj: Dict[str, Any]) -> List[Word]:
    raw = obj.get("words")
    if not raw:
        raw = [w for seg in obj.get("segments", []) for w in (seg.get("words") or [])]
    return [Word(str(w.get("word", "")).strip(), float(w["start"]), float(w["end"])) for w in raw or []]


def _grouped_times_are_absolute(groups: List[Dict[str, Any]], offsets: Dict[int, float]) -> bool:
    """Real files disagree with their own docs: discipline ``whisper_alignment_raw.json``
    stores absolute times although each item also carries ``offset``. Decide per file:
    if every group with offset > 0 already starts at/after its offset, times are absolute."""
    for g in groups:
        ws = g.get("words") or []
        if not ws:
            continue
        if any("local_start" in w for w in ws):
            return True
        off = offsets.get(int(g["clip_id"]), 0.0)
        if off <= 0.01:
            continue
        if min(float(w["start"]) for w in ws) < off - 0.05:
            return False
    return True


def load_whisper_words(
    path_or_obj: Union[str, Dict[str, Any], List[Any]],
    *,
    clip_offsets: Optional[Dict[int, float]] = None,
    times: str = "auto",
) -> List[Word]:
    """Load Whisper word timings into a flat, absolute-time ``Word`` list.

    Shapes:
      1. OpenAI whisper output ``{"segments": [...], "words": [...]}``: top-level ``words``
         preferred, else ``segments[].words`` (tokens stripped).
      2. Per-clip groups ``[{"clip_id", "offset", "words": [{"word","start","end"}]}]``
         (also a single such dict, or a directory of them). Word times may be relative to
         the clip (absolute = offset + start) or already absolute; ``times="auto"`` detects
         it per file, ``"relative"`` / ``"absolute"`` force it. ``clip_offsets`` (clip_id ->
         seconds, e.g. shot.start_sec) supplies the offset of groups that carry none; a
         group's own ``offset`` is never overridden. Returned words carry ``clip_id``.
      3. Focused ``out/alignment/*.json``: words with ``local_start/local_end`` and absolute
         ``start/end``; the absolute pair is used.
      4. Flat ``[{"word","start","end"}]``.
    Dashes inside tokens become ", " and bare punctuation tokens are glued to the previous word.
    """
    if times not in ("auto", "relative", "absolute"):
        raise ValueError("times must be auto | relative | absolute")
    obj = _load_whisper_object(path_or_obj) if isinstance(path_or_obj, str) else path_or_obj
    form = detect_whisper_form(obj)

    if form == "openai":
        words = _flat_words_from_openai(obj)
    elif form == "flat":
        words = [Word(str(w.get("word", "")).strip(), float(w["start"]), float(w["end"])) for w in obj]
    elif form == "grouped":
        groups = obj if isinstance(obj, list) else [obj]
        offsets: Dict[int, float] = {}
        for g in groups:
            cid = int(g["clip_id"])
            own = g.get("offset")
            if own is not None and own != "":
                off = float(own)
            elif clip_offsets and cid in clip_offsets:
                off = float(clip_offsets[cid])
            else:
                off = 0.0
            offsets[cid] = off
        if times == "auto":
            absolute = _grouped_times_are_absolute(groups, offsets)
        else:
            absolute = times == "absolute"
        words = []
        for g in groups:
            cid = int(g["clip_id"])
            shift = 0.0 if absolute else offsets[cid]
            for w in g.get("words") or []:
                words.append(Word(str(w.get("word", "")).strip(), float(w["start"]) + shift,
                                  float(w["end"]) + shift, cid))
    else:
        raise ValueError("Unrecognised whisper json shape (expected openai dict, per-clip groups or flat word list)")

    cleaned = [Word(_sanitize_token(w.word), w.start, w.end, w.clip_id) for w in words]
    cleaned = [w for w in cleaned if w.word]
    for w in cleaned:
        if w.end < w.start:
            w.end = w.start
    return _attach_bare_punct(_expand_multiword(cleaned))


# ---------------------------------------------------------------------------
# Token normalisation
# ---------------------------------------------------------------------------

def merge_numeric_tokens(words: Sequence[WordLike]) -> List[Word]:
    """Re-join numbers Whisper splits across tokens:
    "300" + ",000" -> "300,000"; "99" + ".9" + "%" -> "99.9%"; "25" + ".8%" -> "25.8%";
    a standalone "%" (optionally followed by punctuation) joins the preceding number."""
    src = _as_words(words)
    out: List[Word] = []
    i = 0
    while i < len(src):
        cur = src[i].copy()
        j = i + 1
        while j < len(src) and _NUM_CORE_RE.fullmatch(cur.word):
            nxt = src[j].word
            if _NUM_CONT_RE.fullmatch(nxt) or _PERCENT_RE.fullmatch(nxt):
                cur.word += nxt
                cur.end = max(cur.end, src[j].end)
                j += 1
                continue
            break
        out.append(cur)
        i = j
    return out


def merge_hyphen_tokens(words: Sequence[WordLike]) -> List[Word]:
    """Whisper splits hyphenated words as "full" + "-scale"; glue the "-xxx" piece back on
    when the previous token ends in a letter or digit."""
    out: List[Word] = []
    for w in _as_words(words):
        if out and _HYPHEN_CONT_RE.fullmatch(w.word) and _ALNUM_RE.match(out[-1].word[-1]):
            out[-1].word += w.word
            out[-1].end = max(out[-1].end, w.end)
            continue
        out.append(w)
    return out


def convert_number_word(token: str, keep: Iterable[str] = DEFAULT_KEEP_NUMBER_WORDS) -> str:
    """thirty -> 30, twenty-five -> 25, keeping surrounding punctuation (carsick logic)."""
    m = _NUMBER_WORD_RE.match(token)
    if not m:
        return token
    lead, core, trail = m.groups()
    low = core.lower()
    keep_set = set(keep or ())
    if low in SMALL_NUMS and low not in keep_set:
        return lead + SMALL_NUMS[low] + trail
    if "-" in low:
        parts = low.split("-")
        if len(parts) == 2 and parts[0] in TENS and parts[1] in ONES:
            return lead + str(TENS[parts[0]] + ONES[parts[1]]) + trail
    return token


def convert_number_words(words: Sequence[WordLike], keep: Iterable[str] = DEFAULT_KEEP_NUMBER_WORDS) -> List[Word]:
    out = []
    for w in _as_words(words):
        w.word = convert_number_word(w.word, keep)
        out.append(w)
    return out


def normalize_whisper_tokens(words: Sequence[WordLike], *, numbers: bool = True) -> List[Word]:
    """No-script display path: numeric merge, hyphen merge, then number words to digits."""
    out = merge_hyphen_tokens(merge_numeric_tokens(words))
    return convert_number_words(out) if numbers else out


# ---------------------------------------------------------------------------
# Script alignment (script text is the SSOT, Whisper supplies time)
# ---------------------------------------------------------------------------

def _align_block(a: Sequence[str], b: Sequence[Word]) -> List[Optional[Span]]:
    """Time a difflib 'replace' block. Greedy from the left: exact token, one script token
    == 2..3 joined Whisper tokens (backseat / back seat), 2..3 joined script tokens == one
    Whisper token; the remainder shares the remaining Whisper span by letter count.
    Script tokens left without any Whisper token stay None (filled from neighbours)."""
    n, m = len(a), len(b)
    res: List[Optional[Span]] = [None] * n
    bn = [norm_token(w.word) for w in b]
    i = j = 0
    while i < n and j < m:
        if a[i] and a[i] == bn[j]:
            res[i] = (b[j].start, b[j].end)
            i += 1
            j += 1
            continue
        matched = False
        for k in (2, 3):
            if j + k <= m and a[i] and a[i] == "".join(bn[j:j + k]):
                res[i] = (b[j].start, b[j + k - 1].end)
                i += 1
                j += k
                matched = True
                break
        if matched:
            continue
        for k in (2, 3):
            if i + k <= n and bn[j] and "".join(a[i:i + k]) == bn[j]:
                res[i:i + k] = _char_mass_split(a[i:i + k], b[j].start, b[j].end)
                i += k
                j += 1
                matched = True
                break
        if matched:
            continue
        break
    if i < n and j < m:
        res[i:n] = _char_mass_split(a[i:n], b[j].start, b[m - 1].end)
    return res


def _fill_untimed(tokens: Sequence[str], timed: List[Optional[Span]]) -> List[str]:
    """Give every still-untimed script token a span. A run between timed neighbours shares
    the gap; when the gap is too small the run borrows from the previous timed token
    (letter-count split of that token's span), so words never run backwards.
    Returns warnings for runs that had no real audio to sit in."""
    warnings: List[str] = []
    n = len(tokens)
    i = 0
    while i < n:
        if timed[i] is not None:
            i += 1
            continue
        k = i
        while k < n and timed[k] is None:
            k += 1
        run = k - i
        prev = timed[i - 1] if i > 0 else None
        nxt = timed[k] if k < n else None
        need = MIN_WORD_SEC * run
        starving = False
        if prev is None and nxt is None:
            spans = _char_mass_split(tokens[i:k], 0.0, 0.3 * run)
        elif prev is not None and nxt is not None and nxt[0] - prev[1] >= need:
            spans = _char_mass_split(tokens[i:k], prev[1], nxt[0])
        elif prev is None:
            if nxt[0] >= need:
                spans = _char_mass_split(tokens[i:k], max(0.0, nxt[0] - 0.3 * run), nxt[0])
            else:
                pieces = _char_mass_split(list(tokens[i:k]) + [tokens[k]], nxt[0], nxt[1])
                spans, timed[k] = pieces[:-1], pieces[-1]
                starving = True
        elif nxt is None:
            spans = _char_mass_split(tokens[i:k], prev[1], prev[1] + 0.3 * run)
        else:
            window_end = max(prev[1], nxt[0])
            pieces = _char_mass_split([tokens[i - 1]] + list(tokens[i:k]), prev[0], window_end)
            timed[i - 1], spans = pieces[0], pieces[1:]
            starving = window_end - prev[0] < need * 2
        for m, (s, e) in enumerate(spans):
            timed[i + m] = (s, max(e, s))
        if starving and run >= 2:
            at = spans[0][0]
            warnings.append(f"{run} script words have no Whisper audio near {at:.2f}s: "
                            f"{' '.join(tokens[i:k])[:70]!r} (Whisper dropped them; re-run or fix by hand)")
        i = k
    return warnings


def align_script_to_words(script_text: Union[str, Sequence[str]], words: Sequence[WordLike]) -> List[Word]:
    """difflib alignment of script tokens onto Whisper words (discipline ``map_display_words``,
    plus compound-word and letter-count handling inside mismatched blocks).
    Display tokens come from the script (a string is sanitised and split; a token list is
    used as is); times come from the matched Whisper words. Extra Whisper words are dropped;
    script tokens Whisper never heard are timed from their neighbours (see ``_fill_untimed``)."""
    tokens = sanitize_display_text(script_text).split() if isinstance(script_text, str) else list(script_text)
    if not tokens:
        return []
    ref = _as_words(words)
    if not ref:
        raise ValueError("align_script_to_words: no whisper words to align against")

    a = [norm_token(t) for t in tokens]
    b = [norm_token(w.word) for w in ref]
    timed: List[Optional[Span]] = [None] * len(tokens)
    clip: List[Optional[int]] = [None] * len(tokens)

    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            for k in range(i2 - i1):
                timed[i1 + k] = (ref[j1 + k].start, ref[j1 + k].end)
                clip[i1 + k] = ref[j1 + k].clip_id
        elif op == "replace":
            spans = _align_block(a[i1:i2], ref[j1:j2])
            for k, sp in enumerate(spans):
                if sp is not None:
                    timed[i1 + k] = sp
                    clip[i1 + k] = ref[j1].clip_id
        # "delete": script tokens without audio, filled below; "insert": extra Whisper words, dropped

    for msg in _fill_untimed(tokens, timed):
        print(f"[!] align: {msg}")
    for i in range(len(tokens)):
        if clip[i] is None:
            clip[i] = clip[i - 1] if i > 0 else next((c for c in clip if c is not None), None)

    out: List[Word] = []
    for tok, (s, e), c in zip(tokens, timed, clip):
        out.append(Word(tok, round(s, 3), round(max(e, s + MIN_WORD_SEC), 3), c))
    return _clamp_pause_stretched_words(out)


def _clamp_pause_stretched_words(words: List[Word]) -> List[Word]:
    """Fix Whisper DTW attention drift across internal sentence pauses (e.g. `. <short pause>`).

    When two sentences are separated by a silent pause (`0.4s-0.8s`), Whisper's DTW often
    either pulls the next sentence's first word `start` backwards into the silence, or drags
    the previous sentence's final word `end` forwards into the silence. Clamping both sides
    to natural spoken durations preserves the acoustic gap and keeps subtitle cards locked
    to actual vocal onset/offset.
    """
    n = len(words)
    if n < 2:
        return words
    for i, w in enumerate(words):
        prev_w = words[i - 1].word if i > 0 else None
        next_w = words[i + 1].word if i + 1 < n else None
        n_chars = max(1, len(re.sub(r"[^A-Za-z0-9]", "", w.word)))

        # 1. Sentence-final word before a following sentence: prevent DTW tail drag into silence
        if i + 1 < n and _ends_sentence(w.word, next_w, prev_w):
            max_tail = min(0.75, max(0.42, 0.065 * n_chars + 0.20))
            if w.end - w.start > max_tail + 0.15:
                w.end = round(w.start + max_tail, 3)

        # 2. Sentence-initial word after a sentence boundary: prevent DTW onset pullback into silence
        if i > 0 and i + 1 < n:
            prev2_w = words[i - 2].word if i >= 2 else None
            if _ends_sentence(words[i - 1].word, w.word, prev2_w):
                max_onset = min(0.65, max(0.35, 0.060 * n_chars + 0.15))
                if w.end - w.start > max_onset + 0.15:
                    clamped_start = round(w.end - max_onset, 3)
                    if clamped_start >= words[i - 1].end:
                        w.start = clamped_start
    return words


# ---------------------------------------------------------------------------
# Pixel measurement (same font the renderer uses)
# ---------------------------------------------------------------------------

_STYLE_CACHE: Dict[str, SubtitleStyle] = {}
_MEASURE_CACHE: Dict[Tuple[str, str], int] = {}
_DRAW = ImageDraw.Draw(Image.new("RGBA", (4, 4)))


def _style(style_id: Optional[str]) -> SubtitleStyle:
    key = (style_id or DEFAULT_STYLE_ID).strip().lower()
    if key not in _STYLE_CACHE:
        _STYLE_CACHE[key] = get_style(key)
    return _STYLE_CACHE[key]


def measure_text_px(text: str, style_id: str = DEFAULT_STYLE_ID) -> int:
    """Rendered width in px of ``text`` at the style's font/size (uppercased if the style does)."""
    style = _style(style_id)
    shown = text.upper() if style.is_uppercase else text
    key = (style.id, shown)
    hit = _MEASURE_CACHE.get(key)
    if hit is not None:
        return hit
    font = load_font(style, style.font_size)
    bbox = _DRAW.textbbox((0, 0), shown, font=font)
    width = int(bbox[2] - bbox[0])
    _MEASURE_CACHE[key] = width
    return width


# ---------------------------------------------------------------------------
# Grouping (where cards break)
# ---------------------------------------------------------------------------

def _joined(ws: Sequence[Word]) -> str:
    return " ".join(w.word for w in ws)


def _is_capitalized(tok: str) -> bool:
    core = _core_token(tok).lstrip("\"'“‘([{")
    return bool(core) and core[0].isupper()


def _splits_titled_name(ws: Sequence[Word], i: int) -> bool:
    """A cut before ws[i] would strand a title from its name: "Dr. | Susan" or
    "Dr. Susan | Nolen-Hoeksema"."""
    if i >= len(ws):
        return False
    if i >= 1 and _bare_title(ws[i - 1].word):
        return True
    return (i >= 2 and _bare_title(ws[i - 2].word)
            and _is_capitalized(ws[i - 1].word) and _is_capitalized(ws[i].word))


def _split_long(ws: List[Word], max_chars: int, max_width_px: int, style_id: str) -> List[List[Word]]:
    """discipline ``split_long``: recursive best-cut search scored by
    punct + gap*2 + lead_in - balance - dangling."""
    text = _joined(ws)
    total = len(text)
    too_long = total > max_chars or measure_text_px(text, style_id) > max_width_px
    if not too_long:
        return [ws]
    n = len(ws)
    if n >= 6:
        candidates = range(3, n - 2)
    elif n >= 4:
        candidates = range(2, n - 1)
    else:
        return [ws]
    best, best_score = None, float("-inf")
    # hard rule: never cut a title from its name while any other cut exists (a long pause
    # after "Dr." would otherwise outscore the penalty below)
    allowed = [i for i in candidates if not _splits_titled_name(ws, i)] or list(candidates)
    for i in allowed:
        gap = ws[i].start - ws[i - 1].end
        prev_word = ws[i - 2].word if i >= 2 else None
        punct = 1.0 if (_ends_clause(ws[i - 1].word) or _ends_sentence(ws[i - 1].word, ws[i].word, prev_word)) else 0.0
        balance = abs(len(_joined(ws[:i])) - len(_joined(ws[i:]))) / max(1, total)
        dangling = 0.8 if norm_token(ws[i - 1].word) in DANGLING_WORDS else 0.0
        if _splits_titled_name(ws, i):
            dangling += TITLE_CUT_PENALTY
        lead_in = 0.4 if norm_token(ws[i].word) in LEAD_IN_WORDS else 0.0
        score = punct + gap * 2 + lead_in - balance - dangling
        if score > best_score:
            best, best_score = i, score
    if best is None:
        return [ws]
    return (_split_long(ws[:best], max_chars, max_width_px, style_id)
            + _split_long(ws[best:], max_chars, max_width_px, style_id))


def group_words(
    words: Sequence[WordLike],
    *,
    pause_split_sec: float = 0.25,
    max_chars: int = 60,
    max_width_px: int = 1720,
    style_id: str = DEFAULT_STYLE_ID,
    max_punct: int = 1,
    conj_break: bool = True,
    conj_min_width_px: int = CONJ_MIN_WIDTH_PX,
    merge_lead_chars: int = 0,
) -> List[List[Word]]:
    """Decide card boundaries (union of both projects' rules):
      * a word ending in . ? ! always closes the card;
      * a word ending in , ; : counts one clause punctuation; the card closes when the
        count reaches ``max_punct`` (``max_punct <= 0`` disables the rule);
      * a gap to the next word >= ``pause_split_sec`` closes the card;
      * ``conj_break``: next word in CONJS, current card >= 3 words and >= 450 px wide;
      * ``merge_lead_chars`` > 0 re-attaches a short comma-ended lead-in ("In 2010,") to the
        next card when the join stays within limits (discipline behaviour, off by default);
      * cards longer than ``max_chars`` or wider than ``max_width_px`` (measured with the
        style's font, uppercased like the renderer) are cut at the best scored point.
    """
    ws = _expand_multiword([w for w in _as_words(words) if w.word.strip()])
    if not ws:
        return []
    for w in ws:
        if w.end < w.start:
            w.end = w.start

    groups: List[List[Word]] = []
    cur: List[Word] = []
    punct_count = 0
    for i, w in enumerate(ws):
        cur.append(w)
        nxt = ws[i + 1] if i + 1 < len(ws) else None
        brk = False
        if _ends_sentence(w.word, nxt.word if nxt is not None else None, ws[i - 1].word if i > 0 else None):
            brk = True
        elif max_punct > 0 and _ends_clause(w.word):
            punct_count += 1
            if punct_count >= max_punct:
                brk = True
        # a TTS breath or a conjunction must not strand a title from its name ("Dr. | and",
        # "Dr. Susan | Nolen-Hoeksema")
        if nxt is not None and not _splits_titled_name(ws, i + 1):
            if nxt.start - w.end >= pause_split_sec:
                brk = True
            if (conj_break and len(cur) >= CONJ_MIN_WORDS and norm_token(nxt.word) in CONJS
                    and measure_text_px(_joined(cur), style_id) >= conj_min_width_px):
                brk = True
        if brk or nxt is None:
            groups.append(cur)
            cur = []
            punct_count = 0

    if merge_lead_chars > 0:
        merged: List[List[Word]] = []
        for g in groups:
            if merged:
                prev_text = _joined(merged[-1])
                joined_text = prev_text + " " + _joined(g)
                if (len(prev_text) <= merge_lead_chars and prev_text.endswith(",")
                        and len(joined_text) <= max_chars
                        and measure_text_px(joined_text, style_id) <= max_width_px):
                    merged[-1] = merged[-1] + g
                    continue
            merged.append(g)
        groups = merged

    return [part for g in groups for part in _split_long(g, max_chars, max_width_px, style_id)]


# ---------------------------------------------------------------------------
# Timing (when cards show)
# ---------------------------------------------------------------------------

def time_groups(
    groups: Sequence[Sequence[Word]],
    *,
    pre_roll: float = 0.05,
    post_roll: float = 0.08,
    min_card_sec: float = 1.0,
    word_bridge_sec: float = 0.15,
    clamp_ends: Optional[Sequence[Optional[float]]] = None,
    clip_ids: Optional[Sequence[Optional[int]]] = None,
) -> List[dict]:
    """Turn ordered word groups into non-overlapping cards (one pass, so it must see every
    group of the timeline at once). Card start = first word start - pre_roll (>= 0 and
    >= previous card end); end = last word end + post_roll, then >= start + min_card_sec,
    then <= next card start - 0.01 (never below the last word end), then <= that group's
    clamp_end. Word ends are bridged to the next word's start when the gap is
    < ``word_bridge_sec``; word times are finally clamped inside the card."""
    gs = [list(g) for g in groups if g]
    if not gs:
        return []
    n = len(gs)
    clamps = list(clamp_ends) if clamp_ends is not None else [None] * n
    cids = list(clip_ids) if clip_ids is not None else [None] * n
    if len(clamps) != n or len(cids) != n:
        raise ValueError("clamp_ends / clip_ids must have one entry per group")

    raw_starts = [max(0.0, g[0].start - pre_roll) for g in gs]
    cards: List[dict] = []
    prev_end: Optional[float] = None
    cut_hits = 0
    ghosts: List[Tuple[float, str]] = []
    for gi, g in enumerate(gs):
        start = raw_starts[gi]
        if prev_end is not None and start < prev_end:
            start = prev_end
        last_end = max(w.end for w in g)
        end = max(last_end + post_roll, start + min_card_sec)
        if gi + 1 < n:
            if raw_starts[gi + 1] - last_end >= 0.45:
                # Preserve visual blanking during a genuine sentence pause / <short pause>
                end = min(end, max(last_end + max(post_roll, 0.18), start + 0.55))
            end = min(end, max(raw_starts[gi + 1] - 0.01, last_end))
        clamp = clamps[gi]
        if clamp is not None:
            if end > clamp:
                if clamp < last_end - 0.05:
                    cut_hits += 1
                end = clamp
            if start >= clamp:
                start = max(prev_end if prev_end is not None else 0.0, clamp - 0.05)
        if end <= start:
            end = start + 0.05
        prev_end = end
        text = _joined(g)
        if end - start < GHOST_CARD_SEC:
            ghosts.append((start, text))

        card_words: List[Dict[str, Any]] = []
        for k, w in enumerate(g):
            w_start, w_end = w.start, w.end
            if k + 1 < len(g) and 0 <= g[k + 1].start - w.end < word_bridge_sec:
                w_end = g[k + 1].start
            w_start = min(max(w_start, start), end)
            w_end = min(max(w_end, w_start), end)
            card_words.append({"word": w.word, "start": round(w_start, 3), "end": round(w_end, 3)})

        cid = cids[gi] if cids[gi] is not None else g[0].clip_id
        cards.append({
            "id": len(cards) + 1,
            "clip_id": cid,
            "text": text,
            "start": round(start, 3),
            "end": round(end, 3),
            "words": card_words,
        })
    if cut_hits:
        print(f"[!] time_groups: {cut_hits} card(s) cut by clamp_end before their last word ended")
    for at, text in ghosts[:8]:
        print(f"[!] time_groups: near-invisible card (<{GHOST_CARD_SEC}s) at {at:.2f}s: {text[:60]!r}")
    if len(ghosts) > 8:
        print(f"[!] time_groups: {len(ghosts) - 8} more near-invisible cards not listed")
    return cards


def split_cards(
    words: Sequence[WordLike],
    *,
    pause_split_sec: float = 0.25,
    max_chars: int = 60,
    max_width_px: int = 1720,
    style_id: str = DEFAULT_STYLE_ID,
    max_punct: int = 1,
    conj_break: bool = True,
    pre_roll: float = 0.05,
    post_roll: float = 0.08,
    min_card_sec: float = 1.0,
    clamp_end: Optional[float] = None,
    merge_lead_chars: int = 0,
    word_bridge_sec: float = 0.15,
    clip_id: Optional[int] = None,
) -> List[dict]:
    """``group_words`` followed by ``time_groups`` for one word sequence (one shot, or a
    whole flat timeline). See those two for the rules."""
    groups = group_words(words, pause_split_sec=pause_split_sec, max_chars=max_chars,
                         max_width_px=max_width_px, style_id=style_id, max_punct=max_punct,
                         conj_break=conj_break, merge_lead_chars=merge_lead_chars)
    return time_groups(groups, pre_roll=pre_roll, post_roll=post_roll, min_card_sec=min_card_sec,
                       word_bridge_sec=word_bridge_sec, clamp_ends=[clamp_end] * len(groups),
                       clip_ids=[clip_id] * len(groups))


# ---------------------------------------------------------------------------
# Project-level entry
# ---------------------------------------------------------------------------

def resolve_whisper_path(manifest: Manifest, project_dir: str, whisper_path: Optional[str] = None) -> str:
    """Explicit path > manifest.audio.whisper_words > WHISPER_CANDIDATES. Raises FileNotFoundError."""
    project_dir = os.path.abspath(project_dir)
    tried: List[str] = []
    if whisper_path:
        p = resolve_asset_path(project_dir, whisper_path)
        if os.path.exists(p):
            return p
        raise FileNotFoundError(f"whisper file not found: {p}")
    declared = (manifest.audio or {}).get("whisper_words") or ""
    if declared:
        p = resolve_asset_path(project_dir, declared)
        if os.path.exists(p):
            return p
        tried.append(p)
    for rel in WHISPER_CANDIDATES:
        p = os.path.join(project_dir, rel)
        if os.path.exists(p):
            return p
        tried.append(p)
    raise FileNotFoundError("No whisper word timings found; tried: " + ", ".join(tried))


def _shot_at(manifest: Manifest, t: float) -> Optional[Shot]:
    shots = manifest.clips
    if not shots:
        return None
    for s in shots:
        if s.start_sec is not None and s.end_sec is not None and s.start_sec <= t < s.end_sec:
            return s
    if shots[0].start_sec is not None and t < shots[0].start_sec:
        return shots[0]
    return shots[-1]


def _split_options(split_kwargs: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    group_opts = {k: v for k, v in split_kwargs.items() if k in _GROUP_KEYS}
    time_opts = {k: v for k, v in split_kwargs.items() if k in _TIME_KEYS}
    unknown = set(split_kwargs) - set(_GROUP_KEYS) - set(_TIME_KEYS)
    if unknown:
        raise TypeError(f"unknown split option(s): {sorted(unknown)}; allowed: {_GROUP_KEYS + _TIME_KEYS}")
    return group_opts, time_opts


def _resolve_lead_in(manifest: Manifest, lead_in_sec: Optional[float], grouped: bool) -> Tuple[float, bool]:
    """(lead seconds, declared?). The argument wins, then ``manifest.audio[TTS_LEAD_KEY]``;
    both are declared values and clamp unconditionally. With neither, per-clip Whisper gets
    the SKILL default (0.4 s) applied only to first words pinned at the shot start (the
    Whisper artefact the lead corrects), a flat whole-narration file gets 0.0."""
    if lead_in_sec is not None:
        return max(0.0, float(lead_in_sec)), True
    raw = (manifest.audio or {}).get(TTS_LEAD_KEY)
    if raw not in (None, ""):
        try:
            return max(0.0, float(raw)), True
        except (TypeError, ValueError):
            print(f"[!] manifest.audio.{TTS_LEAD_KEY}={raw!r} is not a number; ignored")
    return (DEFAULT_GROUPED_LEAD_SEC if grouped else 0.0), False


def _fallback_words(shot: Shot, lead: float) -> List[Word]:
    """Letter-weighted even split of ``shot.vo_en`` over the shot's speech window, used when
    Whisper produced no words for the shot: [start + lead, start + lead + speech_sec] when
    ``studio timing`` recorded ``speech_sec``, else the shot minus a 0.5 s tail."""
    tokens = sanitize_display_text(shot.vo_en).split()
    if not tokens:
        return []
    start = float(shot.start_sec or 0.0)
    end = float(shot.end_sec) if shot.end_sec is not None else start + float(shot.duration_sec)
    t0 = start + lead
    speech = shot.extra.get("speech_sec")
    try:
        t1 = t0 + float(speech) if speech not in (None, "") else end - 0.5
    except (TypeError, ValueError):
        t1 = end - 0.5
    t1 = min(t1, end)
    if t1 - t0 < MIN_WORD_SEC * len(tokens):
        t0, t1 = start, end
    return [Word(tok, s, e, shot.id) for tok, (s, e) in zip(tokens, _char_mass_split(tokens, t0, t1))]


def build_cards(
    manifest: Manifest,
    project_dir: str,
    *,
    whisper_path: Optional[str] = None,
    use_script: bool = True,
    style_id: str = DEFAULT_STYLE_ID,
    lead_in_sec: Optional[float] = None,
    **split_kwargs: Any,
) -> List[dict]:
    """Build the project's subtitle cards (numbered 1..N, each with ``clip_id``).

    Grouped whisper (per-clip items, short-form): each clip is aligned to its shot's
    ``vo_en`` when ``use_script`` (else Whisper spelling with numeric/hyphen merge and
    number words) and clamped to ``shot.end_sec`` (a hard cut). Groups without an
    ``offset`` are placed at ``shot.start_sec``. A clip whose words fall outside its shot
    window is reported. A shot that has ``vo_en`` but no Whisper words is reported and shown
    anyway with an even split over its speech window (see ``_fallback_words``).
    ``lead_in_sec``: a clip's first word starts no earlier than shot.start_sec + lead
    (per-clip TTS files carry a leading silence that per-clip Whisper pins to 0.0).
    ``None`` = ``manifest.audio["tts_lead_sec"]`` if declared, else 0.4 s applied only to
    first words pinned at the shot start (0.0 for flat files); a number clamps every clip.

    Flat whisper (whole narration): with ``use_script`` every shot's ``vo_en`` is joined in
    order and aligned as one sequence; each token is owned by the shot whose text it came
    from, so a card never mixes two shots' narration (cards whose time window belongs to
    another shot are counted and reported, labels keep the script owner). Without a
    script, the whole word list is grouped and every card is labelled with the shot under
    its midpoint. Flat cards are clamped to the timeline end only (cue boundaries are not
    hard cuts for subtitles).

    Timing runs once over all groups, so cards never overlap across shots.
    ``split_kwargs`` are forwarded to ``group_words`` / ``time_groups`` by name.
    """
    group_opts, time_opts = _split_options(split_kwargs)
    is_portrait = (
        getattr(manifest, "aspect_ratio", "16:9") == "9:16"
        or (manifest.resolution and len(manifest.resolution) >= 2 and manifest.resolution[0] < manifest.resolution[1])
    )
    if is_portrait:
        group_opts.setdefault("max_width_px", 860)
        if group_opts.get("max_chars", 60) >= 60:
            group_opts["max_chars"] = 32
        group_opts.setdefault("conj_min_width_px", 280)
    project_dir = os.path.abspath(project_dir)
    manifest.recompute_timeline()
    total = manifest.total_duration() or None
    path = resolve_whisper_path(manifest, project_dir, whisper_path)
    words = load_whisper_words(path, clip_offsets={s.id: float(s.start_sec) for s in manifest.clips
                                                   if s.start_sec is not None})
    grouped = any(w.clip_id is not None for w in words)
    lead, lead_declared = _resolve_lead_in(manifest, lead_in_sec, grouped)
    lead_note = ""
    if grouped:
        lead_note = f", lead-in {lead:g}s {'declared' if lead_declared else 'default, pinned first words only'}"
    print(f"[*] whisper words: {path} ({len(words)} words, {'per-clip' if grouped else 'flat'} form, "
          f"script={'on' if use_script else 'off'}{lead_note})")

    # (words, clip_id or None for "label by time", clamp_end)
    segments: List[Tuple[List[Word], Optional[int], Optional[float]]] = []
    silent_shots: List[int] = []   # shots with vo_en but no Whisper words (even split used)
    span_hits = 0                  # clips whose Whisper words lie outside their shot window
    label_hits = 0                 # flat+script cards whose time window belongs to another shot

    if grouped:
        by_clip: Dict[int, List[Word]] = {}
        for w in words:
            by_clip.setdefault(int(w.clip_id), []).append(w)
        for cid in sorted(by_clip):
            shot = manifest.shot_by_id(cid)
            seg = merge_hyphen_tokens(merge_numeric_tokens(by_clip[cid]))
            if shot is None:
                print(f"[!] whisper clip_id {cid} has no shot in the manifest; kept without clamp")
            elif shot.start_sec is not None and shot.end_sec is not None:
                lo, hi = min(w.start for w in seg), max(w.end for w in seg)
                if lo < shot.start_sec - 0.05 or hi > shot.end_sec + 0.05:
                    span_hits += 1
                    print(f"[!] clip {cid}: Whisper words span {lo:.2f}..{hi:.2f}s, outside shot window "
                          f"{shot.start_sec:.2f}..{shot.end_sec:.2f}s (check the file's offsets / times mode)")
            if use_script and shot is not None and shot.vo_en.strip():
                seg = align_script_to_words(shot.vo_en, seg)
            else:
                if use_script:
                    print(f"[!] clip {cid}: no vo_en in manifest, using Whisper spelling")
                seg = convert_number_words(seg)
            if lead > 0 and shot is not None and shot.start_sec is not None and seg:
                pinned = seg[0].start <= shot.start_sec + 0.01
                if lead_declared or pinned:
                    target = shot.start_sec + lead
                    if seg[0].start < target:
                        seg[0].start = round(min(target, max(seg[0].start, seg[0].end - 0.1)), 3)
            segments.append((seg, cid, shot.end_sec if shot is not None else None))
        for shot in manifest.clips:
            if shot.id in by_clip or not shot.vo_en.strip():
                continue
            seg = _fallback_words(shot, lead)
            if not seg:
                continue
            silent_shots.append(shot.id)
            print(f"[!] shot {shot.id} has vo_en but no Whisper words; shown with an even split over "
                  f"{seg[0].start:.2f}..{seg[-1].end:.2f}s (re-run Whisper for this clip)")
            segments.append((seg, shot.id, shot.end_sec))
        segments.sort(key=lambda item: item[0][0].start if item[0] else float("inf"))
    elif use_script:
        script_shots = [s for s in manifest.clips if s.vo_en.strip()]
        if not script_shots:
            raise ValueError("use_script=True but no shot has vo_en; rerun with use_script=False")
        per_shot_tokens = [sanitize_display_text(s.vo_en).split() for s in script_shots]
        all_tokens = [t for toks in per_shot_tokens for t in toks]
        aligned = align_script_to_words(all_tokens, merge_hyphen_tokens(merge_numeric_tokens(words)))
        idx = 0
        for shot, toks in zip(script_shots, per_shot_tokens):
            segments.append((aligned[idx:idx + len(toks)], shot.id, total))
            idx += len(toks)
    else:
        segments.append((normalize_whisper_tokens(words), None, total))

    groups_all: List[List[Word]] = []
    clip_ids: List[Optional[int]] = []
    clamps: List[Optional[float]] = []
    for seg, cid, clamp in segments:
        if not seg:
            continue
        for w in seg:
            if cid is not None:
                w.clip_id = cid
        for g in group_words(seg, style_id=style_id, **group_opts):
            gcid = cid
            mid = (g[0].start + g[-1].end) / 2.0
            if gcid is None:
                shot = _shot_at(manifest, mid)
                gcid = shot.id if shot is not None else None
            elif not grouped:
                shot = _shot_at(manifest, mid)
                if shot is not None and shot.id != gcid:
                    label_hits += 1
            groups_all.append(g)
            clip_ids.append(gcid)
            clamps.append(clamp)

    cards = time_groups(groups_all, clamp_ends=clamps, clip_ids=clip_ids, **time_opts)
    problems = validate_cards(cards)
    for p in problems[:10]:
        print(f"[!] {p}")
    if label_hits:
        print(f"[!] {label_hits} card(s) sit in another shot's time window than the shot whose script they "
              f"come from; labels keep the script owner (shot times and the narration disagree there)")
    notes: List[str] = []
    if problems:
        notes.append(f"{len(problems)} problems")
    if silent_shots:
        notes.append(f"{len(silent_shots)} shot(s) without Whisper words, even split: {silent_shots}")
    if span_hits:
        notes.append(f"{span_hits} clip(s) outside their shot window")
    if label_hits:
        notes.append(f"{label_hits} card(s) with shot label != time window")
    head = preroll_sec(manifest)
    if head > 0:
        # cards are built on the narration's own clock; the burned video and the master
        # both start with the silent head, so every card moves with it
        for card in cards:
            card["start"] = round(card["start"] + head, 3)
            card["end"] = round(card["end"] + head, 3)
            for w in card.get("words", []):
                w["start"] = round(w["start"] + head, 3)
                w["end"] = round(w["end"] + head, 3)
        print(f"[*] preroll {head:.2f}s: every card shifted by it")
    print(f"[+] built {len(cards)} subtitle cards" + (f" ({'; '.join(notes)})" if notes else ""))
    return cards


# ---------------------------------------------------------------------------
# Validation / stats / io
# ---------------------------------------------------------------------------

def validate_cards(cards: Sequence[dict]) -> List[str]:
    """Invariants every consumer relies on. Returns human-readable problems (empty = ok)."""
    problems: List[str] = []
    prev: Optional[dict] = None
    for c in cards:
        cid = c.get("id")
        text = c.get("text", "")
        words = c.get("words") or []
        if " ".join(w["word"] for w in words) != text:
            problems.append(f"card {cid}: words do not join to text: {text!r}")
        if c["end"] <= c["start"]:
            problems.append(f"card {cid}: end <= start ({c['start']} .. {c['end']})")
        if prev is not None:
            if c["start"] < prev["start"]:
                problems.append(f"card {cid}: start {c['start']} before previous start {prev['start']}")
            if c["start"] < prev["end"] - 1e-6:
                problems.append(f"card {cid}: overlaps previous card (prev end {prev['end']}, start {c['start']})")
        for w in words:
            if w["start"] < c["start"] - 1e-6 or w["end"] > c["end"] + 1e-6 or w["end"] < w["start"]:
                problems.append(f"card {cid}: word {w['word']!r} {w['start']}..{w['end']} outside card "
                                f"{c['start']}..{c['end']}")
                break
        prev = c
    return problems


def card_warnings(cards: Sequence[dict]) -> List[str]:
    """Layout defects the builder cannot always repair (not invariants): a card ending on a bare
    title such as "Dr." happens when a shot's vo_en itself ends on the title. Fix the script."""
    warnings: List[str] = []
    for c in cards:
        words = c.get("words") or []
        if words and _bare_title(words[-1]["word"]):
            warnings.append(f"card {c.get('id')}: ends on title {words[-1]['word']!r}, separated from the name: "
                            f"{c.get('text', '')!r}")
    return warnings


def card_stats(cards: Sequence[dict]) -> Dict[str, Any]:
    if not cards:
        return {"count": 0}
    lens = [len(c["text"]) for c in cards]
    nws = [len(c["words"]) for c in cards]
    durs = [c["end"] - c["start"] for c in cards]
    return {
        "count": len(cards),
        "chars_max": max(lens),
        "chars_mean": round(sum(lens) / len(lens), 1),
        "words_max": max(nws),
        "words_min": min(nws),
        "single_word_cards": sum(1 for n in nws if n == 1),
        "stranded_title_cards": len(card_warnings(cards)),
        "ghost_cards": sum(1 for d in durs if d < GHOST_CARD_SEC),
        "duration_min": round(min(durs), 3),
        "duration_max": round(max(durs), 3),
        "first_start": cards[0]["start"],
        "last_end": cards[-1]["end"],
        "clips": len({c.get("clip_id") for c in cards}),
    }


def save_cards(cards: Sequence[dict], path: str) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(list(cards), f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"[+] {len(cards)} cards -> {path}")
    return path


def load_cards(path: str) -> List[dict]:
    """Read a cards file; older shapes (``en``/``words_data``) are adapted on the fly."""
    data = _read_json(path)
    if not isinstance(data, list):
        raise ValueError(f"{path}: expected a JSON array of cards")
    if data and ("text" not in data[0] or "words" not in data[0]):
        return cards_from_legacy(data)
    return data


def _even_words(text: str, start: float, end: float) -> List[Dict[str, Any]]:
    """Letter-weighted even split, same weighting as the renderer's fallback."""
    toks = text.split()
    return [{"word": tok, "start": round(s, 3), "end": round(e, 3)}
            for tok, (s, e) in zip(toks, _char_mass_split(toks, start, end))]


def cards_from_legacy(subtitles: Sequence[dict]) -> List[dict]:
    """Adapt older card shapes to the unified one:
    ``{"en": [...], "start", "end", "words"|"words_data"}`` (plan.json subtitles, studio legacy)
    and ``{"text", "start", "end", "words_data", "clip_id", "card_id"}`` (discipline / focused).
    Extra per-word keys are dropped; ``zh`` lines are not carried (they only go to SRT).
    Words that do not join to the text are replaced by an even split so the iron law holds."""
    cards: List[dict] = []
    for item in subtitles:
        text = item.get("text")
        if not text:
            en = item.get("en", "")
            text = " ".join(str(x) for x in en) if isinstance(en, list) else str(en or "")
        raw_words = item.get("words") or item.get("words_data") or []
        words = [{"word": str(w.get("word", "")).strip(), "start": float(w.get("start", 0.0)),
                  "end": float(w.get("end", 0.0))} for w in raw_words if str(w.get("word", "")).strip()]
        if words and not text:
            text = " ".join(w["word"] for w in words)
        text = sanitize_display_text(text)
        if not text:
            continue
        start = item.get("start")
        end = item.get("end")
        if start is None:
            start = words[0]["start"] if words else 0.0
        if end is None:
            end = words[-1]["end"] if words else float(start) + 1.0
        start, end = float(start), float(end)
        if end <= start:
            end = start + 0.05
        if " ".join(w["word"] for w in words) != text:
            if words:
                print(f"[!] cards_from_legacy: words do not match text, even split used: {text!r}")
            words = _even_words(text, start, end)
        else:
            for w in words:
                w["start"] = round(min(max(w["start"], start), end), 3)
                w["end"] = round(min(max(w["end"], w["start"]), end), 3)
        cid = item.get("clip_id")
        cards.append({
            "id": len(cards) + 1,
            "clip_id": int(cid) if cid is not None else None,
            "text": text,
            "start": round(start, 3),
            "end": round(end, 3),
            "words": words,
        })
    return cards


__all__ = [
    "Word", "CONJS", "DANGLING_WORDS", "LEAD_IN_WORDS", "WHISPER_CANDIDATES", "DEFAULT_CARDS_FILE",
    "TTS_LEAD_KEY", "DEFAULT_GROUPED_LEAD_SEC",
    "norm_token", "sanitize_display_text", "detect_whisper_form", "load_whisper_words",
    "merge_numeric_tokens", "merge_hyphen_tokens", "convert_number_word", "convert_number_words",
    "normalize_whisper_tokens", "align_script_to_words", "measure_text_px",
    "group_words", "time_groups", "split_cards", "resolve_whisper_path", "build_cards",
    "validate_cards", "card_warnings", "card_stats", "save_cards", "load_cards", "cards_from_legacy",
]
