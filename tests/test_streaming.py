import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from starlette.requests import Request

from app import main, storage, tasks


class SessionStreamingTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        settings = SimpleNamespace(data_dir=root / "data", jobs_dir=root / "data" / "jobs", n_ctx=4096)
        self.settings_patch = patch("app.storage.get_settings", return_value=settings)
        self.settings_patch.start()
        self.addCleanup(self.settings_patch.stop)
        self.addCleanup(self.temp_dir.cleanup)
        self.session = storage.create_session("owner-1")

    def test_assistant_chunks_are_durable_before_completion(self):
        storage.append_session_user(self.session["id"], {"content": "hello"}, "owner-1")
        storage.start_session_assistant(self.session["id"], "hello", "job-1", "model", "owner-1")

        saved = storage.get_session(self.session["id"], "owner-1")
        self.assertEqual(saved["messages"][-1], {"role": "assistant", "content": "", "status": "streaming"})

        storage.append_session_assistant_chunk(self.session["id"], "hello", "Hi", "job-1", "model", "owner-1")
        saved = storage.get_session(self.session["id"], "owner-1")
        self.assertEqual(saved["messages"][-1]["content"], "Hi")
        self.assertEqual(saved["episodes"][-1]["assistant"], "Hi")
        self.assertEqual(saved["episodes"][-1]["status"], "streaming")

        storage.append_session_assistant_chunk(self.session["id"], "hello", " there", "job-1", "model", "owner-1")
        storage.finish_session_assistant(self.session["id"], "job-1", "owner-1")
        saved = storage.get_session(self.session["id"], "owner-1")
        self.assertEqual(saved["messages"][-1]["content"], "Hi there")
        self.assertEqual(saved["messages"][-1]["status"], "complete")
        self.assertEqual(saved["episodes"][-1]["status"], "complete")
        self.assertNotIn("assistant_message_index", saved["episodes"][-1])

    def test_interrupted_generation_keeps_partial_text_and_status(self):
        storage.append_session_user(self.session["id"], {"content": "hello"}, "owner-1")
        storage.start_session_assistant(self.session["id"], "hello", "job-2", "model", "owner-1")
        storage.append_session_assistant_chunk(self.session["id"], "hello", "partial", "job-2", "model", "owner-1")
        storage.finish_session_assistant(self.session["id"], "job-2", "owner-1", status="interrupted")
        saved = storage.get_session(self.session["id"], "owner-1")
        self.assertEqual(saved["messages"][-1]["content"], "partial")
        self.assertEqual(saved["messages"][-1]["status"], "interrupted")
        self.assertEqual(saved["episodes"][-1]["status"], "interrupted")

    def test_event_journal_is_the_durable_source(self):
        storage.emit_event("job-3", {"type": "chunk", "data": {"n": 1}})
        events = [json.loads(line) for line in storage.event_path("job-3").read_text().splitlines()]
        self.assertEqual(events, [{"type": "chunk", "data": {"n": 1}}])

    def test_session_context_contains_fixed_response_length_instruction(self):
        messages = storage.build_session_context({"messages": [], "episodes": []}, "hello")
        self.assertIn("100 words maximum", messages[0]["content"])


class ResponseLengthPromptTests(unittest.TestCase):
    def test_single_turn_chat_always_gets_word_limit_instruction(self):
        messages = main._messages_with_continuity([{"role": "user", "content": "Explain this"}])
        self.assertEqual(messages[0]["role"], "system")
        self.assertIn("100 words maximum", messages[0]["content"])

    def test_word_limit_is_appended_after_existing_system_prompt(self):
        messages = main._messages_with_continuity([
            {"role": "system", "content": "Answer cheerfully."},
            {"role": "user", "content": "Explain this"},
        ])
        self.assertIn("Answer cheerfully.", messages[0]["content"])
        self.assertTrue(messages[0]["content"].endswith("100 words maximum. Use short, direct wording and include only details needed to answer the user."))


class SessionReconciliationTests(unittest.TestCase):
    def test_detail_marks_completed_job_as_complete_in_session_file(self):
        session = {
            "id": "session-1", "owner_user_id": "owner-1", "title": "hello",
            "created_at": "now", "updated_at": "now", "messages": [],
            "episodes": [{"id": "job-6", "status": "streaming"}],
        }
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": "GET", "scheme": "http", "path": "/v1/sessions/session-1",
            "raw_path": b"/v1/sessions/session-1", "query_string": b"", "headers": [],
            "client": ("test", 1), "server": ("test", 80),
        }
        request = Request(scope)
        request.state.user = {"id": "owner-1"}
        with (
            patch.object(main, "get_session", return_value=session),
            patch.object(main, "read_job", return_value={"id": "job-6", "status": "completed"}),
            patch.object(main, "finish_session_assistant") as finish_session,
        ):
            main.session_detail("session-1", request)
        finish_session.assert_called_once_with("session-1", "job-6", "owner-1", status="complete")


class JobStreamTests(unittest.TestCase):
    def test_sse_stream_emits_saved_session_snapshot_then_done(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            journal = Path(temp_dir) / "job.jsonl"
            journal.write_text(
                json.dumps({"type": "chunk", "data": {"choices": []}}) + "\n"
                + json.dumps({"type": "done"}) + "\n",
                encoding="utf-8",
            )
            persisted_session = {
                "id": "session-1",
                "messages": [
                    {"role": "user", "content": "hello"},
                    {"role": "assistant", "content": "Hi", "status": "streaming"},
                ],
                "episodes": [],
            }
            scope = {
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                "method": "GET", "scheme": "http", "path": "/v1/jobs/job-4/events",
                "raw_path": b"/v1/jobs/job-4/events", "query_string": b"", "headers": [],
                "client": ("test", 1), "server": ("test", 80),
            }
            request = Request(scope)
            request.state.user = {"id": "owner-1"}
            with (
                patch.object(main, "read_job", return_value={"id": "job-4", "owner_user_id": "owner-1", "session_id": "session-1"}),
                patch.object(main, "event_path", return_value=journal),
                patch.object(main, "get_session", return_value=persisted_session),
            ):
                response = main.stream_job_events("job-4", request, None)

                async def read_body():
                    return [part.decode() if isinstance(part, bytes) else part async for part in response.body_iterator]

                body = "".join(asyncio.run(read_body()))

        self.assertIn("event: session", body)
        self.assertIn('"content": "Hi"', body)
        self.assertIn("data: [DONE]", body)

    def test_sse_finishes_when_celery_is_terminal_even_without_done_event(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            journal = Path(temp_dir) / "job.jsonl"
            journal.touch()
            scope = {
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                "method": "GET", "scheme": "http", "path": "/v1/jobs/job-5/events",
                "raw_path": b"/v1/jobs/job-5/events", "query_string": b"", "headers": [],
                "client": ("test", 1), "server": ("test", 80),
            }
            request = Request(scope)
            request.state.user = {"id": "owner-1"}
            with (
                patch.object(main, "read_job", return_value={"id": "job-5", "owner_user_id": "owner-1", "status": "running"}),
                patch.object(main, "event_path", return_value=journal),
                patch.object(main, "AsyncResult", return_value=SimpleNamespace(state="SUCCESS", result={"choices": []})),
                patch.object(main, "save_job", return_value={"id": "job-5", "status": "completed"}) as save_job,
                patch.object(main, "finish_session_assistant") as finish_session,
            ):
                response = main.stream_job_events("job-5", request, None)

                async def read_body():
                    return [part.decode() if isinstance(part, bytes) else part async for part in response.body_iterator]

                body = "".join(asyncio.run(read_body()))

        self.assertIn("data: [DONE]", body)
        save_job.assert_called_once_with("job-5", status="completed", result={"choices": []})
        finish_session.assert_not_called()

    def test_sse_fails_and_releases_inactive_running_job(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            journal = Path(temp_dir) / "job.jsonl"
            journal.touch()
            os.utime(journal, (1, 1))
            scope = {
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                "method": "GET", "scheme": "http", "path": "/v1/jobs/job-7/events",
                "raw_path": b"/v1/jobs/job-7/events", "query_string": b"", "headers": [],
                "client": ("test", 1), "server": ("test", 80),
            }
            request = Request(scope)
            request.state.user = {"id": "owner-1"}
            with (
                patch.object(main, "read_job", return_value={"id": "job-7", "owner_user_id": "owner-1", "session_id": "session-1", "status": "running"}),
                patch.object(main, "event_path", return_value=journal),
                patch.object(main, "AsyncResult", return_value=SimpleNamespace(state="STARTED", result=None)),
                patch.object(main, "get_settings", return_value=SimpleNamespace(job_inactivity_timeout_seconds=60)),
                patch.object(main, "save_job", return_value={"id": "job-7", "status": "failed", "error": {"type": "InferenceTimeout"}}) as save_job,
                patch.object(main, "finish_session_assistant") as finish_session,
                patch.object(main.celery_app.control, "revoke") as revoke,
            ):
                response = main.stream_job_events("job-7", request, None)

                async def read_body():
                    return [part.decode() if isinstance(part, bytes) else part async for part in response.body_iterator]

                body = "".join(asyncio.run(read_body()))

        self.assertIn("InferenceTimeout", body)
        self.assertIn("data: [DONE]", body)
        save_job.assert_called_once()
        finish_session.assert_called_once_with("session-1", "job-7", "owner-1", status="interrupted")
        revoke.assert_called_once_with("job-7", terminate=True, signal="SIGTERM")


class WorkerCompletionTests(unittest.TestCase):
    def _run(self, stream, task_id):
        stream_setup = {"side_effect": stream} if callable(stream) else {"return_value": iter(stream)}
        with (
            patch.object(tasks, "stream_chat", **stream_setup),
            patch.object(tasks, "save_job") as save_job,
            patch.object(tasks, "emit_event") as emit_event,
            patch.object(tasks, "append_session_assistant_chunk") as append_chunk,
            patch.object(tasks, "finish_session_assistant") as finish_session,
        ):
            result = tasks.run_chat.apply(
                args=["model", [{"role": "user", "content": "hello"}], {}, "session-1", "hello", "owner-1"],
                task_id=task_id,
                throw=False,
            )
        return result, save_job, emit_event, append_chunk, finish_session

    def test_success_marks_session_and_job_terminal_and_emits_done(self):
        chunks = [
            {"choices": [{"delta": {"content": "Hi"}, "finish_reason": None}]},
            {"choices": [{"delta": {"content": "!"}, "finish_reason": "stop"}]},
        ]
        result, save_job, emit_event, append_chunk, finish_session = self._run(chunks, "job-success")
        self.assertEqual(result.state, "SUCCESS")
        self.assertEqual(append_chunk.call_count, 2)
        finish_session.assert_called_once_with("session-1", "job-success", "owner-1")
        self.assertTrue(any(call.kwargs.get("status") == "completed" for call in save_job.call_args_list))
        emit_event.assert_called_with("job-success", {"type": "done"})

    def test_stream_failure_marks_partial_session_interrupted_and_job_failed(self):
        def broken_stream(*args, **kwargs):
            yield {"choices": [{"delta": {"content": "Partial"}, "finish_reason": None}]}
            raise RuntimeError("model stopped")

        result, save_job, emit_event, append_chunk, finish_session = self._run(broken_stream, "job-failed")
        self.assertEqual(result.state, "FAILURE")
        finish_session.assert_called_once_with("session-1", "job-failed", "owner-1", status="interrupted")
        self.assertTrue(any(call.kwargs.get("status") == "failed" for call in save_job.call_args_list))
        self.assertTrue(any(call.args[1].get("type") == "error" for call in emit_event.call_args_list))


if __name__ == "__main__":
    unittest.main()
