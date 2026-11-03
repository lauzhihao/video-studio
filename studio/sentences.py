"""sentences.py - does a token end a sentence? (standard library only)

Shared by the subtitle card cutter (studio/subtitle_cards.py), the script quality gate
(studio/script_linter.py) and the corpus paragraph splitter (tools/fetch_corpus.py), so all
three agree on where a sentence stops.

Why not a big abbreviation dictionary: English abbreviations are an open set and many of them
also end sentences ("... in the U.S.", "... and so on, etc."). spaCy (147 period exceptions)
and NLTK Punkt (156 learned abbreviations) both still miss common ones, and their errors come
from default rules, not list length. This repo's narration is written under an SSOT rule
(times as "2:00 AM", numbers as digits, "%"), and a census of every script, card and SRT on
2026-09-15 found exactly one period abbreviation actually spoken: "Dr." (4 lone "Dr." cards in
3 episodes). So the rules are deliberately small and ordered:

  1. "?" or "!" at the end of the token: always a sentence end.
  2. Title prefix written with a capital ("Dr.", "Mrs.", "PROF."), or a Latin-style
     connector ("vs.", "e.g.", "i.e."): never a sentence end. Titles always precede a
     name and the name is capitalized, so the next word's case cannot help. Case matters:
     "rep." / "gen." in lowercase are ordinary words.
  3. Ambiguous abbreviations (exact case: "U.S.", "a.m.", "No.", "etc.", "St.") and any
     dotted form ("Ph.D.", Whisper's ".m." fragment): not a sentence end only when a next
     token exists and starts with a lowercase letter or a digit ("2 a.m. and", "No. 1");
     otherwise it ends the sentence ("moved to the U.S. The study began"). Known trade-off:
     "St. Louis" and "Mt. Everest" split, because "Main St." can close a sentence.
  4. Single capital initial: not a sentence end before another initial ("J. | K.") or when
     it follows an initial and precedes a capitalized word ("J. K. | Rowling"). A lone
     initial still ends ("Plan B. It"); "George W. Bush" splits (not seen in narration).
  5. Anything else ending in "." (including "AM.", "us.", "forward." before "2,000") ends
     the sentence.

Exact-case matching is on purpose: lowercasing would collide "U.S." with "us.", "No." with
"no." and "a.m." with "AM.", all of which occur as real sentence ends in shipped scripts.
"""

from __future__ import annotations

import re
from typing import List, Optional

OPENING_CHARS = "\"'“‘([{"
CLOSING_CHARS = "\"'”’)]}"
# Clause punctuation that may trail an abbreviation ("a.m.,") and hides the period.
_TRAILING_CLAUSE = ",;:"

# Always precede a name; compared case-insensitively but the token must start with a capital.
TITLE_PREFIXES = frozenset({
    "mr.", "mrs.", "ms.", "mx.", "messrs.", "dr.", "prof.", "rev.", "fr.", "hon.",
    "sen.", "rep.", "gov.", "gen.", "adm.", "capt.", "lt.", "sgt.", "col.", "maj.", "cmdr.",
})

# Connectors that sit inside a sentence ("David vs. Goliath", "e.g. Netflix"); exact case.
NON_TERMINAL_ABBREVIATIONS = frozenset({"vs.", "e.g.", "i.e.", "cf.", "viz."})

# Exact-case forms that are sentence-final unless followed by a lowercase word or a digit.
AMBIGUOUS_ABBREVIATIONS = frozenset({
    "etc.", "al.", "approx.", "a.m.", "p.m.", "A.M.", "P.M.",
    "No.", "Nos.", "Fig.", "Figs.", "Vol.", "Vols.", "Ch.", "Eq.", "Ed.", "Eds.",
    "U.S.", "U.K.", "U.N.", "E.U.", "Ph.D.", "M.D.", "B.A.", "M.A.",
    "Inc.", "Ltd.", "Co.", "Corp.", "Jr.", "Sr.", "St.", "Mt.", "Ave.", "Dept.", "Univ.",
    "Jan.", "Feb.", "Mar.", "Apr.", "Jun.", "Jul.", "Aug.", "Sep.", "Sept.", "Oct.", "Nov.", "Dec.",
})

_DOTTED = re.compile(r"^\.?(?:[A-Za-z]\.){2,}$|^\.[A-Za-z]\.$")  # U.S. / a.m. / U.S.A. / Whisper ".m."
_PH_D = re.compile(r"^[A-Za-z]{1,3}\.[A-Za-z]{1,3}\.$")          # Ph.D. / Ed.D.
_INITIAL = re.compile(r"^[A-Z]\.$")


def core_token(token: Optional[str]) -> str:
    """Strip surrounding quotes and brackets: '"Dr.' -> 'Dr.', 'AM.)' -> 'AM.'."""
    return str(token or "").strip().lstrip(OPENING_CHARS).rstrip(CLOSING_CHARS)


def _starts_lower_or_digit(token: Optional[str]) -> bool:
    core = core_token(token)
    return bool(core) and (core[0].islower() or core[0].isdigit())


def _starts_upper(token: Optional[str]) -> bool:
    core = core_token(token)
    return bool(core) and core[0].isupper()


def is_title_prefix(token: Optional[str]) -> bool:
    """'Dr.' / 'MRS.' / '"Dr.' -> True; 'rep.' (lowercase word) -> False. A trailing
    clause mark is ignored here ('Dr.,' -> True); callers that care check the ending."""
    core = core_token(token).rstrip(_TRAILING_CLAUSE)
    return bool(core) and core[0].isupper() and core.lower() in TITLE_PREFIXES


def is_initial(token: Optional[str]) -> bool:
    return bool(_INITIAL.match(core_token(token)))


def is_abbreviation(token: Optional[str]) -> bool:
    """A period-final token that may be an abbreviation rather than a full stop."""
    core = core_token(token).rstrip(_TRAILING_CLAUSE)
    if not core.endswith("."):
        return False
    return (is_title_prefix(core) or core in NON_TERMINAL_ABBREVIATIONS or core in AMBIGUOUS_ABBREVIATIONS
            or bool(_DOTTED.match(core)) or bool(_PH_D.match(core)) or bool(_INITIAL.match(core)))


def ends_sentence(token: Optional[str], next_token: Optional[str] = None,
                  prev_token: Optional[str] = None) -> bool:
    """True when ``token`` closes a sentence. ``next_token`` / ``prev_token`` (neighbouring
    words, if known) are only consulted for ambiguous abbreviations and initials."""
    core = core_token(token)
    if not core:
        return False
    last = core[-1]
    if last in "?!":
        return True
    if last != ".":
        return False
    if is_title_prefix(core) or core in NON_TERMINAL_ABBREVIATIONS:
        return False
    if _INITIAL.match(core):
        if next_token is not None and is_initial(next_token):
            return False
        return not (prev_token is not None and is_initial(prev_token) and _starts_upper(next_token))
    if core in AMBIGUOUS_ABBREVIATIONS or _DOTTED.match(core) or _PH_D.match(core):
        return not (next_token is not None and _starts_lower_or_digit(next_token))
    return True


def split_sentences(text: str) -> List[str]:
    """Split running text into sentences on whitespace-separated tokens using ``ends_sentence``.
    A decimal such as "99.9%" or "3.5" is never split because splits only happen at token ends."""
    tokens = str(text or "").split()
    sentences: List[str] = []
    cur: List[str] = []
    for i, tok in enumerate(tokens):
        cur.append(tok)
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        prev = tokens[i - 1] if i > 0 else None
        if ends_sentence(tok, nxt, prev):
            sentences.append(" ".join(cur))
            cur = []
    if cur:
        sentences.append(" ".join(cur))
    return sentences
