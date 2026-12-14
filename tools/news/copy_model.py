"""The copywriting model: DeepSeek V4.1 Flash 1017 through OpenRouter (headlines alone use Opus 5.5, in
headline.py), behind the OpenAI Responses interface the copy scripts
already call (`client.responses.create(model=..., input=[...], max_output_tokens=..., reasoning=...)`).

Every copy script gets its client from `tools.news.generate_description.make_client()`, which returns this when
OPENROUTER_API_KEY is set; image generation keeps its own OpenAI client. The `model` a script passes (an OpenAI text
model name) is replaced by COPY_MODEL; set BITS_TODAY_COPY_MODEL to try another OpenRouter model.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

BASE_URL = "https://openrouter.ai/api/v1"
THINKING_ROOM = 4000  # tokens on top of a script's own output budget, for the model's thinking
COPY_MODEL = os.getenv("BITS_TODAY_COPY_MODEL", "deepseek/deepseek-v4.1-flash-1017")  # headlines alone use Opus


@dataclass
class Response:
    output_text: str
    output: list
    usage: Any = None


def chat_content(content: Any) -> Any:
    """Responses-style content parts -> chat-completions parts."""
    if isinstance(content, str):
        return content
    parts = []
    for part in content or []:
        kind = part.get("type")
        if kind in ("input_text", "text", "output_text"):
            parts.append({"type": "text", "text": part.get("text", "")})
        elif kind in ("input_image", "image_url"):
            url = part.get("image_url")
            url = url.get("url") if isinstance(url, dict) else url
            parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


FALLBACK_MODEL = "gpt-5.6-luna"  # what the copy scripts were written for, called directly through OpenAI


def fallback_text(input: Any, max_output_tokens: int | None, model: str | None) -> str:
    """The same request through OpenAI, when DeepSeek gives nothing; "" when that is unavailable too."""
    if not os.getenv("OPENAI_API_KEY", "").strip():
        return ""
    try:
        from openai import OpenAI

        response = OpenAI().responses.create(model=model or FALLBACK_MODEL, input=input,
                                             max_output_tokens=max(int(max_output_tokens or 1000), 1500))
        return (getattr(response, "output_text", "") or "").strip()
    except Exception:  # the fallback must never be the thing that breaks a post
        return ""


class _Responses:
    def __init__(self, client: Any):
        self.client = client

    def create(self, *, input: Any, max_output_tokens: int | None = None, model: str | None = None,
               **_: Any) -> Response:
        messages = ([{"role": "user", "content": input}] if isinstance(input, str) else
                    [{"role": item.get("role", "user"), "content": chat_content(item.get("content"))} for item in input])
        # DeepSeek thinks before it answers, and even on "low" effort it could spend 6,000 tokens thinking about a
        # strict copy request and return nothing (model jobs 1091 and 1096 failed this way). Copy needs no thinking,
        # so it is switched off. An empty answer or an API error is asked once more, then the job falls back to the
        # OpenAI model the script was written for, so copy never stops a post.
        budget = max(int(max_output_tokens or 1000) * 2, 2000)
        response, text, problem = None, "", None
        for _attempt in range(2):
            try:
                response = self.client.chat.completions.create(
                    model=COPY_MODEL, messages=messages, max_tokens=budget,
                    extra_body={"usage": {"include": True}, "reasoning": {"enabled": False}})
            except Exception as exc:  # a dropped connection or a provider error: try again, then fall back
                problem = exc
                continue
            text = (response.choices[0].message.content or "").strip()
            if text:
                return Response(output_text=text, output=[], usage=getattr(response, "usage", None))
        fallback = fallback_text(input, max_output_tokens, model)
        if fallback:
            return Response(output_text=fallback, output=[])
        if problem is not None:
            raise problem
        return Response(output_text=text, output=[], usage=getattr(response, "usage", None))


class CopyClient:
    """What the copy scripts call `client`: only `.responses.create` is used."""

    def __init__(self) -> None:
        from openai import OpenAI

        self.responses = _Responses(OpenAI(base_url=BASE_URL, api_key=os.environ["OPENROUTER_API_KEY"]))


def available() -> bool:
    return bool(os.getenv("OPENROUTER_API_KEY", "").strip()) and os.getenv("BITS_TODAY_COPY_MODEL", "") != "openai"
