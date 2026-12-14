#!/usr/bin/env python3
"""Watch Telegram, generate previews, and resume Codex after reply approval."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import requests
from dotenv import load_dotenv

try:
    from tools.thoughts import youtube_companion
except ModuleNotFoundError:  # Direct script invocation from outside the repository.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tools.thoughts import youtube_companion
from tools.collections import telegram_ui as collection_ui  # noqa: E402

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None

try:
    from .notify_telegram import split_message
except ImportError:
    from notify_telegram import split_message


REPO_DIR = Path(__file__).resolve().parents[2]
STATE_DIR_NAME = ".automation/watcher"
CRON_BEGIN = "# BEGIN bits-today telegram codex queue"
CRON_END = "# END bits-today telegram codex queue"
ACTIVE_STATUSES = ("generating", "revising", "publishing")
WORKFLOW_TYPES = ("news", "model", "product", "informative", "reel", "meme", "collection", "auto")
POST_LANGUAGES = ("english", "bangla")
CODEX_MODEL = "gpt-6.1-terra"
CODEX_MODEL_REASONING_EFFORT = "medium"
WORKFLOW_LABELS = {
    "news": "News",
    "model": "Model Release",
    "product": "Product Release",
    "informative": "Informative",
    "reel": "Reel",
    "meme": "Meme",
    "collection": "Collection",
    "auto": "Auto Detect",
}
PROGRESS_STAGE_LABELS = {
    "selected": "Workflow selected",
    "fetching": "Fetching and validating source",
    "fetched": "Source fetched and validated",
    "media_ready": "Source media discovered",
    "headline": "Headline generated",
    "research_started": "Researching sources",
    "research_complete": "Research complete",
    "description": "English description generated",
    "generating_items": "Generating post items",
    "items_ready": "Post items generated",
    "preview": "Preview delivered — awaiting approval",
    "revision": "Applying requested revision",
    "publishing_facebook": "Publishing to Facebook",
    "facebook_done": "Facebook publishing complete",
    "publishing_instagram": "Publishing to Instagram",
    "instagram_done": "Instagram publishing complete",
    "completed": "Workflow complete",
    "failed": "Workflow stopped",
    "repairing": "Fixing a problem automatically",
}
X_STATUS_URL_RE = re.compile(
    r"https?://(?:www\.)?(?:x\.com|twitter\.com)/[^/\s]+/status/\d+(?:\?[^\s]*)?",
    re.IGNORECASE,
)
WATCHER_PROMPT_SUFFIX = """This request came from the persistent Telegram watcher.

Follow AGENTS.md through creation and Telegram preview delivery. Do not publish in
this turn. After the latest preview has been sent successfully, stop and wait for
the user to reply exactly `yes` to that preview in Telegram. The watcher will
resume this exact Codex session with that approval. Use
`tools/news/report_progress.py` at every milestone required by AGENTS.md. Do not
use the unattended automatic-publishing exception.

When a step or script fails, do not end the turn: read its error, fix the cause inside the
job folder (rerun it with better input, shorten text that is too long, retry a network call
that dropped) and continue. End without a preview only when the cause is outside the job,
such as an expired token or a service that is down, and then say exactly what the user
needs to do."""


@dataclass(frozen=True)
class Config:
    telegram_token: str
    telegram_chat_id: str
    allowed_user_ids: frozenset[str]
    repo_dir: Path
    state_dir: Path
    database_path: Path
    codex_bin: Path


@dataclass(frozen=True)
class TelegramMessage:
    update_id: int
    message_id: int
    chat_id: str
    sender_id: str | None
    text: str
    reply_to_message_id: int | None
    received_at: str | None


@dataclass(frozen=True)
class TelegramCallback:
    update_id: int
    callback_id: str
    message_id: int
    chat_id: str
    sender_id: str | None
    data: str


@dataclass(frozen=True)
class CodexResult:
    exit_code: int
    session_id: str | None
    stdout_path: Path
    stderr_path: Path
    final_output_path: Path
    receipt_path: Path
    error: str | None


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_config() -> Config:
    load_dotenv(REPO_DIR / ".env")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in .env")

    configured_repo = os.environ.get("CODEX_WATCHER_REPO", "").strip()
    repo_dir = Path(configured_repo or REPO_DIR).resolve()
    configured_state = os.environ.get("CODEX_WATCHER_STATE_DIR", "").strip()
    state_dir = Path(configured_state or repo_dir / STATE_DIR_NAME).resolve()
    configured_database = os.environ.get("CODEX_WATCHER_DB", "").strip()
    database_path = Path(configured_database or state_dir / "watcher.sqlite3").resolve()
    requested_codex = os.environ.get("CODEX_BIN", "").strip()
    discovered_codex = requested_codex or shutil.which("codex") or "/root/.local/bin/codex"
    codex_bin = Path(discovered_codex).resolve()
    if not codex_bin.is_file():
        raise RuntimeError(f"Codex CLI was not found at {codex_bin}")
    allowed_users = frozenset(
        value.strip()
        for value in os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "").split(",")
        if value.strip()
    )
    return Config(
        telegram_token=token,
        telegram_chat_id=chat_id,
        allowed_user_ids=allowed_users,
        repo_dir=repo_dir,
        state_dir=state_dir,
        database_path=database_path,
        codex_bin=codex_bin,
    )


def connect_database(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    connection = sqlite3.connect(path, timeout=30)
    path.chmod(0o600)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_update_id INTEGER NOT NULL UNIQUE,
            chat_id TEXT NOT NULL,
            source_message_id INTEGER NOT NULL,
            sender_id TEXT,
            request_text TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued'
                CHECK (status IN (
                    'queued', 'generating', 'awaiting_approval', 'revising',
                    'publishing', 'completed', 'failed'
                )),
            session_id TEXT,
            turn_count INTEGER NOT NULL DEFAULT 0,
            received_at TEXT,
            started_at TEXT,
            updated_at TEXT NOT NULL,
            finished_at TEXT,
            last_error TEXT,
            final_output TEXT,
            workflow_type TEXT,
            post_language TEXT,
            facebook_language TEXT,
            instagram_language TEXT,
            selector_message_id INTEGER,
            progress_message_id INTEGER,
            UNIQUE(chat_id, source_message_id)
        );

        CREATE INDEX IF NOT EXISTS watcher_jobs_fifo_idx
            ON jobs(status, source_update_id);

        CREATE TABLE IF NOT EXISTS preview_messages (
            message_id INTEGER PRIMARY KEY,
            job_id INTEGER NOT NULL REFERENCES jobs(id),
            turn_number INTEGER NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS preview_messages_job_idx
            ON preview_messages(job_id, active);

        CREATE TABLE IF NOT EXISTS telegram_events (
            update_id INTEGER PRIMARY KEY,
            message_id INTEGER,
            job_id INTEGER REFERENCES jobs(id),
            kind TEXT NOT NULL,
            processed_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS job_progress_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id INTEGER NOT NULL REFERENCES jobs(id),
            stage TEXT NOT NULL,
            detail TEXT,
            created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS job_progress_events_job_idx
            ON job_progress_events(job_id, id);
        """
    )
    existing_columns = {
        str(row["name"])
        for row in connection.execute("PRAGMA table_info(jobs)").fetchall()
    }
    for name, definition in (
        ("workflow_type", "TEXT"),
        ("post_language", "TEXT"),
        ("facebook_language", "TEXT"),
        ("instagram_language", "TEXT"),
        ("selector_message_id", "INTEGER"),
        ("progress_message_id", "INTEGER"),
    ):
        if name not in existing_columns:
            connection.execute(f"ALTER TABLE jobs ADD COLUMN {name} {definition}")
            if name == "workflow_type":
                connection.execute(
                    """
                    UPDATE jobs SET workflow_type = 'auto'
                    WHERE workflow_type IS NULL
                    """
                )
            if name == "post_language":
                connection.execute(
                    """
                    UPDATE jobs SET post_language = 'english'
                    WHERE post_language IS NULL
                    """
                )
            if name in {"facebook_language", "instagram_language"}:
                connection.execute(
                    f"""
                    UPDATE jobs
                    SET {name} = COALESCE(post_language, 'english')
                    WHERE {name} IS NULL AND post_language IS NOT NULL
                    """
                )
    # Preserve delivered previews; only queued jobs adopt the new language policy.
    connection.execute(
        """
        UPDATE jobs SET post_language = 'english', facebook_language = 'english',
                        instagram_language = 'english'
        WHERE status = 'queued' AND workflow_type IS NOT NULL
        """
    )
    connection.commit()
    return connection


def connect_worker_database(path: Path) -> sqlite3.Connection:
    """Open the already-initialized watcher database for one worker thread."""
    connection = sqlite3.connect(path, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=30000")
    return connection


def get_setting(connection: sqlite3.Connection, key: str) -> str | None:
    row = connection.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row["value"])


def set_setting(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute(
        """
        INSERT INTO settings(key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (key, value),
    )


def migrate_queue_offset(config: Config, connection: sqlite3.Connection) -> int:
    current = get_setting(connection, "telegram_offset")
    if current is not None:
        return int(current)
    queue_database = config.repo_dir / ".automation/telegram_codex_queue.sqlite3"
    offset = 0
    if queue_database.is_file():
        old_connection = sqlite3.connect(f"file:{queue_database}?mode=ro", uri=True)
        try:
            row = old_connection.execute(
                "SELECT value FROM settings WHERE key = 'telegram_offset'"
            ).fetchone()
            if row is not None:
                offset = int(row[0])
        finally:
            old_connection.close()
    set_setting(connection, "telegram_offset", str(offset))
    set_setting(connection, "initialized_at", utc_now())
    connection.commit()
    return offset


def fail_interrupted_jobs(connection: sqlite3.Connection) -> list[tuple[int, int, str]]:
    """Jobs a watcher restart cut off (a deploy, a crash). A revision goes back to its live preview; a first build or
    a publish is marked failed with a Retry ready. Returns (job, message to reply to, kind) for each, so the watcher
    can tell the user and offer the Retry button."""
    placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
    rows = connection.execute(
        f"SELECT id, status, source_message_id FROM jobs WHERE status IN ({placeholders})", ACTIVE_STATUSES
    ).fetchall()
    interrupted = []
    for row in rows:
        if row["status"] == "revising":
            connection.execute(
                "UPDATE jobs SET status = 'awaiting_approval', updated_at = ?, last_error = ? WHERE id = ?",
                (utc_now(), "Watcher restarted during a revision; the last preview is still live", row["id"]),
            )
            continue
        kind = "publish" if row["status"] == "publishing" else "start"
        connection.execute(
            """
            UPDATE jobs
            SET status = 'failed', finished_at = ?, updated_at = ?,
                last_error = 'Watcher restarted during an active turn'
            WHERE id = ?
            """,
            (utc_now(), utc_now(), row["id"]),
        )
        set_setting(connection, f"retry:{row['id']}", json.dumps({"kind": kind, "feedback": ""}))
        interrupted.append((int(row["id"]), int(row["source_message_id"]), kind))
    connection.commit()
    return interrupted


def telegram_url(config: Config, method: str) -> str:
    return f"https://api.telegram.org/bot{config.telegram_token}/{method}"


def telegram_call(
    session: requests.Session,
    config: Config,
    method: str,
    data: dict[str, Any],
    *,
    timeout: tuple[int, int] = (10, 65),
) -> Any:
    try:
        response = session.post(
            telegram_url(config, method), data=data, timeout=timeout
        )
    except requests.RequestException as exc:
        raise RuntimeError(
            f"Telegram request failed while calling {method}: {type(exc).__name__}"
        ) from exc
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(
            f"Telegram returned non-JSON HTTP {response.status_code} for {method}"
        ) from exc
    if not response.ok or not payload.get("ok"):
        description = payload.get("description", "unknown Telegram error")
        raise RuntimeError(f"Telegram {method} failed: {description}")
    return payload.get("result")


def get_updates(
    session: requests.Session,
    config: Config,
    offset: int,
    *,
    timeout_seconds: int = 50,
) -> list[dict[str, Any]]:
    result = telegram_call(
        session,
        config,
        "getUpdates",
        {
            "offset": str(offset),
            "limit": "100",
            "timeout": str(timeout_seconds),
            "allowed_updates": json.dumps(["message", "callback_query"]),
        },
        timeout=(10, timeout_seconds + 15),
    )
    if not isinstance(result, list):
        raise RuntimeError("Telegram getUpdates returned an invalid result")
    return result


def send_text(
    session: requests.Session,
    config: Config,
    text: str,
    *,
    reply_to_message_id: int,
    reply_markup: dict[str, Any] | None = None,
) -> list[int]:
    message_ids: list[int] = []
    for chunk in split_message(text):
        data = {
            "chat_id": config.telegram_chat_id,
            "text": chunk,
            "disable_web_page_preview": "true",
            "reply_parameters": json.dumps(
                {
                    "message_id": reply_to_message_id,
                    "allow_sending_without_reply": True,
                },
                separators=(",", ":"),
            ),
        }
        if reply_markup is not None and len(split_message(text)) == 1:
            data["reply_markup"] = json.dumps(reply_markup, separators=(",", ":"))
        result = telegram_call(
            session,
            config,
            "sendMessage",
            data,
            timeout=(10, 30),
        )
        if isinstance(result, dict) and isinstance(result.get("message_id"), int):
            message_ids.append(result["message_id"])
    return message_ids


def edit_text(
    session: requests.Session,
    config: Config,
    message_id: int,
    text: str,
    *,
    reply_markup: dict[str, Any] | None = None,
) -> None:
    data: dict[str, Any] = {
        "chat_id": config.telegram_chat_id,
        "message_id": str(message_id),
        "text": text,
        "disable_web_page_preview": "true",
    }
    data["reply_markup"] = json.dumps(
        reply_markup or {"inline_keyboard": []}, separators=(",", ":")
    )
    telegram_call(session, config, "editMessageText", data, timeout=(10, 30))


def answer_callback(
    session: requests.Session,
    config: Config,
    callback_id: str,
    text: str,
) -> None:
    telegram_call(
        session,
        config,
        "answerCallbackQuery",
        {"callback_query_id": callback_id, "text": text},
        timeout=(10, 30),
    )


def workflow_keyboard(job_id: int) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "News", "callback_data": f"workflow:{job_id}:news"},
                {"text": "Model Release", "callback_data": f"workflow:{job_id}:model"},
            ],
            [
                {"text": "Product Release", "callback_data": f"workflow:{job_id}:product"},
                {"text": "Informative", "callback_data": f"workflow:{job_id}:informative"},
            ],
            [
                {"text": "Reel", "callback_data": f"workflow:{job_id}:reel"},
                {"text": "Meme", "callback_data": f"workflow:{job_id}:meme"},
            ],
            [{"text": "Collect", "callback_data": f"collect:{job_id}"}],
            [{"text": "Cancel", "callback_data": f"workflow:{job_id}:cancel"}],
        ]
    }


def platform_language_keyboard(job_id: int, platform: str) -> dict[str, Any]:
    if platform not in {"facebook", "instagram"}:
        raise ValueError(f"Unsupported platform: {platform}")
    return {
        "inline_keyboard": [
            [
                {
                    "text": "English",
                    "callback_data": f"{platform}_language:{job_id}:english",
                },
            ],
            [
                {
                    "text": "Cancel",
                    "callback_data": f"{platform}_language:{job_id}:cancel",
                }
            ],
        ]
    }


def language_keyboard(job_id: int) -> dict[str, Any]:
    """Compatibility alias for the first, Facebook language selector."""
    return platform_language_keyboard(job_id, "facebook")


def preview_cancel_keyboard(job_id: int, turn_number: int) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {
                    "text": "Cancel",
                    "callback_data": (
                        f"preview_cancel:{job_id}:{turn_number}"
                    ),
                }
            ]
        ]
    }


def parse_message(
    update: dict[str, Any], config: Config
) -> TelegramMessage | None:
    update_id = update.get("update_id")
    message = update.get("message")
    if not isinstance(update_id, int) or not isinstance(message, dict):
        return None
    chat = message.get("chat")
    sender = message.get("from")
    if not isinstance(chat, dict) or str(chat.get("id")) != config.telegram_chat_id:
        return None
    if isinstance(sender, dict) and sender.get("is_bot"):
        return None
    sender_id = str(sender.get("id")) if isinstance(sender, dict) and sender.get("id") else None
    if config.allowed_user_ids and sender_id not in config.allowed_user_ids:
        return None
    message_id = message.get("message_id")
    text = message.get("text")
    if not isinstance(message_id, int) or not isinstance(text, str) or not text.strip():
        return None
    reply = message.get("reply_to_message")
    reply_id = reply.get("message_id") if isinstance(reply, dict) else None
    if not isinstance(reply_id, int):
        reply_id = None
    received_at = None
    if isinstance(message.get("date"), int):
        received_at = datetime.fromtimestamp(message["date"], timezone.utc).isoformat(
            timespec="seconds"
        )
    return TelegramMessage(
        update_id=update_id,
        message_id=message_id,
        chat_id=config.telegram_chat_id,
        sender_id=sender_id,
        text=text.strip(),
        reply_to_message_id=reply_id,
        received_at=received_at,
    )


def parse_callback(
    update: dict[str, Any], config: Config
) -> TelegramCallback | None:
    update_id = update.get("update_id")
    callback = update.get("callback_query")
    if not isinstance(update_id, int) or not isinstance(callback, dict):
        return None
    message = callback.get("message")
    sender = callback.get("from")
    chat = message.get("chat") if isinstance(message, dict) else None
    if not isinstance(chat, dict) or str(chat.get("id")) != config.telegram_chat_id:
        return None
    if isinstance(sender, dict) and sender.get("is_bot"):
        return None
    sender_id = str(sender.get("id")) if isinstance(sender, dict) and sender.get("id") else None
    if config.allowed_user_ids and sender_id not in config.allowed_user_ids:
        return None
    callback_id = callback.get("id")
    message_id = message.get("message_id") if isinstance(message, dict) else None
    data = callback.get("data")
    if not isinstance(callback_id, str) or not isinstance(message_id, int):
        return None
    if not isinstance(data, str):
        return None
    return TelegramCallback(
        update_id=update_id,
        callback_id=callback_id,
        message_id=message_id,
        chat_id=config.telegram_chat_id,
        sender_id=sender_id,
        data=data,
    )


def build_initial_prompt(
    job_id: int,
    request_text: str,
    workflow_type: str = "auto",
    facebook_language: str = "english",
    instagram_language: str | None = None,
) -> str:
    instagram_language = instagram_language or facebook_language
    if workflow_type not in WORKFLOW_TYPES:
        raise ValueError(f"Unsupported workflow type: {workflow_type}")
    if facebook_language not in POST_LANGUAGES:
        raise ValueError(f"Unsupported Facebook language: {facebook_language}")
    if instagram_language not in POST_LANGUAGES:
        raise ValueError(f"Unsupported Instagram language: {instagram_language}")
    route_instruction = (
        "Run the normal one-time news/model/product classification from AGENTS.md."
        if workflow_type == "auto"
        else (
            f"The user manually selected workflow_type `{workflow_type}`. This "
            "trusted selection is authoritative: persist it and do not reclassify."
        )
    )
    return (
        "Read AGENTS.md\n\n"
        f"{route_instruction}\n\n"
        "All workflows are English-only. Use English for every headline, "
        "carousel segment, and caption. Do not translate or append another "
        "language. Pass `--facebook-language english --instagram-language "
        "english` to fetch_tweets.py and persist English for both platforms. "
        "Render one English package and reuse it for Facebook and Instagram.\n\n"
        "TELEGRAM REQUEST START\n"
        f"{request_text.strip()}\n"
        "TELEGRAM REQUEST END\n\n"
        f"Telegram watcher job: {job_id}\n\n"
        "Keep every downloaded and generated artifact for this job inside the "
        "directory specified by BITS_TODAY_JOB_DIR. Do not reuse another job's "
        "artifact directory.\n\n"
        f"{WATCHER_PROMPT_SUFFIX}"
    )


def build_revision_prompt(feedback: str) -> str:
    return (
        "The user replied with revision feedback, not approval. Do not publish. "
        "Apply the feedback to the latest package, send the complete revised preview "
        "to Telegram, and stop for a new exact `yes` approval. Read the current "
        "AGENTS.md and selected WORKFLOW.md. Revised copy and visuals must be "
        "English-only; do not make translation calls.\n\n"
        f"Revision feedback:\n{feedback.strip()}"
    )


def repair_prompt(stage: str, error: str, feedback: str | None = None) -> str:
    """What a Codex workflow's own session is told when one of its steps failed, instead of stopping the job."""
    goal = {
        "generating": "finish building the post and deliver the Telegram preview exactly as the workflow requires",
        "revising": f"apply the user's revision request ({(feedback or '').strip()!r}) and deliver the revised "
                    "Telegram preview",
        "publishing": "finish publishing the approved post",
    }[stage]
    rule = ("Before publishing anything, check what already went out (the progress events, the publisher receipts in "
            "the job folder, any Facebook or Instagram IDs in earlier output) and publish only what is missing; never "
            "post the same thing twice. " if stage == "publishing" else "")
    return (f"The last step of this job stopped with this error:\n\n{error.strip()[:3000]}\n\n"
            "Do not stop here. Find the cause, fix it inside $BITS_TODAY_JOB_DIR (correct the job's own files, rerun "
            "a script with better input, retry a network call that failed), then "
            f"{goal}. Do not edit the repository's code. {rule}If the cause is outside the job (an expired token, a "
            "service that is down), stop and say exactly what the user needs to do. End with one line saying what "
            "was wrong and what you did.")


def parse_session_id(path: Path) -> str | None:
    if not path.is_file():
        return None
    with path.open("r", encoding="utf-8", errors="replace") as source:
        for line in source:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") == "thread.started" and isinstance(
                event.get("thread_id"), str
            ):
                return event["thread_id"]
    return None


def codex_command_prefix(config: Config) -> list[str]:
    """Build the common Codex command with the watcher model explicitly pinned."""
    return [
        str(config.codex_bin),
        "--search",
        "--ask-for-approval",
        "never",
        "--model",
        CODEX_MODEL,
        "--config",
        f'model_reasoning_effort="{CODEX_MODEL_REASONING_EFFORT}"',
    ]


def news_pipeline_for(config: Config, job: sqlite3.Row, job_dir: Path, *, first_turn: bool) -> str:
    """Which news pipeline a job runs. Chosen once, on its first turn, from `.automation/news-pipeline` (set with
    `tools/news_v2/pipeline.py use v1|v2`), and recorded in the job folder so its revisions and approval stay on it."""
    if str(job["workflow_type"] or "") != "news":
        return "v1"
    recorded = job_dir / "pipeline.txt"
    if recorded.is_file():
        return recorded.read_text(encoding="utf-8").strip() or "v1"
    if not first_turn:
        return "v1"
    try:
        choice = (config.repo_dir / ".automation" / "news-pipeline").read_text(encoding="utf-8").strip()
    except OSError:
        choice = "v1"
    choice = choice if choice in ("v1", "v2") else "v1"
    recorded.write_text(choice + "\n", encoding="utf-8")
    return choice


# Workflows run by a fixed script pipeline instead of a Codex turn: (script, state file, name in messages).
SCRIPT_PIPELINES = {
    "news-v2": (("tools", "news_v2", "pipeline.py"), "v2-state.json", "News v2"),
    "meme": (("tools", "viral", "meme_pipeline.py"), "meme-state.json", "Meme"),
    "collection": (("tools", "collections", "pipeline.py"), "collection-state.json", "Collection post"),
}


def invoke_news_v2(
    config: Config,
    job: sqlite3.Row,
    *,
    prompt: str,
    feedback: str | None,
    resume: bool,
    environment: dict[str, str],
    paths: tuple[Path, Path, Path, Path],
    job_dir: Path,
    pipeline_name: str = "news-v2",
    repair: tuple[str, str] | None = None,
) -> CodexResult:
    """A script pipeline's turn: news v2 (tools/news_v2/pipeline.py, a fixed chain around one research session)
    or memes (tools/viral/meme_pipeline.py, no agent). Returns the same result shape as a Codex turn, so preview
    registration, approval and completion stay unchanged."""
    stdout_path, stderr_path, final_output_path, receipt_path = paths
    script, state_name, label = SCRIPT_PIPELINES[pipeline_name]
    pipeline = [sys.executable, str(config.repo_dir.joinpath(*script))]
    if repair is not None:
        stage, error = repair
        command = [*pipeline, "repair", "--stage", stage, "--error", error[:3000], "--feedback", (feedback or "")[:2000]]
    elif not resume and pipeline_name == "collection":
        command = [*pipeline, "start", "--request", str(job["request_text"])]
    elif not resume:
        match = X_STATUS_URL_RE.search(str(job["request_text"]))
        if match is None:
            return CodexResult(1, None, stdout_path, stderr_path, final_output_path, receipt_path,
                               f"{label} could not find an X status URL in the request")
        command = [*pipeline, "start", "--url", match.group(0)]
    elif prompt.strip().lower() == "yes":
        command = [*pipeline, "publish"]
    else:
        command = [*pipeline, "revise", "--feedback", (feedback or prompt).strip()]
    environment = {**environment, "CODEX_BIN": str(config.codex_bin), "BITS_TODAY_FINAL_OUTPUT": str(final_output_path)}
    try:
        with stdout_path.open("w", encoding="utf-8") as stdout_file, stderr_path.open("w", encoding="utf-8") as stderr_file:
            exit_code = subprocess.run(command, text=True, cwd=config.repo_dir, env=environment, stdout=stdout_file,
                                       stderr=stderr_file, check=False).returncode
        error = None if exit_code == 0 else f"{label} exited with status {exit_code}"
    except Exception as exc:
        exit_code, error = -1, f"Could not run {label}: {type(exc).__name__}: {exc}"
    session_id = None
    state_path = job_dir / state_name
    if state_path.is_file():
        try:
            session_id = json.loads(state_path.read_text(encoding="utf-8")).get("session_id")
        except (OSError, ValueError):
            session_id = None
    if error and final_output_path.is_file():
        error = final_output_path.read_text(encoding="utf-8").strip()[:500] or error
    return CodexResult(exit_code, session_id or (str(job["session_id"]) if job["session_id"] else None), stdout_path,
                       stderr_path, final_output_path, receipt_path, error)


def invoke_codex(
    config: Config,
    job: sqlite3.Row,
    *,
    prompt: str,
    reply_to_message_id: int,
    resume: bool,
    feedback: str | None = None,
    repair: tuple[str, str] | None = None,
    suffix: str = "",
) -> CodexResult:
    """One turn of a job. With `repair` (stage, error), the turn fixes a failed step instead: script pipelines run their
    `repair` command, and Codex workflows get a repair prompt in their own session (a fresh one if none exists)."""
    turn = int(job["turn_count"])
    logs_dir = config.state_dir / "logs"
    receipts_dir = config.state_dir / "receipts"
    logs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    receipts_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    stem = f"job-{job['id']}-turn-{turn}{suffix}"
    stdout_path = logs_dir / f"{stem}.jsonl"
    stderr_path = logs_dir / f"{stem}.stderr.log"
    final_output_path = logs_dir / f"{stem}.final.txt"
    receipt_path = receipts_dir / f"{stem}.json"
    job_dir = config.state_dir / "jobs" / f"job-{job['id']}"
    job_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    if repair is not None:
        repair_text = repair_prompt(repair[0], repair[1], feedback)
        prompt = repair_text if job["session_id"] else f"{prompt}\n\n{repair_text}"
        resume = bool(job["session_id"])
    if resume:
        command = [
            *codex_command_prefix(config),
            "--sandbox",
            "danger-full-access",
            "exec",
            "resume",
            "--json",
            "--output-last-message",
            str(final_output_path),
            str(job["session_id"]),
            "-",
        ]
    else:
        command = [
            *codex_command_prefix(config),
            "exec",
            "--sandbox",
            "danger-full-access",
            "--json",
            "--cd",
            str(config.repo_dir),
            "--output-last-message",
            str(final_output_path),
            "-",
        ]

    environment = os.environ.copy()
    environment.update(
        {
            "TELEGRAM_REPLY_TO_MESSAGE_ID": str(reply_to_message_id),
            "TELEGRAM_PREVIEW_RECEIPT_PATH": str(receipt_path),
            "TELEGRAM_WATCHER_JOB_ID": str(job["id"]),
            "BITS_TODAY_WORKFLOW_TYPE": str(job["workflow_type"] or "auto"),
            "BITS_TODAY_POST_LANGUAGE": "english",
            "BITS_TODAY_FACEBOOK_LANGUAGE": "english",
            "BITS_TODAY_INSTAGRAM_LANGUAGE": "english",
            "BITS_TODAY_JOB_DIR": str(job_dir),
        }
    )
    if str(job["workflow_type"] or "") in ("meme", "collection"):
        return invoke_news_v2(config, job, prompt=prompt, feedback=feedback, resume=resume, environment=environment,
                              paths=(stdout_path, stderr_path, final_output_path, receipt_path), job_dir=job_dir,
                              pipeline_name=str(job["workflow_type"]), repair=repair)
    if news_pipeline_for(config, job, job_dir, first_turn=not resume and repair is None) == "v2":
        return invoke_news_v2(config, job, prompt=prompt, feedback=feedback, resume=resume, environment=environment,
                              paths=(stdout_path, stderr_path, final_output_path, receipt_path), job_dir=job_dir,
                              repair=repair)
    try:
        with stdout_path.open("w", encoding="utf-8") as stdout_file, stderr_path.open(
            "w", encoding="utf-8"
        ) as stderr_file:
            result = subprocess.run(
                command,
                input=prompt,
                text=True,
                cwd=config.repo_dir,
                env=environment,
                stdout=stdout_file,
                stderr=stderr_file,
                check=False,
            )
        exit_code = result.returncode
        error = None if exit_code == 0 else f"Codex exited with status {exit_code}"
    except Exception as exc:
        exit_code = -1
        error = f"Could not run Codex: {type(exc).__name__}: {exc}"
    return CodexResult(
        exit_code=exit_code,
        session_id=parse_session_id(stdout_path),
        stdout_path=stdout_path,
        stderr_path=stderr_path,
        final_output_path=final_output_path,
        receipt_path=receipt_path,
        error=error,
    )


def receipt_message_ids(path: Path) -> list[int]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    values = [
        *(payload.get("photo_message_ids") or []),
        *(payload.get("video_message_ids") or []),
        *(payload.get("description_message_ids") or []),
    ]
    message_ids = [value for value in values if isinstance(value, int)]
    if not message_ids:
        raise RuntimeError("The Telegram preview receipt contained no message IDs")
    return list(dict.fromkeys(message_ids))


def register_preview(
    connection: sqlite3.Connection,
    job_id: int,
    turn_number: int,
    receipt_path: Path,
) -> list[int]:
    message_ids = receipt_message_ids(receipt_path)
    connection.execute("BEGIN IMMEDIATE")
    connection.execute(
        "UPDATE preview_messages SET active = 0 WHERE job_id = ?", (job_id,)
    )
    for message_id in message_ids:
        connection.execute(
            """
            INSERT OR REPLACE INTO preview_messages(
                message_id, job_id, turn_number, active, created_at
            ) VALUES (?, ?, ?, 1, ?)
            """,
            (message_id, job_id, turn_number, utc_now()),
        )
    connection.execute(
        """
        UPDATE jobs
        SET status = 'awaiting_approval', updated_at = ?, last_error = NULL
        WHERE id = ?
        """,
        (utc_now(), job_id),
    )
    connection.commit()
    return message_ids


def add_active_preview_message(
    connection: sqlite3.Connection, job_id: int, turn_number: int, message_id: int
) -> None:
    connection.execute(
        """
        INSERT OR REPLACE INTO preview_messages(
            message_id, job_id, turn_number, active, created_at
        ) VALUES (?, ?, ?, 1, ?)
        """,
        (message_id, job_id, turn_number, utc_now()),
    )
    connection.commit()


def mark_failed(
    connection: sqlite3.Connection,
    job_id: int,
    error: str,
    *,
    final_output: str | None = None,
) -> None:
    connection.execute(
        """
        UPDATE jobs SET status = 'failed', updated_at = ?, finished_at = ?,
            last_error = ?, final_output = COALESCE(?, final_output)
        WHERE id = ?
        """,
        (utc_now(), utc_now(), error, final_output, job_id),
    )
    connection.execute(
        "UPDATE preview_messages SET active = 0 WHERE job_id = ?", (job_id,)
    )
    connection.commit()


def cancel_preview_job(
    connection: sqlite3.Connection,
    job_id: int,
    turn_number: int,
    message_id: int,
) -> bool:
    """Cancel only the exact active preview that owns the pressed button."""
    connection.execute("BEGIN IMMEDIATE")
    mapping = connection.execute(
        """
        SELECT 1 FROM preview_messages
        WHERE message_id = ? AND job_id = ? AND turn_number = ? AND active = 1
        """,
        (message_id, job_id, turn_number),
    ).fetchone()
    if mapping is None:
        connection.commit()
        return False
    cursor = connection.execute(
        """
        UPDATE jobs
        SET status = 'failed', updated_at = ?, finished_at = ?,
            last_error = 'Cancelled by user after preview'
        WHERE id = ? AND status = 'awaiting_approval' AND turn_count = ?
        """,
        (utc_now(), utc_now(), job_id, turn_number),
    )
    if cursor.rowcount == 1:
        connection.execute(
            "UPDATE preview_messages SET active = 0 WHERE job_id = ?", (job_id,)
        )
    connection.commit()
    return cursor.rowcount == 1


def latest_progress_failure(
    connection: sqlite3.Connection, job_id: int
) -> str | None:
    row = connection.execute(
        """
        SELECT stage, detail FROM job_progress_events
        WHERE job_id = ? ORDER BY id DESC LIMIT 1
        """,
        (job_id,),
    ).fetchone()
    if row is None or row["stage"] != "failed":
        return None
    detail = str(row["detail"] or "").strip()
    return detail or "Codex reported that the workflow failed"


def read_final_output(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def add_progress_event(
    connection: sqlite3.Connection,
    job_id: int,
    stage: str,
    detail: str | None = None,
) -> None:
    if stage not in PROGRESS_STAGE_LABELS:
        raise ValueError(f"Unsupported progress stage: {stage}")
    normalized_detail = (detail or "").strip() or None
    connection.execute(
        """
        INSERT INTO job_progress_events(job_id, stage, detail, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (job_id, stage, normalized_detail, utc_now()),
    )
    connection.execute(
        "UPDATE jobs SET updated_at = ? WHERE id = ?", (utc_now(), job_id)
    )
    connection.commit()


def render_progress(connection: sqlite3.Connection, job_id: int) -> str:
    job = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if job is None:
        raise ValueError(f"Watcher job {job_id} does not exist")
    events = connection.execute(
        """
        SELECT stage, detail FROM job_progress_events
        WHERE job_id = ? ORDER BY id
        """,
        (job_id,),
    ).fetchall()
    workflow = str(job["workflow_type"] or "awaiting selection")
    facebook_language = str(
        job["facebook_language"] or job["post_language"] or "awaiting selection"
    )
    instagram_language = str(
        job["instagram_language"] or "awaiting selection"
    )
    lines = [
        f"The Bits Today · Job {job_id}",
        f"Workflow: {WORKFLOW_LABELS.get(workflow, workflow.title())}",
        f"Facebook: {facebook_language.title()}",
        f"Instagram: {instagram_language.title()}",
        "",
    ]
    if not events:
        lines.append("○ Choose a workflow to begin.")
    else:
        for index, event in enumerate(events):
            stage = str(event["stage"])
            marker = "✓" if index < len(events) - 1 or stage in {
                "completed", "facebook_done", "instagram_done", "preview"
            } else "●"
            if stage == "failed":
                marker = "!"
            label = PROGRESS_STAGE_LABELS.get(stage, stage.replace("_", " ").title())
            detail = str(event["detail"] or "").strip()
            line = f"{marker} {label}"
            if detail:
                line += f": {detail}"
            lines.append(line)
    lines.extend(
        [
            "",
            "Progress updates appear here. Approval only works by replying to the latest preview package.",
        ]
    )
    return "\n".join(lines)[-4096:]


def update_progress_message(
    session: requests.Session,
    config: Config,
    connection: sqlite3.Connection,
    job_id: int,
) -> None:
    job = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if job is None or not job["progress_message_id"]:
        return
    try:
        edit_text(
            session,
            config,
            int(job["progress_message_id"]),
            render_progress(connection, job_id),
        )
    except RuntimeError as exc:
        if "message is not modified" not in str(exc).lower():
            raise


def report_progress(
    session: requests.Session,
    config: Config,
    connection: sqlite3.Connection,
    job_id: int,
    stage: str,
    detail: str | None = None,
) -> None:
    add_progress_event(connection, job_id, stage, detail)
    update_progress_message(session, config, connection, job_id)


def notify_failure(
    session: requests.Session,
    config: Config,
    job_id: int,
    reply_to_message_id: int,
    error: str,
    retry: tuple[str, str] | None = None,
    connection: sqlite3.Connection | None = None,
) -> None:
    """Tell the user a job stopped. With `retry` (kind, feedback) and a connection, the notice carries a Retry button
    that continues the job from where it stopped: start (building the preview), revise or publish."""
    markup = None
    if retry is not None and connection is not None:
        set_setting(connection, f"retry:{job_id}", json.dumps({"kind": retry[0], "feedback": retry[1]}))
        connection.commit()
        markup = {"inline_keyboard": [[{"text": "Retry", "callback_data": f"retry:{job_id}"}]]}
    ending = ("Tap Retry to continue from where it stopped." if markup else "It will not retry automatically.")
    try:
        send_text(
            session,
            config,
            f"Watcher job {job_id} stopped after an automatic repair attempt. {error.rstrip('.')}. {ending}"
            if markup else f"Watcher job {job_id} stopped safely. {error}. {ending}",
            reply_to_message_id=reply_to_message_id,
            reply_markup=markup,
        )
    except RuntimeError as exc:
        print(f"Could not send Telegram failure notice for job {job_id}: {exc}", file=sys.stderr)


def progress_since(connection: sqlite3.Connection, job_id: int, after_id: int, stages: tuple[str, ...]) -> bool:
    marks = ",".join("?" for _ in stages)
    return connection.execute(
        f"SELECT 1 FROM job_progress_events WHERE job_id = ? AND id > ? AND stage IN ({marks}) LIMIT 1",
        (job_id, after_id, *stages),
    ).fetchone() is not None


def last_progress_id(connection: sqlite3.Connection, job_id: int) -> int:
    row = connection.execute("SELECT MAX(id) FROM job_progress_events WHERE job_id = ?", (job_id,)).fetchone()
    return int(row[0] or 0)


def attempt_repair(
    session: requests.Session,
    config: Config,
    connection: sqlite3.Connection,
    job_id: int,
    stage: str,
    error: str,
    reply_to_message_id: int,
    *,
    base_prompt: str = "",
    feedback: str | None = None,
) -> CodexResult | None:
    """One automatic repair of a failed step (see invoke_codex); None if the repair could not even start."""
    try:
        report_progress(session, config, connection, job_id, "repairing", error[:400])
    except RuntimeError:
        pass
    job = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    try:
        return invoke_codex(config, job, prompt=base_prompt, reply_to_message_id=reply_to_message_id, resume=True,
                            feedback=feedback, repair=(stage, error), suffix="-repair")
    except Exception as exc:  # the repair is a second chance; its own failure must not hide the first error
        print(f"Repair for job {job_id} could not run: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None


def claim_next_job(connection: sqlite3.Connection) -> sqlite3.Row | None:
    connection.execute("BEGIN IMMEDIATE")
    row = connection.execute(
        """
        SELECT * FROM jobs
        WHERE status = 'queued' AND workflow_type IS NOT NULL
          AND facebook_language IS NOT NULL
          AND instagram_language IS NOT NULL
        ORDER BY source_update_id LIMIT 1
        """
    ).fetchone()
    if row is None:
        connection.commit()
        return None
    connection.execute(
        """
        UPDATE jobs
        SET status = 'generating', turn_count = turn_count + 1,
            started_at = COALESCE(started_at, ?), updated_at = ?
        WHERE id = ?
        """,
        (utc_now(), utc_now(), row["id"]),
    )
    youtube_companion.enqueue(connection, row)
    connection.commit()
    return connection.execute("SELECT * FROM jobs WHERE id = ?", (row["id"],)).fetchone()


def process_claimed_job(
    session: requests.Session,
    config: Config,
    connection: sqlite3.Connection,
    job: sqlite3.Row,
) -> None:
    result = invoke_codex(
        config,
        job,
        prompt=build_initial_prompt(
            int(job["id"]),
            str(job["request_text"]),
            str(job["workflow_type"]),
            str(job["facebook_language"]),
            str(job["instagram_language"]),
        ),
        reply_to_message_id=int(job["source_message_id"]),
        resume=False,
    )
    session_id = result.session_id
    if result.exit_code != 0 or not session_id or not result.receipt_path.is_file():
        error = result.error or (
            "Codex did not emit a persistent session ID"
            if not session_id
            else "Codex finished without delivering a Telegram preview"
        )
        if session_id:
            connection.execute("UPDATE jobs SET session_id = ? WHERE id = ?", (session_id, job["id"]))
            connection.commit()
        # A failed step is handed to a repair turn before the job is given up on.
        repaired = attempt_repair(
            session, config, connection, int(job["id"]), "generating", error, int(job["source_message_id"]),
            base_prompt=build_initial_prompt(int(job["id"]), str(job["request_text"]), str(job["workflow_type"]),
                                             str(job["facebook_language"]), str(job["instagram_language"])),
        )
        if repaired is not None and repaired.receipt_path.is_file():
            result = repaired
            session_id = repaired.session_id or session_id or str(job["session_id"] or "") or f"job-{job['id']}"
        else:
            if repaired is not None:
                error = read_final_output(repaired.final_output_path) or repaired.error or error
            mark_failed(connection, int(job["id"]), error)
            try:
                report_progress(
                    session, config, connection, int(job["id"]), "failed", error
                )
            except RuntimeError:
                pass
            notify_failure(
                session,
                config,
                int(job["id"]),
                int(job["source_message_id"]),
                error,
                retry=("start", ""),
                connection=connection,
            )
            return

    connection.execute(
        "UPDATE jobs SET session_id = ?, updated_at = ? WHERE id = ?",
        (session_id, utc_now(), job["id"]),
    )
    connection.commit()
    try:
        preview_ids = register_preview(
            connection, int(job["id"]), int(job["turn_count"]), result.receipt_path
        )
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        error = f"Could not register the Telegram preview receipt: {exc}"
        mark_failed(connection, int(job["id"]), error)
        notify_failure(
            session, config, int(job["id"]), int(job["source_message_id"]), error
        )
        return
    try:
        report_progress(
            session,
            config,
            connection,
            int(job["id"]),
            "preview",
            f"{len(preview_ids)} Telegram messages",
        )
    except RuntimeError as exc:
        print(f"Could not update progress for job {job['id']}: {exc}", file=sys.stderr)
    try:
        instruction_ids = send_text(
            session,
            config,
            (
                f"Preview ready for watcher job {job['id']}. Reply exactly yes to this "
                "message or any message in the latest preview package to publish. "
                "Reply with changes instead to generate a revised preview."
            ),
            reply_to_message_id=preview_ids[-1],
            reply_markup=preview_cancel_keyboard(
                int(job["id"]), int(job["turn_count"])
            ),
        )
    except RuntimeError as exc:
        print(f"Could not send approval instructions for job {job['id']}: {exc}", file=sys.stderr)
        instruction_ids = []
    for message_id in instruction_ids:
        add_active_preview_message(
            connection, int(job["id"]), int(job["turn_count"]), message_id
        )


def process_next_job(
    session: requests.Session, config: Config, connection: sqlite3.Connection
) -> bool:
    """Synchronously process one job; retained for one-shot callers and tests."""
    job = claim_next_job(connection)
    if job is None:
        return False
    process_claimed_job(session, config, connection, job)
    return True


def preview_job_for_reply(
    connection: sqlite3.Connection, reply_to_message_id: int
) -> tuple[sqlite3.Row | None, bool]:
    mapping = connection.execute(
        "SELECT job_id, active FROM preview_messages WHERE message_id = ?",
        (reply_to_message_id,),
    ).fetchone()
    if mapping is None:
        return None, False
    job = connection.execute(
        "SELECT * FROM jobs WHERE id = ?", (mapping["job_id"],)
    ).fetchone()
    return job, bool(mapping["active"])


def record_event(
    connection: sqlite3.Connection,
    message: TelegramMessage | TelegramCallback,
    kind: str,
    job_id: int | None,
) -> None:
    connection.execute(
        """
        INSERT OR IGNORE INTO telegram_events(
            update_id, message_id, job_id, kind, processed_at
        ) VALUES (?, ?, ?, ?, ?)
        """,
        (message.update_id, message.message_id, job_id, kind, utc_now()),
    )
    set_setting(connection, "telegram_offset", str(message.update_id + 1))
    connection.commit()


def enqueue_request(
    connection: sqlite3.Connection,
    message: TelegramMessage,
    *,
    workflow_type: str | None = None,
) -> int:
    if workflow_type is not None and workflow_type not in WORKFLOW_TYPES:
        raise ValueError(f"Unsupported workflow type: {workflow_type}")
    cursor = connection.execute(
        """
        INSERT OR IGNORE INTO jobs(
            source_update_id, chat_id, source_message_id, sender_id,
            request_text, received_at, updated_at, workflow_type,
            post_language, facebook_language, instagram_language
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'english', 'english', 'english')
        """,
        (
            message.update_id,
            message.chat_id,
            message.message_id,
            message.sender_id,
            message.text,
            message.received_at,
            utc_now(),
            workflow_type,
        ),
    )
    if cursor.rowcount == 1:
        job_id = int(cursor.lastrowid)
    else:
        row = connection.execute(
            "SELECT id FROM jobs WHERE source_update_id = ?", (message.update_id,)
        ).fetchone()
        job_id = int(row["id"])
    record_event(connection, message, "queued", job_id)
    return job_id


def set_progress_message(
    connection: sqlite3.Connection, job_id: int, message_id: int
) -> None:
    connection.execute(
        """
        UPDATE jobs
        SET selector_message_id = ?, progress_message_id = ?, updated_at = ?
        WHERE id = ?
        """,
        (message_id, message_id, utc_now(), job_id),
    )
    connection.commit()


def select_workflow(
    connection: sqlite3.Connection, job_id: int, workflow_type: str
) -> bool:
    if workflow_type not in WORKFLOW_TYPES:
        raise ValueError(f"Unsupported workflow type: {workflow_type}")
    cursor = connection.execute(
        """
        UPDATE jobs SET workflow_type = ?, updated_at = ?,
                        post_language = 'english', facebook_language = 'english',
                        instagram_language = 'english'
        WHERE id = ? AND status = 'queued' AND workflow_type IS NULL
        """,
        (workflow_type, utc_now(), job_id),
    )
    connection.commit()
    return cursor.rowcount == 1


def select_platform_language(
    connection: sqlite3.Connection,
    job_id: int,
    platform: str,
    post_language: str,
) -> bool:
    if platform not in {"facebook", "instagram"}:
        raise ValueError(f"Unsupported platform: {platform}")
    if post_language not in POST_LANGUAGES:
        raise ValueError(f"Unsupported post language: {post_language}")
    column = f"{platform}_language"
    prerequisite = (
        "workflow_type IS NOT NULL"
        if platform == "facebook"
        else "facebook_language IS NOT NULL"
    )
    legacy_assignment = ", post_language = ?" if platform == "facebook" else ""
    parameters: tuple[Any, ...] = (
        (post_language, post_language, utc_now(), job_id)
        if platform == "facebook"
        else (post_language, utc_now(), job_id)
    )
    cursor = connection.execute(
        f"""
        UPDATE jobs SET {column} = ?{legacy_assignment}, updated_at = ?
        WHERE id = ? AND status = 'queued' AND {prerequisite}
          AND {column} IS NULL
        """,
        parameters,
    )
    connection.commit()
    return cursor.rowcount == 1


def select_language(
    connection: sqlite3.Connection, job_id: int, post_language: str
) -> bool:
    """Compatibility helper that selects the same language for both platforms."""
    facebook_changed = select_platform_language(
        connection, job_id, "facebook", post_language
    )
    instagram_changed = select_platform_language(
        connection, job_id, "instagram", post_language
    )
    return facebook_changed and instagram_changed


def cancel_pending_job(connection: sqlite3.Connection, job_id: int) -> bool:
    cursor = connection.execute(
        """
        UPDATE jobs
        SET status = 'failed', updated_at = ?, finished_at = ?,
            last_error = 'Cancelled before generation'
        WHERE id = ? AND status = 'queued'
        """,
        (utc_now(), utc_now(), job_id),
    )
    connection.commit()
    return cursor.rowcount == 1


def progress_job_for_reply(
    connection: sqlite3.Connection, message_id: int
) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT * FROM jobs WHERE progress_message_id = ?", (message_id,)
    ).fetchone()


def claim_resume_turn(
    connection: sqlite3.Connection,
    job_id: int,
    *,
    approval: bool,
) -> sqlite3.Row | None:
    status = "publishing" if approval else "revising"
    connection.execute("BEGIN IMMEDIATE")
    cursor = connection.execute(
        """
        UPDATE jobs
        SET status = ?, turn_count = turn_count + 1, updated_at = ?
        WHERE id = ? AND status = 'awaiting_approval'
        """,
        (status, utc_now(), job_id),
    )
    connection.commit()
    if cursor.rowcount != 1:
        return None
    return connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()


def process_claimed_resume(
    session: requests.Session,
    config: Config,
    connection: sqlite3.Connection,
    claimed: sqlite3.Row,
    message: TelegramMessage,
    *,
    approval: bool,
) -> None:
    job_id = int(claimed["id"])
    try:
        report_progress(
            session,
            config,
            connection,
            job_id,
            "publishing_facebook" if approval else "revision",
            None,
        )
    except RuntimeError as exc:
        print(f"Could not update progress for job {job_id}: {exc}", file=sys.stderr)
    started_at = last_progress_id(connection, job_id)
    result = invoke_codex(
        config,
        claimed,
        prompt="yes" if approval else build_revision_prompt(message.text),
        reply_to_message_id=message.message_id,
        resume=True,
        feedback=None if approval else message.text,
    )
    if approval:
        failed = result.exit_code != 0 or latest_progress_failure(connection, job_id) is not None
    else:
        failed = result.exit_code != 0 or not result.receipt_path.is_file()
    if failed:
        error = (latest_progress_failure(connection, job_id) or result.error
                 or ("Codex resume failed" if result.exit_code != 0
                     else "Codex accepted the revision but did not deliver a new Telegram preview"))
        repaired = attempt_repair(session, config, connection, job_id, "publishing" if approval else "revising",
                                  error, message.message_id, feedback=None if approval else message.text)
        if repaired is not None and approval:
            ok = (repaired.exit_code == 0 and latest_progress_failure(connection, job_id) is None
                  and progress_since(connection, job_id, started_at, ("instagram_done", "completed")))
        else:
            ok = repaired is not None and repaired.exit_code == 0 and repaired.receipt_path.is_file()
        if ok:
            result = repaired
        elif not approval:
            # A revision that cannot be applied never ends the job: the last preview stays live for another reply.
            reason = (read_final_output(repaired.final_output_path) if repaired is not None else "") or error
            connection.execute(
                "UPDATE jobs SET status = 'awaiting_approval', updated_at = ?, last_error = ? WHERE id = ?",
                (utc_now(), reason[:1000], job_id),
            )
            connection.commit()
            try:
                report_progress(session, config, connection, job_id, "preview",
                                "Revision not applied; the last preview is still live")
            except RuntimeError:
                pass
            set_setting(connection, f"retry:{job_id}", json.dumps({"kind": "revise", "feedback": message.text}))
            connection.commit()
            try:
                send_text(session, config,
                          f"That change could not be applied: {reason[:600].rstrip('.')}. Your last preview is still "
                          "live: reply to it with changes or yes, or tap Retry to try this change again.",
                          reply_to_message_id=message.message_id,
                          reply_markup={"inline_keyboard": [[{"text": "Retry", "callback_data": f"retry:{job_id}"}]]})
            except RuntimeError as exc:
                print(f"Could not send the revision notice for job {job_id}: {exc}", file=sys.stderr)
            return
        else:
            reason = (read_final_output(repaired.final_output_path) if repaired is not None else "") or error
            mark_failed(connection, job_id, reason, final_output=reason)
            try:
                report_progress(session, config, connection, job_id, "failed", reason[:480])
            except RuntimeError:
                pass
            notify_failure(session, config, job_id, message.message_id, reason[:800], retry=("publish", ""),
                           connection=connection)
            return

    if result.receipt_path.is_file():
        try:
            preview_ids = register_preview(
                connection,
                job_id,
                int(claimed["turn_count"]),
                result.receipt_path,
            )
        except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
            error = f"Could not register the revised Telegram preview receipt: {exc}"
            mark_failed(connection, job_id, error)
            notify_failure(session, config, job_id, message.message_id, error)
            return
        try:
            instruction_ids = send_text(
                session,
                config,
                (
                    f"Revised preview ready for watcher job {job_id}. Reply exactly "
                    "yes to the latest package to publish, or reply with more changes."
                ),
                reply_to_message_id=preview_ids[-1],
                reply_markup=preview_cancel_keyboard(
                    job_id, int(claimed["turn_count"])
                ),
            )
        except RuntimeError as exc:
            print(
                f"Could not send revised approval instructions for job {job_id}: {exc}",
                file=sys.stderr,
            )
            instruction_ids = []
        for message_id in instruction_ids:
            add_active_preview_message(
                connection,
                job_id,
                int(claimed["turn_count"]),
                message_id,
            )
        try:
            report_progress(
                session,
                config,
                connection,
                job_id,
                "preview",
                f"{len(preview_ids)} Telegram messages",
            )
        except RuntimeError:
            pass
        return

    if not approval:
        error = "Codex accepted the revision but did not deliver a new Telegram preview"
        mark_failed(connection, job_id, error)
        notify_failure(session, config, job_id, message.message_id, error)
        return

    reported_failure = latest_progress_failure(connection, job_id)
    if reported_failure:
        error = f"Codex reported a publishing failure: {reported_failure}"
        final_output = read_final_output(result.final_output_path)
        mark_failed(
            connection,
            job_id,
            error,
            final_output=final_output or None,
        )
        try:
            send_text(
                session,
                config,
                final_output or error,
                reply_to_message_id=message.message_id,
            )
        except RuntimeError as exc:
            print(
                f"Could not send partial-result notice for job {job_id}: {exc}",
                file=sys.stderr,
            )
        return

    final_output = read_final_output(result.final_output_path)
    connection.execute(
        """
        UPDATE jobs
        SET status = 'completed', updated_at = ?, finished_at = ?,
            final_output = ?, last_error = NULL
        WHERE id = ?
        """,
        (utc_now(), utc_now(), final_output, job_id),
    )
    connection.execute(
        "UPDATE preview_messages SET active = 0 WHERE job_id = ?", (job_id,)
    )
    connection.commit()
    try:
        report_progress(
            session, config, connection, job_id, "completed", None
        )
    except RuntimeError as exc:
        print(f"Could not update progress for job {job_id}: {exc}", file=sys.stderr)
    try:
        send_text(
            session,
            config,
            final_output or f"Watcher job {job_id} completed successfully.",
            reply_to_message_id=message.message_id,
        )
    except RuntimeError as exc:
        print(f"Could not send completion notice for job {job_id}: {exc}", file=sys.stderr)


def process_resume(
    session: requests.Session,
    config: Config,
    connection: sqlite3.Connection,
    job: sqlite3.Row,
    message: TelegramMessage,
    *,
    approval: bool,
) -> None:
    """Synchronously resume one job; retained for one-shot callers and tests."""
    claimed = claim_resume_turn(connection, int(job["id"]), approval=approval)
    if claimed is None:
        return
    process_claimed_resume(
        session,
        config,
        connection,
        claimed,
        message,
        approval=approval,
    )


class UnlimitedJobRunner:
    """Run every claimed watcher turn in its own unbounded worker thread."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._threads: dict[str, threading.Thread] = {}

    def _launch(self, key: str, target: Any, *args: Any) -> bool:
        def run() -> None:
            try:
                target(*args)
            finally:
                with self._lock:
                    self._threads.pop(key, None)

        with self._lock:
            existing = self._threads.get(key)
            if existing is not None and existing.is_alive():
                return False
            thread = threading.Thread(
                target=run,
                name=f"bits-today-{key}",
                daemon=True,
            )
            self._threads[key] = thread
        try:
            thread.start()
        except Exception:
            with self._lock:
                self._threads.pop(key, None)
            raise
        return True

    def _record_unexpected_failure(
        self,
        session: requests.Session,
        connection: sqlite3.Connection,
        job_id: int,
        reply_to_message_id: int,
        exc: Exception,
    ) -> None:
        error = f"Watcher worker crashed: {type(exc).__name__}: {exc}"
        try:
            mark_failed(connection, job_id, error)
            report_progress(
                session, self.config, connection, job_id, "failed", error
            )
        except Exception as report_exc:
            print(
                f"Could not record worker failure for job {job_id}: {report_exc}",
                file=sys.stderr,
                flush=True,
            )
        published = connection.execute(
            "SELECT 1 FROM job_progress_events WHERE job_id = ? AND stage LIKE 'publishing%' LIMIT 1", (job_id,)
        ).fetchone()
        notify_failure(
            session,
            self.config,
            job_id,
            reply_to_message_id,
            error,
            retry=("publish" if published else "start", ""),
            connection=connection,
        )

    def _run_initial(self, job: sqlite3.Row) -> None:
        connection = connect_worker_database(self.config.database_path)
        try:
            with requests.Session() as session:
                try:
                    process_claimed_job(session, self.config, connection, job)
                except Exception as exc:
                    self._record_unexpected_failure(
                        session,
                        connection,
                        int(job["id"]),
                        int(job["source_message_id"]),
                        exc,
                    )
        finally:
            connection.close()

    def _run_resume(
        self,
        claimed: sqlite3.Row,
        message: TelegramMessage,
        approval: bool,
    ) -> None:
        connection = connect_worker_database(self.config.database_path)
        try:
            with requests.Session() as session:
                try:
                    process_claimed_resume(
                        session,
                        self.config,
                        connection,
                        claimed,
                        message,
                        approval=approval,
                    )
                except Exception as exc:
                    self._record_unexpected_failure(
                        session,
                        connection,
                        int(claimed["id"]),
                        message.message_id,
                        exc,
                    )
        finally:
            connection.close()

    def start_initial(self, job: sqlite3.Row) -> bool:
        key = f"job-{job['id']}-turn-{job['turn_count']}"
        return self._launch(key, self._run_initial, job)

    def start_resume(
        self,
        claimed: sqlite3.Row,
        message: TelegramMessage,
        *,
        approval: bool,
    ) -> bool:
        key = f"job-{claimed['id']}-turn-{claimed['turn_count']}"
        return self._launch(key, self._run_resume, claimed, message, approval)

    @property
    def active_count(self) -> int:
        with self._lock:
            return sum(thread.is_alive() for thread in self._threads.values())

    def wait_for_idle(self, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                threads = list(self._threads.values())
            if not threads:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            for thread in threads:
                thread.join(min(remaining, 0.05))


def dispatch_ready_jobs(
    config: Config,
    connection: sqlite3.Connection,
    runner: UnlimitedJobRunner,
) -> int:
    """Claim and launch every currently ready job without a concurrency cap."""
    launched = 0
    while True:
        job = claim_next_job(connection)
        if job is None:
            return launched
        try:
            started = runner.start_initial(job)
        except Exception as exc:
            error = f"Could not start watcher worker: {type(exc).__name__}: {exc}"
            mark_failed(connection, int(job["id"]), error)
            print(error, file=sys.stderr, flush=True)
            continue
        if not started:
            error = "A worker for this watcher turn is already active"
            mark_failed(connection, int(job["id"]), error)
            print(f"Job {job['id']}: {error}", file=sys.stderr, flush=True)
            continue
        launched += 1


def retry_job(
    session: requests.Session,
    config: Config,
    connection: sqlite3.Connection,
    callback: TelegramCallback,
    job_id: int,
    runner: "UnlimitedJobRunner | None",
) -> None:
    """The Retry button: continue a stopped job from where it stopped. A first preview is queued again (script
    pipelines skip the steps already done), a publish runs again (it skips what already went out), and a revision is
    asked again on the live preview."""
    job = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    try:
        saved = json.loads(get_setting(connection, f"retry:{job_id}") or "{}")
    except json.JSONDecodeError:
        saved = {}
    kind = saved.get("kind")
    answer = lambda text: answer_callback(session, config, callback.callback_id, text)  # noqa: E731
    if job is None or kind not in ("start", "publish", "revise"):
        record_event(connection, callback, "ignored_stale_callback", None)
        answer("There is nothing to retry for this job.")
        return
    if kind == "start" and job["status"] == "failed":
        connection.execute(
            "UPDATE jobs SET status = 'queued', last_error = NULL, finished_at = NULL, updated_at = ? WHERE id = ?",
            (utc_now(), job_id),
        )
        connection.commit()
        record_event(connection, callback, "retry_start", job_id)
        answer("Retrying from where it stopped.")
        try:
            report_progress(session, config, connection, job_id, "repairing", "Retrying from where it stopped")
        except RuntimeError:
            pass
        return
    if kind in ("publish", "revise") and job["status"] in ("failed", "awaiting_approval"):
        approval = kind == "publish"
        if job["status"] == "failed":
            connection.execute("UPDATE jobs SET status = 'awaiting_approval', updated_at = ? WHERE id = ?",
                               (utc_now(), job_id))
            connection.commit()
        claimed = claim_resume_turn(connection, job_id, approval=approval)
        if claimed is None:
            answer("This job is already running.")
            return
        record_event(connection, callback, f"retry_{kind}", job_id)
        answer("Publishing again; anything already posted is skipped." if approval else "Trying that change again.")
        message = TelegramMessage(update_id=callback.update_id, message_id=callback.message_id,
                                  chat_id=callback.chat_id, sender_id=callback.sender_id,
                                  text="yes" if approval else str(saved.get("feedback") or ""),
                                  reply_to_message_id=None, received_at=utc_now())
        if runner is None:
            process_claimed_resume(session, config, connection, claimed, message, approval=approval)
        else:
            runner.start_resume(claimed, message, approval=approval)
        return
    record_event(connection, callback, "ignored_stale_callback", job_id)
    answer("This job is no longer waiting for a retry.")


def handle_update(
    session: requests.Session,
    config: Config,
    connection: sqlite3.Connection,
    update: dict[str, Any],
    runner: UnlimitedJobRunner | None = None,
) -> None:
    update_id = update.get("update_id")
    if not isinstance(update_id, int):
        return
    if connection.execute(
        "SELECT 1 FROM telegram_events WHERE update_id = ?", (update_id,)
    ).fetchone():
        set_setting(connection, "telegram_offset", str(update_id + 1))
        connection.commit()
        return
    callback = parse_callback(update, config)
    if callback is not None:
        if youtube_companion.CALLBACK.fullmatch(callback.data):
            try:
                result = youtube_companion.forward_decision(session, callback)
            except RuntimeError:
                answer_callback(
                    session, config, callback.callback_id,
                    "YouTube service unavailable. Please try this button again.",
                )
                record_event(connection, callback, "youtube_service_unavailable", None)
                return
            record_event(connection, callback, "youtube_" + result["review_status"], None)
            answer_callback(session, config, callback.callback_id, result["message"])
            if result["review_status"] in {"title_pending", "cancelled"}:
                edit_text(
                    session, config, callback.message_id,
                    "YouTube companion\n\n" + result["message"],
                    reply_markup={"inline_keyboard": [[{
                        "text": "Cancel YouTube upload",
                        "callback_data": callback.data[:-1] + "c",
                    }]]} if result["review_status"] == "title_pending" else None,
                )
            return
        preview_cancel_match = re.fullmatch(
            r"preview_cancel:(\d+):(\d+)",
            callback.data,
        )
        if preview_cancel_match is not None:
            job_id = int(preview_cancel_match.group(1))
            turn_number = int(preview_cancel_match.group(2))
            changed = cancel_preview_job(
                connection,
                job_id,
                turn_number,
                callback.message_id,
            )
            record_event(
                connection,
                callback,
                "preview_cancelled" if changed else "ignored_stale_callback",
                job_id if changed else None,
            )
            answer_callback(
                session,
                config,
                callback.callback_id,
                (
                    "Cancelled. Nothing was published."
                    if changed
                    else "This preview is no longer active."
                ),
            )
            if changed:
                try:
                    report_progress(
                        session,
                        config,
                        connection,
                        job_id,
                        "failed",
                        "Cancelled by user after preview",
                    )
                except RuntimeError as exc:
                    print(
                        f"Could not update progress for job {job_id}: {exc}",
                        file=sys.stderr,
                    )
                try:
                    edit_text(
                        session,
                        config,
                        callback.message_id,
                        (
                            f"The Bits Today · Job {job_id}\n\n"
                            "Cancelled after preview. Nothing was published."
                        ),
                    )
                except RuntimeError as exc:
                    print(
                        f"Could not edit cancelled preview message for job {job_id}: {exc}",
                        file=sys.stderr,
                    )
            return
        if collection_ui.handles(callback.data):
            collection_ui.handle_callback(sys.modules[__name__], session, config, connection, callback)
            return
        retry_match = re.fullmatch(r"retry:(\d+)", callback.data)
        if retry_match is not None:
            retry_job(session, config, connection, callback, int(retry_match.group(1)), runner)
            return
        workflow_match = re.fullmatch(
            r"workflow:(\d+):(news|model|product|informative|reel|meme|auto|cancel)",
            callback.data,
        )
        facebook_language_match = re.fullmatch(
            r"facebook_language:(\d+):(english|bangla|cancel)",
            callback.data,
        )
        instagram_language_match = re.fullmatch(
            r"instagram_language:(\d+):(english|bangla|cancel)",
            callback.data,
        )
        language_match = facebook_language_match or instagram_language_match
        match = workflow_match or language_match
        if match is None:
            record_event(connection, callback, "ignored_callback", None)
            answer_callback(session, config, callback.callback_id, "This button is not recognized.")
            return
        job_id = int(match.group(1))
        choice = match.group(2)
        job = connection.execute(
            "SELECT * FROM jobs WHERE id = ? AND selector_message_id = ?",
            (job_id, callback.message_id),
        ).fetchone()
        if job is None:
            record_event(connection, callback, "ignored_stale_callback", None)
            answer_callback(session, config, callback.callback_id, "This selector is no longer active.")
            return
        if choice == "cancel":
            changed = cancel_pending_job(connection, job_id)
            record_event(connection, callback, "cancelled" if changed else "ignored_stale_callback", job_id)
            answer_callback(
                session,
                config,
                callback.callback_id,
                "Cancelled." if changed else "This job has already started.",
            )
            if changed:
                edit_text(
                    session,
                    config,
                    callback.message_id,
                    f"The Bits Today · Job {job_id}\n\n! Cancelled before generation.",
                )
            return
        if language_match is not None:
            # Buttons left on a pre-upgrade dashboard must not re-enable translation.
            changed = connection.execute(
                """UPDATE jobs SET post_language = 'english',
                       facebook_language = 'english', instagram_language = 'english',
                       updated_at = ? WHERE id = ? AND status = 'queued'
                       AND workflow_type IS NOT NULL""",
                (utc_now(), job_id),
            ).rowcount == 1
            connection.commit()
            record_event(
                connection,
                callback,
                "english_policy_applied" if changed else "ignored_stale_callback",
                job_id,
            )
            answer_callback(
                session,
                config,
                callback.callback_id,
                "All workflows now use English." if changed else "This job has already started.",
            )
            if changed:
                report_progress(session, config, connection, job_id, "selected", "English")
            return
        changed = select_workflow(connection, job_id, choice)
        record_event(
            connection,
            callback,
            "workflow_selected" if changed else "ignored_stale_callback",
            job_id,
        )
        answer_callback(
            session,
            config,
            callback.callback_id,
            (
                f"{WORKFLOW_LABELS[choice]} selected."
                if changed
                else "This job has already been selected."
            ),
        )
        if changed:
            report_progress(
                session, config, connection, job_id, "selected",
                f"{WORKFLOW_LABELS[choice]} · English",
            )
        return
    message = parse_message(update, config)
    if message is None:
        set_setting(connection, "telegram_offset", str(update_id + 1))
        connection.commit()
        return
    # Handle bound YouTube title replies BEFORE commands, URLs or carousel yes/revisions.
    # The marker is just a hint: the backend checks the saved prompt ID and approver.
    if youtube_companion.is_title_reply(update):
        try:
            result = youtube_companion.forward_title_reply(session, message)
        except RuntimeError as exc:
            result = {"review_status": "service_unavailable", "message": str(exc)}
        record_event(connection, message, "youtube_title_" + result["review_status"], None)
        send_text(session, config, result["message"], reply_to_message_id=message.message_id)
        return
    if collection_ui.handle_reply(sys.modules[__name__], session, config, connection, message):
        return
    if collection_ui.COMMAND.match(message.text):
        collection_ui.show_list(sys.modules[__name__], session, config, connection, message)
        return
    if message.text.startswith("/"):
        command_match = re.match(
            r"^/(news|model|product|informative|reel|meme|auto)(?:@\w+)?\s+(.+)$",
            message.text,
            re.IGNORECASE | re.DOTALL,
        )
        if command_match is None:
            record_event(connection, message, "ignored_command", None)
            send_text(
                session,
                config,
                "Send an X status URL, or use /news, /model, /product, "
                "/informative, /reel, /meme, or /auto followed by the URL. "
                "/m opens the dashboard with your collections.",
                reply_to_message_id=message.message_id,
            )
            return
        workflow_type = command_match.group(1).lower()
        request_text = command_match.group(2).strip()
        if X_STATUS_URL_RE.search(request_text) is None:
            record_event(connection, message, "invalid_request", None)
            send_text(
                session,
                config,
                "I could not find an X/Twitter status URL in that command.",
                reply_to_message_id=message.message_id,
            )
            return
        direct_message = TelegramMessage(
            update_id=message.update_id,
            message_id=message.message_id,
            chat_id=message.chat_id,
            sender_id=message.sender_id,
            text=request_text,
            reply_to_message_id=message.reply_to_message_id,
            received_at=message.received_at,
        )
        job_id = enqueue_request(
            connection, direct_message, workflow_type=workflow_type
        )
        try:
            ids = send_text(
                session,
                config,
                (
                    f"The Bits Today · Job {job_id}\n"
                    f"Workflow: {WORKFLOW_LABELS[workflow_type]}\n\n"
                    "English · Ready to generate."
                ),
                reply_to_message_id=message.message_id,
                reply_markup={"inline_keyboard": []},
            )
        except RuntimeError as exc:
            mark_failed(connection, job_id, f"Could not create progress dashboard: {exc}")
            return
        if not ids:
            mark_failed(connection, job_id, "Telegram returned no progress message")
            return
        set_progress_message(connection, job_id, ids[0])
        return

    job = None
    active = False
    if message.reply_to_message_id is not None:
        job, active = preview_job_for_reply(connection, message.reply_to_message_id)
    if job is not None:
        if not active or job["status"] != "awaiting_approval":
            record_event(connection, message, "ignored_stale_reply", int(job["id"]))
            send_text(
                session,
                config,
                "That preview is no longer current. Reply to the latest preview package.",
                reply_to_message_id=message.message_id,
            )
            return
        approval = message.text == "yes"
        record_event(
            connection,
            message,
            "approval" if approval else "revision",
            int(job["id"]),
        )
        if runner is None:
            process_resume(
                session,
                config,
                connection,
                job,
                message,
                approval=approval,
            )
            return
        claimed = claim_resume_turn(
            connection,
            int(job["id"]),
            approval=approval,
        )
        if claimed is None:
            send_text(
                session,
                config,
                "That preview is already being processed.",
                reply_to_message_id=message.message_id,
            )
            return
        try:
            started = runner.start_resume(
                claimed,
                message,
                approval=approval,
            )
        except Exception as exc:
            error = f"Could not start watcher worker: {type(exc).__name__}: {exc}"
            mark_failed(connection, int(job["id"]), error)
            notify_failure(
                session,
                config,
                int(job["id"]),
                message.message_id,
                error,
            )
            return
        if not started:
            error = "A worker for this watcher turn is already active"
            mark_failed(connection, int(job["id"]), error)
            notify_failure(
                session,
                config,
                int(job["id"]),
                message.message_id,
                error,
            )
        return

    if message.reply_to_message_id is not None:
        progress_job = progress_job_for_reply(
            connection, message.reply_to_message_id
        )
        if progress_job is not None:
            record_event(
                connection,
                message,
                "ignored_progress_reply",
                int(progress_job["id"]),
            )
            send_text(
                session,
                config,
                "That message only shows progress. Reply to the latest preview package for revisions or approval.",
                reply_to_message_id=message.message_id,
            )
            return

    if message.text == "yes":
        record_event(connection, message, "ignored_unthreaded_approval", None)
        send_text(
            session,
            config,
            "Approval was not applied. Reply exactly yes to the latest preview message.",
            reply_to_message_id=message.message_id,
        )
        return
    if X_STATUS_URL_RE.search(message.text) is None:
        record_event(connection, message, "invalid_request", None)
        send_text(
            session,
            config,
            "Send an X/Twitter status URL to start a post for The Bits Today.",
            reply_to_message_id=message.message_id,
        )
        return
    job_id = enqueue_request(connection, message)
    try:
        selector_ids = send_text(
            session,
            config,
            (
                f"The Bits Today · Job {job_id}\n\n"
                "Choose the workflow for this X post."
            ),
            reply_to_message_id=message.message_id,
            reply_markup=workflow_keyboard(job_id),
        )
    except RuntimeError as exc:
        mark_failed(connection, job_id, f"Could not send workflow selector: {exc}")
        return
    if not selector_ids:
        mark_failed(connection, job_id, "Telegram returned no workflow selector message")
        return
    set_progress_message(connection, job_id, selector_ids[0])


def queue_status(connection: sqlite3.Connection) -> dict[str, Any]:
    counts = {
        row["status"]: int(row["count"])
        for row in connection.execute(
            "SELECT status, COUNT(*) AS count FROM jobs GROUP BY status"
        )
    }
    jobs = [
        dict(row)
        for row in connection.execute(
            """
            SELECT id, source_message_id, workflow_type, post_language,
                   facebook_language, instagram_language,
                   progress_message_id,
                   status, session_id, turn_count,
                   received_at, updated_at, finished_at, last_error
            FROM jobs ORDER BY id DESC LIMIT 20
            """
        )
    ]
    return {
        "telegram_offset": get_setting(connection, "telegram_offset"),
        "counts": counts,
        "recent_jobs": jobs,
    }


def without_managed_cron_block(crontab_text: str) -> str:
    lines: list[str] = []
    inside = False
    for line in crontab_text.splitlines():
        if line.strip() == CRON_BEGIN:
            inside = True
            continue
        if line.strip() == CRON_END:
            inside = False
            continue
        if not inside:
            lines.append(line)
    return "\n".join(lines).strip()


def pause_managed_cron() -> bool:
    current = subprocess.run(
        ["/usr/bin/crontab", "-l"], text=True, capture_output=True, check=False
    )
    if current.returncode == 1:
        return False
    if current.returncode != 0:
        raise RuntimeError(current.stderr.strip() or "Could not read root crontab")
    cleaned = without_managed_cron_block(current.stdout)
    changed = cleaned.strip() != current.stdout.strip()
    if changed:
        result = subprocess.run(
            ["/usr/bin/crontab", "-"],
            input=(cleaned + "\n") if cleaned else "",
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "Could not update root crontab")
    return changed


@contextmanager
def watcher_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a+", encoding="utf-8") as lock_file:
        path.chmod(0o600)
        if fcntl is not None:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError(
                    "Another Telegram watcher process is already running"
                ) from exc
            yield
            return

        if msvcrt is None:
            raise RuntimeError("No supported process-locking implementation is available")
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write("\0")
            lock_file.flush()
        lock_file.seek(0)
        try:
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError(
                "Another Telegram watcher process is already running"
            ) from exc
        try:
            yield
        finally:
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)


def watch(config: Config, connection: sqlite3.Connection) -> None:
    migrate_queue_offset(config, connection)
    interrupted = fail_interrupted_jobs(connection)
    if interrupted:
        print(json.dumps({"interrupted_jobs": [job_id for job_id, _, _ in interrupted]}), flush=True)
    runner = UnlimitedJobRunner(config)
    with requests.Session() as session:
        for job_id, reply_to, kind in interrupted:
            notify_failure(session, config, job_id, reply_to,
                           "The watcher restarted while this job was " + ("publishing" if kind == "publish" else "running"),
                           retry=(kind, ""), connection=connection)
        while True:
            try:
                dispatch_ready_jobs(config, connection, runner)
                companion = youtube_companion.flush_one(connection, session)
                if companion:
                    send_text(
                        session, config,
                        "YouTube companion queued. A separate thumbnail/video approval will follow; the carousel continues unchanged."
                        if companion["submitted"] else
                        "The YouTube companion could not be queued yet and will retry. The carousel continues unchanged.",
                        reply_to_message_id=companion["reply_to"],
                    )
                offset = int(get_setting(connection, "telegram_offset") or "0")
                updates = get_updates(session, config, offset)
                for update in sorted(updates, key=lambda item: int(item.get("update_id", -1))):
                    handle_update(
                        session,
                        config,
                        connection,
                        update,
                        runner=runner,
                    )
                dispatch_ready_jobs(config, connection, runner)
            except (
                OSError,
                RuntimeError,
                ValueError,
                json.JSONDecodeError,
                sqlite3.Error,
            ) as exc:
                print(f"Watcher error: {exc}", file=sys.stderr, flush=True)
                time.sleep(5)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--watch", action="store_true", help="run the long-polling watcher")
    action.add_argument("--initialize", action="store_true", help="initialize state and migrate the cron queue offset")
    action.add_argument("--status", action="store_true", help="print watcher status")
    action.add_argument("--pause-cron", action="store_true", help="remove only the managed hourly cron block")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.pause_cron:
        print(json.dumps({"managed_cron_paused": pause_managed_cron()}))
        return 0
    config = load_config()
    connection = connect_database(config.database_path)
    try:
        if args.initialize:
            offset = migrate_queue_offset(config, connection)
            print(json.dumps({"initialized": True, "telegram_offset": offset}))
            return 0
        if args.status:
            migrate_queue_offset(config, connection)
            print(json.dumps(queue_status(connection), ensure_ascii=False, indent=2))
            return 0
        with watcher_lock(config.state_dir / "watcher.lock"):
            watch(config, connection)
        return 0
    finally:
        connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
