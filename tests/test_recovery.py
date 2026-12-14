"""A failed step is repaired, a failed revision keeps the live preview, and a stopped job can be retried; plus the
fixes for the errors seen on the VM (long copy, empty answers, big Telegram albums, photo-only posts)."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools.news import copy_model, fetch_tweets, fit_text, generate_description, notify_telegram
from tools.news import telegram_codex_watcher as watcher


def result(root: Path, name: str, *, exit_code: int = 0, receipt: bool = False, session: str | None = "s-1",
           final: str = "") -> watcher.CodexResult:
    receipt_path = root / f"{name}.receipt.json"
    if receipt:
        receipt_path.write_text(json.dumps({"photo_message_ids": [501, 502], "description_message_ids": [503]}),
                                encoding="utf-8")
    final_path = root / f"{name}.final.txt"
    final_path.write_text(final, encoding="utf-8")
    return watcher.CodexResult(exit_code, session, root / f"{name}.jsonl", root / f"{name}.err", final_path,
                               receipt_path, None if exit_code == 0 else f"{name} exited {exit_code}")


class WatcherRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.connection = watcher.connect_database(self.root / "watcher.sqlite3")
        self.config = watcher.Config("secret", "-99", frozenset({"7"}), self.root, self.root / "state",
                                     self.root / "watcher.sqlite3", self.root / "codex")
        self.sent: list[tuple] = []
        self.next_id = 10
        self.patches = [
            patch.object(watcher, "send_text", side_effect=lambda s, c, text, reply_to_message_id, reply_markup=None:
                         self.sent.append((text, reply_markup)) or [900 + len(self.sent)]),
            patch.object(watcher, "report_progress"),
            patch.object(watcher, "answer_callback", side_effect=lambda *a: self.sent.append(("answer", a[-1]))),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self) -> None:
        for item in self.patches:
            item.stop()
        self.connection.close()
        self.temporary.cleanup()

    def job(self, status: str, workflow: str = "model"):
        cursor = self.connection.execute(
            """INSERT INTO jobs(source_update_id, chat_id, source_message_id, sender_id, request_text, status,
                                session_id, turn_count, updated_at, workflow_type, facebook_language,
                                instagram_language)
               VALUES (?, '-99', ?, '7', 'https://x.com/a/status/1', ?, 's-1', 1, ?, ?, 'english', 'english')""",
            (self.next_id, self.next_id, status, watcher.utc_now(), workflow))
        self.next_id += 1
        self.connection.commit()
        return self.connection.execute("SELECT * FROM jobs WHERE id = ?", (cursor.lastrowid,)).fetchone()

    def test_a_failed_first_build_is_repaired_and_its_preview_delivered(self) -> None:
        job = self.job("generating")
        turns = [result(self.root, "first", exit_code=1), result(self.root, "repair", receipt=True)]
        with patch.object(watcher, "invoke_codex", side_effect=turns) as invoke:
            watcher.process_claimed_job(None, self.config, self.connection, job)
        self.assertEqual(invoke.call_args_list[1].kwargs["repair"][0], "generating")
        row = self.connection.execute("SELECT status FROM jobs WHERE id = ?", (job["id"],)).fetchone()
        self.assertEqual(row["status"], "awaiting_approval")

    def test_a_build_that_cannot_be_repaired_offers_retry_which_requeues_it(self) -> None:
        job = self.job("generating")
        turns = [result(self.root, "first", exit_code=1), result(self.root, "repair", exit_code=1, final="Token expired")]
        with patch.object(watcher, "invoke_codex", side_effect=turns):
            watcher.process_claimed_job(None, self.config, self.connection, job)
        text, markup = self.sent[-1]
        self.assertIn("Token expired", text)
        self.assertEqual(markup["inline_keyboard"][0][0]["callback_data"], f"retry:{job['id']}")
        callback = watcher.TelegramCallback(5, "cb", 77, "-99", "7", f"retry:{job['id']}")
        with patch.object(watcher, "record_event"):
            watcher.retry_job(None, self.config, self.connection, callback, int(job["id"]), None)
        self.assertEqual(self.connection.execute("SELECT status FROM jobs WHERE id = ?", (job["id"],)).fetchone()[0],
                         "queued")

    def test_a_failed_revision_keeps_the_live_preview_and_can_be_retried(self) -> None:
        job = self.job("awaiting_approval")
        watcher.add_active_preview_message(self.connection, int(job["id"]), 1, 700)
        claimed = watcher.claim_resume_turn(self.connection, int(job["id"]), approval=False)
        message = watcher.TelegramMessage(6, 80, "-99", "7", "move the deez notz one to the end", 700, "now")
        turns = [result(self.root, "rev", exit_code=1), result(self.root, "rev-repair", exit_code=1, final="No such post")]
        with patch.object(watcher, "invoke_codex", side_effect=turns):
            watcher.process_claimed_resume(None, self.config, self.connection, claimed, message, approval=False)
        row = self.connection.execute("SELECT status FROM jobs WHERE id = ?", (job["id"],)).fetchone()
        self.assertEqual(row["status"], "awaiting_approval")
        found, active = watcher.preview_job_for_reply(self.connection, 700)
        self.assertTrue(active)
        self.assertIn("still live", self.sent[-1][0])
        callback = watcher.TelegramCallback(7, "cb2", 81, "-99", "7", f"retry:{job['id']}")
        with patch.object(watcher, "record_event"), patch.object(watcher, "process_claimed_resume") as resume:
            watcher.retry_job(None, self.config, self.connection, callback, int(job["id"]), None)
        self.assertEqual(resume.call_args.args[4].text, "move the deez notz one to the end")
        self.assertFalse(resume.call_args.kwargs["approval"])

    def test_a_failed_publish_is_repaired_once_then_offers_retry(self) -> None:
        job = self.job("awaiting_approval")
        claimed = watcher.claim_resume_turn(self.connection, int(job["id"]), approval=True)
        message = watcher.TelegramMessage(8, 90, "-99", "7", "yes", 700, "now")

        def failing_publish(*args, **kwargs):
            watcher.add_progress_event(self.connection, int(job["id"]), "failed", "Instagram timed out")
            return result(self.root, "pub" + str(kwargs.get("suffix", "")), exit_code=0)

        with patch.object(watcher, "invoke_codex", side_effect=failing_publish) as invoke:
            watcher.process_claimed_resume(None, self.config, self.connection, claimed, message, approval=True)
        self.assertEqual(invoke.call_args_list[1].kwargs["repair"][0], "publishing")
        self.assertEqual(self.connection.execute("SELECT status FROM jobs WHERE id = ?", (job["id"],)).fetchone()[0],
                         "failed")
        self.assertEqual(json.loads(watcher.get_setting(self.connection, f"retry:{job['id']}"))["kind"], "publish")

    def test_a_restart_sends_revisions_back_to_their_preview_and_readies_retry_for_the_rest(self) -> None:
        revising, generating = self.job("revising"), self.job("generating")
        interrupted = watcher.fail_interrupted_jobs(self.connection)
        self.assertEqual([(job_id, kind) for job_id, _, kind in interrupted], [(generating["id"], "start")])
        status = dict(self.connection.execute("SELECT id, status FROM jobs").fetchall())
        self.assertEqual(status[revising["id"]], "awaiting_approval")
        self.assertEqual(status[generating["id"]], "failed")



class PipelineRerunTests(unittest.TestCase):
    def test_a_v2_publish_rerun_skips_facebook_when_it_already_posted(self) -> None:
        from tools.news_v2 import pipeline

        with tempfile.TemporaryDirectory() as directory:
            job = pipeline.Job(Path(directory))
            job.package.mkdir()
            (job.package / "carousel.json").write_text(json.dumps({"primary_image": "a.png", "secondary_images": []}),
                                                       encoding="utf-8")
            job.captions.mkdir()
            job.save(facebook={"facebook_image_urls": ["https://cdn/a.jpg"], "facebook_post_id": "fb-1"})
            calls = []

            def fake_run(command, **kwargs):
                calls.append(command[1])
                return SimpleNamespace(returncode=0, stderr="",
                                       stdout=json.dumps({"instagram_media_id": "ig-1", "instagram_permalink": "p"}))

            environment = {"BITS_TODAY_JOB_DIR": directory, "BITS_TODAY_FINAL_OUTPUT": str(Path(directory) / "f.txt")}
            with patch.dict(os.environ, environment), patch.object(pipeline, "progress"), \
                    patch.object(pipeline.subprocess, "run", side_effect=fake_run):
                pipeline.main(["publish"])
                pipeline.main(["publish"])
            self.assertEqual(calls, ["tools/news/publish_instagram.py"])  # Facebook skipped; the second rerun posts nothing
            self.assertIn("Already published", (Path(directory) / "f.txt").read_text(encoding="utf-8"))


class CopyFixTests(unittest.TestCase):
    def test_long_copy_is_cut_at_a_sentence_not_failed(self) -> None:
        text = "First sentence is here. Second sentence about the U.S. market runs on and on. Third one."
        fitted = fit_text.fit(text, 70)
        self.assertEqual(fitted, "First sentence is here.")
        self.assertLessEqual(len(fit_text.fit("word " * 100, 90)), 90)

    def test_a_long_description_is_rewritten_then_trimmed_instead_of_failing(self) -> None:
        long_text = ("A sentence that goes on. " * 80).strip()
        responses = iter([SimpleNamespace(output_text=long_text), SimpleNamespace(output_text=long_text)])
        client = SimpleNamespace(responses=SimpleNamespace(create=lambda **kwargs: next(responses)))
        text = generate_description.generate_description(client, "source", max_output_tokens=700)
        self.assertLessEqual(len(text), generate_description.MAX_ENGLISH_DESCRIPTION_CHARACTERS)
        self.assertTrue(text.endswith("."))

    def test_an_empty_answer_is_asked_again_then_falls_back(self) -> None:
        empty = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=""))], usage=None)
        chat = SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: empty))
        with patch.object(copy_model, "fallback_text", return_value="From the fallback.") as fallback:
            response = copy_model._Responses(SimpleNamespace(chat=chat)).create(input="hi", max_output_tokens=100)
        self.assertEqual(response.output_text, "From the fallback.")
        fallback.assert_called_once()


class TelegramAndFetchTests(unittest.TestCase):
    def test_big_albums_are_split_under_the_upload_limit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            slides = []
            for index in range(5):
                path = Path(directory) / f"{index}.mp4"
                path.write_bytes(b"0" * (20 * 1024 * 1024))
                slides.append(path)
            batches = notify_telegram.album_batches(slides)
        self.assertEqual(batches, [[0, 1], [2, 3], [4]])

    def test_a_dropped_connection_is_retried(self) -> None:
        import requests

        good = SimpleNamespace(status_code=200, ok=True, json=lambda: {"ok": True, "result": {"message_id": 1}})
        replies = iter([requests.ConnectionError("dropped"), good])

        def post(*args, **kwargs):
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return reply

        session = SimpleNamespace(post=post)
        with patch.object(notify_telegram.time, "sleep"):
            sent = notify_telegram.call_telegram(session, SimpleNamespace(bot_token="t"), "sendMessage", data={})
        self.assertEqual(sent, {"message_id": 1})

    def test_a_photo_only_post_counts_as_content(self) -> None:
        self.assertTrue(fetch_tweets.has_content({"text": "", "media": {"all": [{"type": "photo"}]}}))
        self.assertFalse(fetch_tweets.has_content({"text": ""}))


if __name__ == "__main__":
    unittest.main()
