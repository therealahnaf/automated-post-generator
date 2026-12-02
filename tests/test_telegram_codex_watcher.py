import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tools.news import telegram_codex_watcher as watcher


class TelegramCodexWatcherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.connection = watcher.connect_database(self.root / "watcher.sqlite3")
        self.config = watcher.Config(
            telegram_token="secret",
            telegram_chat_id="-99",
            allowed_user_ids=frozenset({"7"}),
            repo_dir=self.root,
            state_dir=self.root / "state",
            database_path=self.root / "watcher.sqlite3",
            codex_bin=self.root / "codex",
        )

    def tearDown(self) -> None:
        self.connection.close()
        self.temporary.cleanup()

    def insert_job(self, *, status: str = "awaiting_approval") -> int:
        cursor = self.connection.execute(
            """
            INSERT INTO jobs(
                source_update_id, chat_id, source_message_id, sender_id,
                request_text, status, session_id, turn_count, updated_at
            ) VALUES (10, '-99', 20, '7', 'request', ?, 'session-1', 1, ?)
            """,
            (status, watcher.utc_now()),
        )
        self.connection.commit()
        return int(cursor.lastrowid)

    def test_initial_prompt_requires_preview_and_not_automatic_publish(self) -> None:
        prompt = watcher.build_initial_prompt(3, "https://x.com/example/status/1")
        self.assertTrue(prompt.startswith("Read AGENTS.md\n\n"))
        self.assertIn(
            "TELEGRAM REQUEST START\n"
            "https://x.com/example/status/1\n"
            "TELEGRAM REQUEST END",
            prompt,
        )
        self.assertIn("BITS_TODAY_JOB_DIR", prompt)
        self.assertNotIn("classify it once", prompt)
        self.assertIn("Do not publish in\nthis turn", prompt)
        self.assertNotIn(
            "NO NEED TO SEND PREVIEW. AUTOMATICALLY POST THE GENERATED POST",
            prompt,
        )

    def test_manual_workflow_prompt_is_authoritative(self) -> None:
        prompt = watcher.build_initial_prompt(
            3,
            "https://x.com/example/status/1",
            "reel",
            "bangla",
            "english",
        )
        self.assertIn("manually selected workflow_type `reel`", prompt)
        self.assertIn("do not reclassify", prompt)
        self.assertIn("All workflows are English-only", prompt)
        self.assertIn("--facebook-language english", prompt)
        self.assertIn("--instagram-language english", prompt)
        self.assertNotIn("--facebook-language bangla", prompt)

    def test_informative_workflow_uses_english_despite_legacy_selection(self) -> None:
        prompt = watcher.build_initial_prompt(
            4,
            "https://x.com/example/status/2",
            "informative",
            "english",
            "bangla",
        )
        self.assertIn(
            "manually selected workflow_type `informative`",
            prompt,
        )
        self.assertIn("All workflows are English-only", prompt)
        self.assertIn("Do not translate or append another language", prompt)
        self.assertEqual(
            watcher.WORKFLOW_LABELS["informative"],
            "Informative",
        )

    def test_pending_selection_is_not_claimed(self) -> None:
        message = watcher.TelegramMessage(
            update_id=50,
            message_id=60,
            chat_id="-99",
            sender_id="7",
            text="https://x.com/example/status/1",
            reply_to_message_id=None,
            received_at=watcher.utc_now(),
        )
        job_id = watcher.enqueue_request(self.connection, message)
        self.assertIsNone(watcher.claim_next_job(self.connection))
        self.assertTrue(watcher.select_workflow(self.connection, job_id, "news"))
        claimed = watcher.claim_next_job(self.connection)
        self.assertEqual(claimed["id"], job_id)
        self.assertEqual(claimed["workflow_type"], "news")
        self.assertEqual(claimed["post_language"], "english")
        self.assertEqual(claimed["facebook_language"], "english")
        self.assertEqual(claimed["instagram_language"], "english")

    def test_upgrade_normalizes_queued_jobs_and_preserves_existing_previews(self) -> None:
        queued_id = self.insert_job(status="queued")
        self.connection.execute(
            "UPDATE jobs SET workflow_type='news', post_language='bangla', "
            "facebook_language='bangla', instagram_language=NULL WHERE id=?",
            (queued_id,),
        )
        self.connection.execute(
            "INSERT INTO jobs(source_update_id, chat_id, source_message_id, request_text, "
            "status, updated_at, workflow_type, post_language, facebook_language, instagram_language) "
            "VALUES (11, '-99', 21, 'old preview', 'awaiting_approval', ?, "
            "'model', 'bangla', 'bangla', 'bangla')",
            (watcher.utc_now(),),
        )
        self.connection.commit()
        upgraded = watcher.connect_database(self.root / "watcher.sqlite3")
        try:
            queued = upgraded.execute("SELECT * FROM jobs WHERE id=?", (queued_id,)).fetchone()
            preview = upgraded.execute("SELECT * FROM jobs WHERE source_update_id=11").fetchone()
            self.assertEqual(queued["facebook_language"], "english")
            self.assertEqual(queued["instagram_language"], "english")
            self.assertEqual(preview["status"], "awaiting_approval")
            self.assertEqual(preview["facebook_language"], "bangla")
            self.assertEqual(watcher.claim_next_job(upgraded)["id"], queued_id)
        finally:
            upgraded.close()

    def test_direct_command_queues_full_request_without_language_selector(self) -> None:
        update = {"update_id": 80, "message": {
            "message_id": 90, "chat": {"id": -99}, "from": {"id": 7},
            "text": "/news https://x.com/example/status/123\nFocus on privacy.",
        }}
        session = Mock()
        session.post.return_value = Mock(
            ok=True, status_code=200,
            json=Mock(return_value={"ok": True, "result": {"message_id": 91}}),
        )
        watcher.handle_update(session, self.config, self.connection, update)
        job = watcher.claim_next_job(self.connection)
        self.assertEqual(job["workflow_type"], "news")
        self.assertEqual(job["request_text"], "https://x.com/example/status/123\nFocus on privacy.")
        self.assertEqual(job["facebook_language"], "english")
        self.assertEqual(job["instagram_language"], "english")
        self.assertEqual(json.loads(session.post.call_args.kwargs["data"]["reply_markup"]),
                         {"inline_keyboard": []})

    def test_resume_turn_can_only_be_claimed_once(self) -> None:
        job_id = self.insert_job()
        claimed = watcher.claim_resume_turn(
            self.connection,
            job_id,
            approval=True,
        )
        duplicate = watcher.claim_resume_turn(
            self.connection,
            job_id,
            approval=True,
        )
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["status"], "publishing")
        self.assertIsNone(duplicate)

    def test_dispatch_launches_every_ready_job_concurrently(self) -> None:
        for index in range(3):
            self.connection.execute(
                """
                INSERT INTO jobs(
                    source_update_id, chat_id, source_message_id, sender_id,
                    request_text, status, turn_count, updated_at,
                    workflow_type, post_language,
                    facebook_language, instagram_language
                ) VALUES (?, '-99', ?, '7', 'request', 'queued', 0, ?,
                          'news', 'english', 'english', 'bangla')
                """,
                (100 + index, 200 + index, watcher.utc_now()),
            )
        self.connection.commit()

        started: set[int] = set()
        started_lock = threading.Lock()
        all_started = threading.Event()
        release = threading.Event()

        def hold_worker(session, config, connection, job) -> None:
            del session, config, connection
            with started_lock:
                started.add(int(job["id"]))
                if len(started) == 3:
                    all_started.set()
            release.wait(5)

        runner = watcher.UnlimitedJobRunner(self.config)
        with patch.object(watcher, "process_claimed_job", side_effect=hold_worker):
            launched = watcher.dispatch_ready_jobs(
                self.config,
                self.connection,
                runner,
            )
            self.assertEqual(launched, 3)
            self.assertTrue(all_started.wait(2))
            self.assertEqual(runner.active_count, 3)
            release.set()
            self.assertTrue(runner.wait_for_idle(2))

        statuses = {
            str(row["status"])
            for row in self.connection.execute(
                "SELECT status FROM jobs WHERE source_update_id >= 100"
            )
        }
        self.assertEqual(statuses, {"generating"})

    def test_workflow_keyboard_has_all_choices_and_cancel(self) -> None:
        keyboard = watcher.workflow_keyboard(42)
        values = [
            button["callback_data"]
            for row in keyboard["inline_keyboard"]
            for button in row
        ]
        self.assertEqual(
            values,
            [
                "workflow:42:news",
                "workflow:42:model",
                "workflow:42:product",
                "workflow:42:informative",
                "workflow:42:reel",
                "workflow:42:meme",
                "collect:42",
                "workflow:42:cancel",
            ],
        )

    def test_platform_language_keyboards_are_independent(self) -> None:
        for platform in ("facebook", "instagram"):
            keyboard = watcher.platform_language_keyboard(42, platform)
            values = [
                button["callback_data"]
                for row in keyboard["inline_keyboard"]
                for button in row
            ]
            self.assertEqual(
                values,
                [
                    f"{platform}_language:42:english",
                    f"{platform}_language:42:cancel",
                ],
            )

    def test_preview_cancel_keyboard_is_scoped_to_job_and_turn(self) -> None:
        keyboard = watcher.preview_cancel_keyboard(42, 3)
        self.assertEqual(
            keyboard,
            {
                "inline_keyboard": [
                    [
                        {
                            "text": "Cancel",
                            "callback_data": "preview_cancel:42:3",
                        }
                    ]
                ]
            },
        )

    def test_active_preview_cancel_stops_job_and_deactivates_approval(self) -> None:
        job_id = self.insert_job()
        watcher.add_active_preview_message(self.connection, job_id, 1, 500)
        update = {
            "update_id": 74,
            "callback_query": {
                "id": "callback-cancel-preview",
                "data": f"preview_cancel:{job_id}:1",
                "from": {"id": 7, "is_bot": False},
                "message": {"message_id": 500, "chat": {"id": -99}},
            },
        }
        session = Mock()
        session.post.side_effect = [
            Mock(
                ok=True,
                status_code=200,
                json=Mock(return_value={"ok": True, "result": True}),
            ),
            Mock(
                ok=True,
                status_code=200,
                json=Mock(return_value={"ok": True, "result": True}),
            ),
        ]

        watcher.handle_update(session, self.config, self.connection, update)

        job = self.connection.execute(
            "SELECT * FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        preview = self.connection.execute(
            "SELECT * FROM preview_messages WHERE message_id = 500"
        ).fetchone()
        event = self.connection.execute(
            "SELECT * FROM telegram_events WHERE update_id = 74"
        ).fetchone()
        progress = self.connection.execute(
            """
            SELECT stage, detail FROM job_progress_events
            WHERE job_id = ? ORDER BY id DESC LIMIT 1
            """,
            (job_id,),
        ).fetchone()
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["last_error"], "Cancelled by user after preview")
        self.assertEqual(preview["active"], 0)
        self.assertEqual(event["kind"], "preview_cancelled")
        self.assertEqual(progress["stage"], "failed")
        self.assertEqual(progress["detail"], "Cancelled by user after preview")
        self.assertTrue(
            session.post.call_args_list[0].args[0].endswith(
                "/answerCallbackQuery"
            )
        )
        self.assertTrue(
            session.post.call_args_list[1].args[0].endswith("/editMessageText")
        )
        edited_payload = session.post.call_args_list[1].kwargs["data"]
        self.assertEqual(
            json.loads(edited_payload["reply_markup"]),
            {"inline_keyboard": []},
        )

    def test_stale_preview_cancel_cannot_stop_current_job(self) -> None:
        job_id = self.insert_job()
        watcher.add_active_preview_message(self.connection, job_id, 1, 500)
        update = {
            "update_id": 75,
            "callback_query": {
                "id": "callback-stale-preview",
                "data": f"preview_cancel:{job_id}:2",
                "from": {"id": 7, "is_bot": False},
                "message": {"message_id": 500, "chat": {"id": -99}},
            },
        }
        session = Mock()
        session.post.return_value = Mock(
            ok=True,
            status_code=200,
            json=Mock(return_value={"ok": True, "result": True}),
        )

        watcher.handle_update(session, self.config, self.connection, update)

        job = self.connection.execute(
            "SELECT * FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        preview = self.connection.execute(
            "SELECT * FROM preview_messages WHERE message_id = 500"
        ).fetchone()
        event = self.connection.execute(
            "SELECT * FROM telegram_events WHERE update_id = 75"
        ).fetchone()
        self.assertEqual(job["status"], "awaiting_approval")
        self.assertEqual(preview["active"], 1)
        self.assertEqual(event["kind"], "ignored_stale_callback")
        self.assertEqual(session.post.call_count, 1)

    def test_callback_selection_persists_and_edits_dashboard(self) -> None:
        message = watcher.TelegramMessage(
            update_id=70,
            message_id=80,
            chat_id="-99",
            sender_id="7",
            text="https://x.com/example/status/2",
            reply_to_message_id=None,
            received_at=watcher.utc_now(),
        )
        job_id = watcher.enqueue_request(self.connection, message)
        watcher.set_progress_message(self.connection, job_id, 81)
        update = {
            "update_id": 71,
            "callback_query": {
                "id": "callback-1",
                "data": f"workflow:{job_id}:model",
                "from": {"id": 7, "is_bot": False},
                "message": {"message_id": 81, "chat": {"id": -99}},
            },
        }
        responses = [
            {"ok": True, "result": True},
            {"ok": True, "result": {"message_id": 81}},
        ]
        session = Mock()
        session.post.side_effect = [
            Mock(ok=True, status_code=200, json=Mock(return_value=item))
            for item in responses
        ]
        watcher.handle_update(session, self.config, self.connection, update)
        facebook_update = {
            "update_id": 72,
            "callback_query": {
                "id": "callback-2",
                "data": f"facebook_language:{job_id}:bangla",
                "from": {"id": 7, "is_bot": False},
                "message": {"message_id": 81, "chat": {"id": -99}},
            },
        }
        facebook_session = Mock()
        facebook_session.post.side_effect = [
            Mock(
                ok=True,
                status_code=200,
                json=Mock(return_value={"ok": True, "result": True}),
            ),
            Mock(
                ok=True,
                status_code=200,
                json=Mock(return_value={"ok": True, "result": {"message_id": 81}}),
            ),
        ]
        watcher.handle_update(
            facebook_session,
            self.config,
            self.connection,
            facebook_update,
        )
        instagram_update = {
            "update_id": 73,
            "callback_query": {
                "id": "callback-3",
                "data": f"instagram_language:{job_id}:english",
                "from": {"id": 7, "is_bot": False},
                "message": {"message_id": 81, "chat": {"id": -99}},
            },
        }
        instagram_session = Mock()
        instagram_session.post.side_effect = [
            Mock(
                ok=True,
                status_code=200,
                json=Mock(return_value={"ok": True, "result": True}),
            ),
            Mock(
                ok=True,
                status_code=200,
                json=Mock(return_value={"ok": True, "result": {"message_id": 81}}),
            ),
        ]
        watcher.handle_update(
            instagram_session,
            self.config,
            self.connection,
            instagram_update,
        )
        job = self.connection.execute(
            "SELECT * FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        self.assertEqual(job["workflow_type"], "model")
        self.assertEqual(job["post_language"], "english")
        self.assertEqual(job["facebook_language"], "english")
        self.assertEqual(job["instagram_language"], "english")
        self.assertTrue(session.post.call_args_list[0].args[0].endswith("/answerCallbackQuery"))
        self.assertTrue(session.post.call_args_list[1].args[0].endswith("/editMessageText"))
        rendered = watcher.render_progress(self.connection, job_id)
        self.assertIn("Model Release", rendered)
        self.assertIn("Facebook: English", rendered)
        self.assertIn("Instagram: English", rendered)
        self.assertIn("Workflow selected", rendered)

    def test_revision_prompt_cannot_be_mistaken_for_approval(self) -> None:
        prompt = watcher.build_revision_prompt("Make the headline shorter")
        self.assertIn("not approval", prompt)
        self.assertIn("Do not publish", prompt)
        self.assertIn("Make the headline shorter", prompt)

    def test_blank_optional_paths_use_watcher_defaults(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "TELEGRAM_BOT_TOKEN": "secret",
                "TELEGRAM_CHAT_ID": "-99",
                "CODEX_WATCHER_REPO": "",
                "CODEX_WATCHER_STATE_DIR": "",
                "CODEX_WATCHER_DB": "",
            },
            clear=False,
        ):
            config = watcher.load_config()
        self.assertEqual(config.repo_dir, watcher.REPO_DIR)
        self.assertEqual(config.state_dir, watcher.REPO_DIR / ".automation/watcher")
        self.assertEqual(config.database_path, config.state_dir / "watcher.sqlite3")

    def test_parse_message_requires_configured_chat_and_sender(self) -> None:
        update = {
            "update_id": 30,
            "message": {
                "message_id": 40,
                "date": 1_700_000_000,
                "chat": {"id": -99},
                "from": {"id": 7, "is_bot": False},
                "text": " yes ",
                "reply_to_message": {"message_id": 25},
            },
        }
        message = watcher.parse_message(update, self.config)
        self.assertEqual(message.text, "yes")
        self.assertEqual(message.reply_to_message_id, 25)
        update["message"]["from"]["id"] = 8
        self.assertIsNone(watcher.parse_message(update, self.config))

    def test_preview_registration_invalidates_the_previous_package(self) -> None:
        job_id = self.insert_job()
        first = self.root / "first.json"
        second = self.root / "second.json"
        first.write_text(
            json.dumps({"photo_message_ids": [101], "description_message_ids": [102]}),
            encoding="utf-8",
        )
        second.write_text(
            json.dumps({"photo_message_ids": [201], "description_message_ids": [202]}),
            encoding="utf-8",
        )
        watcher.register_preview(self.connection, job_id, 1, first)
        watcher.register_preview(self.connection, job_id, 2, second)

        old_job, old_active = watcher.preview_job_for_reply(self.connection, 101)
        new_job, new_active = watcher.preview_job_for_reply(self.connection, 202)
        self.assertEqual(old_job["id"], job_id)
        self.assertFalse(old_active)
        self.assertEqual(new_job["id"], job_id)
        self.assertTrue(new_active)

    def test_migrates_offset_from_preserved_cron_queue(self) -> None:
        automation = self.root / ".automation"
        automation.mkdir()
        old_database = automation / "telegram_codex_queue.sqlite3"
        old_connection = sqlite3.connect(old_database)
        old_connection.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT)")
        old_connection.execute(
            "INSERT INTO settings(key, value) VALUES ('telegram_offset', '1234')"
        )
        old_connection.commit()
        old_connection.close()

        self.assertEqual(watcher.migrate_queue_offset(self.config, self.connection), 1234)
        self.assertEqual(watcher.get_setting(self.connection, "telegram_offset"), "1234")

    def test_schema_migration_backfills_existing_jobs_as_auto(self) -> None:
        legacy_path = self.root / "legacy.sqlite3"
        legacy = sqlite3.connect(legacy_path)
        legacy.executescript(
            """
            CREATE TABLE jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_update_id INTEGER NOT NULL UNIQUE,
                chat_id TEXT NOT NULL,
                source_message_id INTEGER NOT NULL,
                sender_id TEXT,
                request_text TEXT NOT NULL,
                status TEXT NOT NULL,
                session_id TEXT,
                turn_count INTEGER NOT NULL DEFAULT 0,
                received_at TEXT,
                started_at TEXT,
                updated_at TEXT NOT NULL,
                finished_at TEXT,
                last_error TEXT,
                final_output TEXT,
                UNIQUE(chat_id, source_message_id)
            );
            INSERT INTO jobs(
                source_update_id, chat_id, source_message_id, request_text,
                status, updated_at
            ) VALUES (1, '-99', 2, 'legacy request', 'queued', 'now');
            """
        )
        legacy.commit()
        legacy.close()
        migrated = watcher.connect_database(legacy_path)
        try:
            row = migrated.execute("SELECT * FROM jobs WHERE id = 1").fetchone()
            self.assertEqual(row["workflow_type"], "auto")
            self.assertEqual(row["post_language"], "english")
            self.assertEqual(row["facebook_language"], "english")
            self.assertEqual(row["instagram_language"], "english")
            self.assertIn("progress_message_id", row.keys())
        finally:
            migrated.close()

    def test_extracts_session_id_from_jsonl(self) -> None:
        output = self.root / "codex.jsonl"
        output.write_text(
            '{"type":"turn.started"}\n'
            '{"type":"thread.started","thread_id":"session-42"}\n',
            encoding="utf-8",
        )
        self.assertEqual(watcher.parse_session_id(output), "session-42")

    def test_latest_progress_failure_only_uses_the_latest_event(self) -> None:
        job_id = self.insert_job()
        watcher.add_progress_event(self.connection, job_id, "failed", "Facebook failed")
        self.assertEqual(
            watcher.latest_progress_failure(self.connection, job_id), "Facebook failed"
        )
        watcher.add_progress_event(self.connection, job_id, "completed")
        self.assertIsNone(watcher.latest_progress_failure(self.connection, job_id))

    def test_mark_failed_preserves_final_output_and_deactivates_preview(self) -> None:
        job_id = self.insert_job()
        self.connection.execute(
            """
            INSERT INTO preview_messages(message_id, job_id, turn_number, active, created_at)
            VALUES (999, ?, 1, 1, ?)
            """,
            (job_id, watcher.utc_now()),
        )
        self.connection.commit()
        watcher.mark_failed(
            self.connection,
            job_id,
            "Instagram timed out",
            final_output="Facebook succeeded; Instagram failed.",
        )
        job = self.connection.execute(
            "SELECT * FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        preview = self.connection.execute(
            "SELECT * FROM preview_messages WHERE message_id = 999"
        ).fetchone()
        self.assertEqual(job["final_output"], "Facebook succeeded; Instagram failed.")
        self.assertEqual(preview["active"], 0)

    def test_codex_command_prefix_explicitly_pins_model_and_effort(self) -> None:
        self.assertEqual(
            watcher.codex_command_prefix(self.config),
            [
                str(self.config.codex_bin),
                "--search",
                "--ask-for-approval",
                "never",
                "--model",
                "gpt-6.1-terra",
                "--config",
                'model_reasoning_effort="medium"',
            ],
        )

    def test_codex_turn_receives_a_job_specific_artifact_directory(self) -> None:
        job_id = self.insert_job(status="generating")
        job = self.connection.execute(
            "SELECT * FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        with patch.object(
            watcher.subprocess,
            "run",
            return_value=Mock(returncode=0),
        ) as run:
            watcher.invoke_codex(
                self.config,
                job,
                prompt="request",
                reply_to_message_id=20,
                resume=False,
            )
        job_dir = self.config.state_dir / "jobs" / f"job-{job_id}"
        self.assertEqual(
            run.call_args.kwargs["env"]["BITS_TODAY_JOB_DIR"],
            str(job_dir),
        )
        self.assertTrue(job_dir.is_dir())
        for key in ("BITS_TODAY_POST_LANGUAGE", "BITS_TODAY_FACEBOOK_LANGUAGE",
                    "BITS_TODAY_INSTAGRAM_LANGUAGE"):
            self.assertEqual(run.call_args.kwargs["env"][key], "english")

    def test_managed_cron_removal_preserves_other_entries(self) -> None:
        crontab = "\n".join(
            [
                "0 3 * * * /usr/local/bin/backup",
                watcher.CRON_BEGIN,
                "7 * * * * old-watcher",
                watcher.CRON_END,
            ]
        )
        self.assertEqual(
            watcher.without_managed_cron_block(crontab),
            "0 3 * * * /usr/local/bin/backup",
        )


if __name__ == "__main__":
    unittest.main()
