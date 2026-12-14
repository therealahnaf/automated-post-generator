"""Make model-written copy fit a character limit instead of failing the post.

The copy models are told each limit but sometimes run a little over, and a post used to stop there (seven news
posts in a week stopped on a description over 1,300 characters). `fit` cuts at the last whole paragraph or
sentence that fits, then at a clause, then at a word, and never leaves a dangling comma or half a word.
"""

from __future__ import annotations

import re

SENTENCE_END = re.compile(r"[.!?…][\"'”’)]*(?=\s+[A-Z0-9\"“‘(]|$)")  # "U.S. accounts" is not a sentence end
CLAUSE_END = re.compile(r"[,;:—–](?=\s)")


def fit(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    head = text[:limit]
    # Whole paragraphs first (when they use at least half the room).
    paragraph = head.rfind("\n\n")
    if paragraph >= limit // 2:
        return head[:paragraph].rstrip()
    # A whole sentence reads better than a cut one, so a sentence is kept even when it uses only a quarter of the room.
    sentences = [match.end() for match in SENTENCE_END.finditer(head)]
    if sentences and sentences[-1] >= limit // 4:
        return head[:sentences[-1]].rstrip()
    clauses = [match.start() for match in CLAUSE_END.finditer(head)]
    if clauses and clauses[-1] >= limit // 2:
        return head[:clauses[-1]].rstrip() + "."
    word = head.rfind(" ")
    cut = head[:word] if word > 0 else head
    return cut.rstrip(" ,;:—–-") + "."
