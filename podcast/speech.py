"""Prepare an English script for Kokoro: pronunciations, acronyms, turn merging, pauses.

Everything here runs at render time, so the archived script stays plain readable text.
It is stdlib only and never imports Kokoro.
"""

import json
import re
from pathlib import Path
from typing import Dict, List, Optional

PRONUNCIATIONS_FILE = (
    Path(__file__).resolve().parent.parent / ".claude" / "shared" / "pronunciations.json"
)

TURN_PAUSE = 0.35  # seconds of silence between speakers
STORY_PAUSE = 0.8  # before a turn that opens a new story
ANSWER_PAUSE = 0.25  # a reply to a question comes sooner
REACTION_PAUSE = 0.2  # around a very short reaction
REACTION_WORDS = 4

# Runs of single letters written apart ("F H L", "F-T-R", "q P C R"): Kokoro voices each letter as
# its own word, with a pause after every one. Joined ("FHL"), it spells them as one word.
_SPELLED = re.compile(r"(?<![\w'-])(?:q )?[A-Z](?:([ -])[A-Z])(?:\1[A-Z])*(?:s\b)?(?![\w'-])")


def load_pronunciations(path: Path = PRONUNCIATIONS_FILE) -> Dict[str, str]:
    """Return {term: how to say it} from the shared list, or {} if it is absent."""
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {str(k): str(v) for k, v in (data.get("say") or {}).items() if str(v).strip()}


def collapse_spelled_letters(text: str) -> str:
    """Join letters written apart: "F H L" -> "FHL", "F-T-R" -> "FTR", "q P C R" -> "qPCR"."""

    def join(match: "re.Match") -> str:
        run = match.group(0)
        letters = re.split("[ -]", run)
        # "A B" or "I C" is more likely two words than an acronym.
        if len(letters) == 2 and letters[0] in ("A", "I"):
            return run
        return "".join(letters)

    return _SPELLED.sub(join, text)


def apply_pronunciations(text: str, table: Dict[str, str]) -> str:
    """Replace each listed term, whole words only, longest term first.

    A value wrapped in slashes is a Kokoro phoneme string and becomes Kokoro's inline
    override, ``[term](/phonemes/)``. Any other value is a plain respelling.
    """
    if not table:
        return text
    terms = sorted(table, key=len, reverse=True)
    pattern = re.compile(
        r"(?<![\w\[])(" + "|".join(re.escape(t) for t in terms) + r")(?![\w\]])"
    )

    def swap(match: "re.Match") -> str:
        term = match.group(1)
        say = table[term]
        if len(say) > 2 and say.startswith("/") and say.endswith("/"):
            return "[{}]({})".format(term, say)
        return say

    return pattern.sub(swap, text)


def spoken_text(text: str, table: Dict[str, str]) -> str:
    return apply_pronunciations(collapse_spelled_letters(text), table)


def respellings_only(table: Dict[str, str]) -> Dict[str, str]:
    """Drop Kokoro phoneme entries: other engines would read the phoneme markup aloud."""
    return {k: v for k, v in table.items() if not (v.startswith("/") and v.endswith("/"))}


def prepare_segments(segments: List[Dict], table: Optional[Dict[str, str]] = None) -> List[Dict]:
    """Return the turns as they should be voiced.

    Back-to-back turns from one host are merged, so the voice carries through instead of
    stopping and restarting, then pronunciations are applied.
    """
    if table is None:
        table = load_pronunciations()
    merged: List[Dict] = []
    for segment in segments:
        if merged and merged[-1]["speaker"] == segment["speaker"] and not segment.get("new_story"):
            merged[-1]["text"] = "{} {}".format(merged[-1]["text"], segment["text"])
        else:
            merged.append(dict(segment))
    for segment in merged:
        segment["text"] = spoken_text(segment["text"], table)
    return merged


def _is_reaction(segment: Dict) -> bool:
    return len(segment["text"].split()) <= REACTION_WORDS


def turn_pause(previous: Dict, current: Dict) -> float:
    """Seconds of silence before ``current``, given the turn before it."""
    if current.get("new_story"):
        return STORY_PAUSE
    if _is_reaction(current) or _is_reaction(previous):
        return REACTION_PAUSE
    if previous["text"].rstrip().endswith("?"):
        return ANSWER_PAUSE
    return TURN_PAUSE


def fixed_pause(previous: Dict, current: Dict) -> float:
    return TURN_PAUSE
