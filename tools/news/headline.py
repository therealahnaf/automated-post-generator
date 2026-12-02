#!/usr/bin/env python3
"""Write the news (v1) headline with a script: several candidates, hard checks, then a second call picks one.

Context: the whole tweet (thread and quoted post), the finalized description with its research, and the tweet's
photos. When the tweet already carries a news headline (BREAKING, JUST IN, a news outlet's title), that line is
offered as a candidate and reused, lightly edited, most of the time. Rules and few-shot examples, including the
editor's own past fixes and the openers of the biggest AI pages: prompts/headline.md.

  python tools/news/headline.py --tweet-json <tweet.json> [--description <description.txt>] --output <headline.json>

This writes the first headline only. Revisions belong to the agent, which writes the headline the user asks for.

The model runs through OpenRouter (OPENROUTER_API_KEY); --model picks another.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.news import generate_description as news_description  # noqa: E402  (also loads .env)

MODEL = os.getenv("BITS_TODAY_HEADLINE_MODEL", "anthropic/claude-opus-5.5")
BASE_URL = "https://openrouter.ai/api/v1"
CANDIDATES = 6
MAX_CHARACTERS = 120
MAX_PHOTOS = 4
USAGE = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}  # OpenRouter reports the cost per call
RULES = (Path(__file__).resolve().parent / "prompts" / "headline.md").read_text(encoding="utf-8")
LABEL = re.compile(r"^[\W_]*(?:breaking(?:\s+news)?|just\s+in|new|update|report|developing|exclusive)\s*[:\-–—|]\s*",
                   re.I)
BANNED = re.compile(r"you won.t believe|\binsane\b|\bmind[- ]blowing\b|\bjaw[- ]dropping\b|\bgame[- ]changing\b|"
                    r"\bshocking\b", re.I)
HEDGE = re.compile(r"^(a post|the post|a report|reports?\b|reportedly|someone on|an? x user|according to|here.s|"
                   r"this is|breaking|just in)", re.I)
CONTRAST = re.compile(r",?\s\b(but|yet)\b\s", re.I)
ACRONYM = re.compile(r"(?:AI|AGI|LLMS?|GPUS?|CPUS?|APIS?|US|UK|EU|CEO|CTO|PC|PS5|RAM|VRAM|SSD|TV|VR|AR|OS|"
                     r"NASA|FBI|CIA|NSA|IPO|[A-Z]?\d[\dA-Z.]*)[,.:]?")
EMOJI = re.compile(r"[\U0001F000-\U0001FAFF☀-➿️⁠]")

JUDGE = """You are the senior editor of The Bits Today. Pick the headline you would publish for this story from the
numbered candidates. Judge, in order:
1. States the tweet's main claim in the poster's framing, the thing a reader would tell a friend, with its most
   striking fact (who is hurt, the biggest figure, the surprising detail) rather than a safer general version. When the
   tweet carries its own news headline (shown below), a faithful cleaned-up version of it is usually the right
   pick.
2. For a release (a model, tool, app or edition), names the released thing and what it does or achieves;
   how it was made is detail.
3. Accurate to the tweet and the description; the actor named exactly as the source names them (Google
   DeepMind stays Google DeepMind). A candidate that shortens or changes a name loses to one that keeps it.
4. Reads as one complete plain-English sentence, like the big AI pages' covers: the actor described so anyone
   knows them, what happened, and why it matters; names readers recognise.
5. Hooks in the first three or four words.
Return only JSON: {"best": <candidate number>, "reason": "<one sentence>"}."""


# ------------------------------------------------------------------------------------------------ context
def tweet_item(tweet_json: Path) -> dict:
    return json.loads(tweet_json.read_text(encoding="utf-8-sig"))["items"][0]


def tweet_headline(item: dict) -> str | None:
    """The tweet's own news headline, when it has one: a labelled first line (BREAKING:, JUST IN: ...) or the
    first line of a link post that reads like a title. Returned without the label, emoji or links."""
    text = str(item.get("text") or "")
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    labelled = LABEL.match(first) is not None
    first = LABEL.sub("", EMOJI.sub("", first)).strip()
    first = re.sub(r"https?://\S+|🔗", "", first).strip(" -–—:|")
    has_link = "http" in text
    if not first or re.match(r"^(i|we|my|our|me)\b", first, re.I) or first.endswith("?"):
        return None
    # A labelled line is a headline; an unlabelled one only when it is a short title above a link, written like a
    # title rather than shouted (an all-caps first line is a hype hook).
    shouted = sum(ch.isupper() for ch in first) > 0.6 * max(1, sum(ch.isalpha() for ch in first))
    if labelled or (has_link and len(first) <= 110 and not first.endswith(".") and not shouted):
        # Split at a sentence end, not after an abbreviation such as "U.S." or "Inc.".
        sentence = re.split(r"(?<=[a-z0-9%)][.!])\s+(?=[A-Z])", first)[0].rstrip(".!")
        if sentence.isupper():
            sentence = " ".join(word if ACRONYM.fullmatch(word) else word.lower() for word in sentence.split())
        return sentence if 15 <= len(sentence) <= 160 else None
    return None


def description_text(path: Path | None) -> str:
    if path is None or not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8-sig")
    return re.split(r"\n\s*Sources:\s*\n", text)[0].strip()


def photo_paths(tweet_json: Path, item: dict) -> list[Path]:
    found = []
    for photo in item.get("downloaded_photos") or []:
        stored = Path(str(photo.get("local_path", "")))
        for candidate in (tweet_json.parent / stored, stored, tweet_json.parent / "media" / stored.name):
            if candidate.is_file():
                found.append(candidate)
                break
    return found[:MAX_PHOTOS]


def image_part(path: Path) -> dict:
    from PIL import Image, ImageOps

    with Image.open(path) as source:
        image = ImageOps.exif_transpose(source).convert("RGB")
    image.thumbnail((1280, 1280))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=85)
    return {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode()}}


def story_block(tweet_text: str, description: str, own_headline: str | None) -> str:
    parts = [f"TWEET, THREAD AND QUOTED POST START\n{tweet_text}\nTWEET, THREAD AND QUOTED POST END"]
    if own_headline:
        parts.append(f"THE TWEET'S OWN NEWS HEADLINE\n{own_headline}")
    if description:
        parts.append(f"OUR DESCRIPTION, WITH RESEARCH (context; the tweet's claim still leads)\n{description}")
    return "\n\n".join(parts)


# ------------------------------------------------------------------------------------------------ checks
def title_case(text: str) -> str:
    small = {"a", "an", "and", "as", "at", "but", "by", "for", "in", "of", "on", "or", "the", "to", "vs", "via"}
    words = text.split()
    out = []
    for index, word in enumerate(words):
        if any(ch.isupper() for ch in word[1:]) or any(ch.isdigit() for ch in word):
            out.append(word)  # GPT-6, iPhone, RTX 3090, 2.1M: keep as written
        elif index and word.lower() in small:
            out.append(word.lower())
        else:
            out.append(word[:1].upper() + word[1:])
    return " ".join(out)


def check(headline: str, source_text: str) -> list[str]:
    issues = []
    words = headline.split()
    if not 3 <= len(words) <= 22:
        issues.append("needs 3-22 words")
    if len(headline) > MAX_CHARACTERS:
        issues.append(f"longer than {MAX_CHARACTERS} characters")
    if "!" in headline or "?" in headline:
        issues.append("no exclamation or question marks")
    if any(mark in headline for mark in ";()[]"):
        issues.append("no semicolons or brackets")
    if EMOJI.search(headline):
        issues.append("no emoji")
    if BANNED.search(headline):
        issues.append("banned hype word")
    if HEDGE.search(headline):
        issues.append("opens with a hedge")
    if CONTRAST.search(headline):
        issues.append("no but/yet contrast")
    for word in re.findall(r"[A-Za-z][A-Za-z'’.-]*", headline):
        bare = re.sub(r"[^A-Za-z]", "", word)
        if len(bare) >= 5 and bare.isupper() and bare not in source_text:
            issues.append(f"all-caps word {word}")
    return issues


# ------------------------------------------------------------------------------------------------ model
def make_client() -> Any:
    from openai import OpenAI

    key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not key:
        raise RuntimeError("OPENROUTER_API_KEY is not set.")
    return OpenAI(base_url=BASE_URL, api_key=key)


def parse_json(text: str) -> Any:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{[\s\S]*\}", cleaned)
        if not match:
            raise RuntimeError(f"The model did not return JSON: {text[:200]}")
        return json.loads(match.group(0))


def ask(client: Any, model: str, system: str, user: str, images: list[Path] | None = None,
        temperature: float = 0.7) -> str:
    content: Any = user
    if images:
        content = [{"type": "text", "text": user}, *[image_part(path) for path in images]]
    response = client.chat.completions.create(
        model=model, max_tokens=3000, temperature=temperature,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": content}],
        extra_body={"usage": {"include": True}})
    usage = getattr(response, "usage", None)
    if usage is not None:
        USAGE["calls"] += 1
        USAGE["input_tokens"] += int(getattr(usage, "prompt_tokens", 0) or 0)
        USAGE["output_tokens"] += int(getattr(usage, "completion_tokens", 0) or 0)
        USAGE["cost_usd"] += float(getattr(usage, "cost", 0) or 0)
    return response.choices[0].message.content or ""


def generate(client: Any, model: str, tweet_text: str, description: str, own_headline: str | None,
             photos: list[Path], *, previous: str = "", feedback: str = "") -> dict:
    story = story_block(tweet_text, description, own_headline)
    source_text = f"{tweet_text}\n{description}"
    steer = ""
    if feedback:
        steer = (f"\n\nTHE EDITOR'S FEEDBACK ON THE CURRENT HEADLINE \"{previous}\"\n{feedback}\n"
                 "Every candidate must do exactly what the feedback asks.")
    request = (f"{story}{steer}\n\nThe attached images are the tweet's photos.\n\n"
               "First write the takeaway: one plain sentence saying what this post is really about, in the "
               f"poster's framing. Then write {CANDIDATES} different candidate headlines that follow every rule and "
               "say that takeaway; vary the wording and hook, not the point."
               + (" Make the first candidate the tweet's own news headline, cleaned up as rule 2 says." if own_headline else "")
               + ' Return only JSON: {"takeaway": "...", "candidates": ["..."]}.')
    answer = parse_json(ask(client, model, RULES, request, photos))
    takeaway = str(answer.get("takeaway", "")).strip()
    raw = [str(value).strip().strip('"') for value in answer.get("candidates", []) if str(value).strip()]
    if own_headline and not feedback:
        raw.append(title_case(own_headline))  # the tweet's own line, as is, always in the running
    checked, seen = [], set()
    for value in raw:
        if value.lower() not in seen:
            seen.add(value.lower())
            checked.append({"headline": value, "issues": check(value, source_text)})
    passing = [item for item in checked if not item["issues"]]
    if not passing:
        notes = "\n".join(f"- {item['headline']}: {', '.join(item['issues'])}" for item in checked)
        retry = parse_json(ask(client, model, RULES, f"{request}\n\nThese failed the hard rules; write new ones:\n{notes}"))
        for value in retry.get("candidates", []):
            value = str(value).strip().strip('"')
            checked.append({"headline": value, "issues": check(value, source_text)})
        passing = [item for item in checked if not item["issues"]]
    if not passing:
        raise RuntimeError("No headline candidate passed the hard rules.")
    numbered = "\n".join(f"{index}. {item['headline']}" for index, item in enumerate(passing, start=1))
    verdict = parse_json(ask(client, model, JUDGE, f"{story}{steer}\n\nTAKEAWAY\n{takeaway}\n\nCANDIDATES\n{numbered}",
                             temperature=0))
    best = int(verdict.get("best", 1)) if str(verdict.get("best", "1")).isdigit() else 1
    if not 1 <= best <= len(passing):
        best = 1
    return {"headline": passing[best - 1]["headline"], "takeaway": takeaway, "reason": verdict.get("reason", ""),
            "tweet_headline": own_headline, "candidates": checked, "model": model}


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tweet-json", type=Path, required=True)
    parser.add_argument("--description", type=Path, help="The finalized description (research included).")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model", default=MODEL)
    args = parser.parse_args(argv)
    try:
        item = tweet_item(args.tweet_json)
        tweet_text = news_description.read_tweet_text(args.tweet_json)
        own = tweet_headline(item)
        photos = photo_paths(args.tweet_json, item)
        result = generate(make_client(), args.model, tweet_text, description_text(args.description), own, photos)
    except Exception as exc:
        print(f"Error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(result["headline"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
