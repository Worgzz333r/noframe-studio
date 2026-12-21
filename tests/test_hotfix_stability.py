"""Regression checks for scoped cancellation, regeneration and atomic queue updates."""
import json
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, Mock, mock_open, patch

from fs.api import routes_library
from fs.core import comfy, history, pipeline, queue


class TestScopedCancellation(unittest.TestCase):
    def test_restart_after_stop_never_resubmits_cancelled_job(self):
        for stop in ("stop_all", "stop_current"):
            for ctx in (None, {"prompt_id": "ours"}):
                with (
                    self.subTest(stop=stop, ctx=ctx),
                    patch.object(queue.config, "atomic_write_text") as save,
                    patch.object(comfy, "cancel_prompt", return_value=True),
                    patch.object(comfy, "get_history", return_value={}),
                    patch.object(comfy, "get_comfy_queue", return_value={"queue_running": [], "queue_pending": []}),
                    patch.object(history, "get_finalized_generation", return_value=None),
                ):
                    q = queue.JobQueue()
                    q._current = {"job_id": "local", "params": {}, "ctx": ctx}
                    q._items = [{"job_id": "next", "params": {}}]
                    getattr(q, stop)()
                    restarted = queue.JobQueue()
                    with (
                        patch.object(Path, "is_file", return_value=True),
                        patch("builtins.open", mock_open(read_data=save.call_args.args[1])),
                        patch.object(restarted, "_cleanup_orphan_staging_unlocked"),
                        patch.object(restarted, "_cleanup_staging"),
                    ):
                        result = restarted.recover_on_start()
                    self.assertEqual(result["requeued"], 0)
                    self.assertEqual(result["dropped"], 1)
                    self.assertIsNone(restarted._current)
                    self.assertEqual([j["job_id"] for j in restarted._items], ["next"] if stop == "stop_current" else [])

    def test_old_server_only_receives_targeted_dequeue(self):
        with patch.object(comfy.urllib.request, "urlopen") as send:
            send.side_effect = [
                urllib.error.HTTPError("cancel", 404, "unsupported", None, None),
                MagicMock(),
            ]
            self.assertFalse(comfy.cancel_prompt("ours"))
            targeted, fallback = [call.args[0] for call in send.call_args_list]
            self.assertTrue(targeted.full_url.endswith("/api/jobs/ours/cancel"))
            self.assertTrue(fallback.full_url.endswith("/queue"))
            self.assertEqual(json.loads(fallback.data), {"delete": ["ours"]})

    def test_empty_queue_does_not_contact_comfy(self):
        q = queue.JobQueue()
        with patch.object(q, "_save_unlocked"), patch.object(comfy, "cancel_prompt") as cancel:
            self.assertFalse(q.stop_current())
            q.stop_all()
        cancel.assert_not_called()

    def test_stop_during_submit_uses_the_returned_id_and_keeps_monitoring(self):
        q = queue.JobQueue()
        job = {"job_id": "local", "params": {"auto_enhance": False}, "ctx": None}
        q._current = job

        def submit(*args, **kwargs):
            self.assertTrue(q.stop_current())
            return {"prompt_id": "ours"}

        def cancel(prompt_id, **kwargs):
            self.assertEqual(prompt_id, "ours")
            return True

        with (
            patch.object(q, "_open_ws", return_value=None),
            patch.object(q, "_save_unlocked"),
            patch.object(q, "_cleanup_staging"),
            patch.object(pipeline, "prepare_and_submit", side_effect=submit),
            patch.object(comfy, "cancel_prompt", side_effect=cancel) as cancel_call,
            patch.object(q, "_monitor_until_done", side_effect=pipeline.JobInterruptedError) as monitor,
        ):
            q._execute_current_job(job)
        cancel_call.assert_called_once_with("ours", timeout=3.0)
        monitor.assert_called_once()


class TestRegenerateSlots(unittest.TestCase):
    def test_incomplete_reference_metadata_cannot_silently_degrade(self):
        for params, refs, error in (
            ({"refs": 2}, [None, None], "ref2_missing"),
            ({"refs": 2}, ["two.png"], "ref3_missing"),
            ({"refs": 1, "ref_slots": [3]}, [], "ref3_missing"),
            ({"mask_crop": True}, [], "mask_missing"),
        ):
            rec = {"id": "g", "params": params, "refs_files": refs}
            with (
                self.subTest(params=params, refs=refs),
                patch.object(history, "get_record", return_value=rec),
                patch.object(pipeline.os.path, "isfile", return_value=True),
                self.assertRaisesRegex(FileNotFoundError, error),
            ):
                pipeline.build_regenerate_spec("g")

    def test_missing_slots_return_409_with_name(self):
        record = {"id": "gen", "ref": "base.png", "mask_file": "mask.png", "refs_files": ["two.png", "three.png"]}
        for path, slot in (("mask.png", "Mask"), ("two.png", "Ref 2"), ("three.png", "Ref 3")):
            with (
                self.subTest(slot=slot),
                patch.object(history, "get_record", return_value=record),
                patch.object(pipeline.os.path, "isfile", side_effect=lambda value: value != path),
                patch.object(queue, "get_queue") as get_queue,
            ):
                response = routes_library.post_library_regenerate("gen")
                self.assertEqual(response.status_code, 409)
                self.assertEqual(json.loads(response.body)["slot"], slot)
                get_queue.assert_not_called()

    def test_ref_three_only_and_legacy_text_to_image(self):
        record = {"id": "gen", "ref": "base.png", "refs_files": [None, "three.png"]}
        with patch.object(history, "get_record", return_value=record), patch.object(pipeline.os.path, "isfile", return_value=True):
            _, files = pipeline.build_regenerate_spec("gen")
            self.assertEqual(files, {"image": "base.png", "mask": None, "ref2": None, "ref3": "three.png"})
            record.clear()
            record["id"] = "gen"
            _, files = pipeline.build_regenerate_spec("gen")
            self.assertTrue(all(value is None for value in files.values()))


class TestQueueTransactions(unittest.TestCase):
    def test_terminal_write_failure_retains_job_until_commit(self):
        q = queue.JobQueue()
        job = {"job_id": "local", "ctx": {"prompt_id": "live"}, "params": {}}
        q._current = job

        def retry(delay):
            self.assertIs(q._current, job)
            self.assertIsNone(q._last_done)
            return False

        with (
            patch.object(q, "_save_unlocked", side_effect=[OSError("locked"), None]),
            patch.object(q._stop_event, "wait", side_effect=retry) as wait,
        ):
            self.assertTrue(q._persist_terminal_state({"gen_id": "done"}))
        wait.assert_called_once()
        self.assertIsNone(q._current)
        self.assertEqual(q._last_done["gen_id"], "done")

    def test_submission_checkpoint_failure_keeps_monitoring_until_done(self):
        q = queue.JobQueue(poll_interval=0.05, ws_factory=lambda *_: None)
        job = {"job_id": "local", "params": {"auto_enhance": False}, "ctx": None}
        q._current = job
        snapshots = []

        def write(path, data):
            snapshots.append(json.loads(data)["current_job"])
            if len(snapshots) == 1:
                raise OSError("temporary lock")

        with (
            patch.object(queue.config, "atomic_write_text", side_effect=write),
            patch.object(pipeline, "prepare_and_submit", return_value={"prompt_id": "live"}) as submit,
            patch.object(pipeline, "check_and_finish", return_value={"gen_id": "g"}) as finish,
            patch.object(q, "_cleanup_staging") as cleanup,
        ):
            q._execute_current_job(job)
        submit.assert_called_once()
        finish.assert_called_once()
        cleanup.assert_called_once()
        self.assertEqual(snapshots[1]["ctx"]["prompt_id"], "live")
        self.assertIsNone(snapshots[-1])
        self.assertEqual(q._last_done["gen_id"], "g")

    def test_second_staging_failure_then_reload_and_retry(self):
        q = queue.JobQueue(staging_root=Path("test-staging"))
        pending = [{"seed": seed} for seed in range(4)]
        stored = {}

        def atomic_write(path, data):
            stored[str(path)] = data

        def reload_queue():
            reloaded = queue.JobQueue()
            with (
                patch.object(Path, "is_file", return_value=str(q._jobs_file) in stored),
                patch("builtins.open", mock_open(read_data=stored.get(str(q._jobs_file), ""))),
            ):
                reloaded._load_unlocked()
            return reloaded

        with (
            patch.object(Path, "mkdir"),
            patch.object(queue.shutil, "rmtree") as discard,
            patch.object(queue.config, "atomic_write_text", side_effect=atomic_write) as save,
        ):
            with patch.object(q, "_stage_inputs", side_effect=[{}, OSError("disk full")]):
                with self.assertRaisesRegex(OSError, "disk full"):
                    q.enqueue_batch(pending)
            save.assert_not_called()
            self.assertEqual(discard.call_count, 2)
            self.assertEqual(reload_queue().snapshot()["items"], [])
            with patch.object(q, "_stage_inputs", return_value={}):
                queued = q.enqueue_batch(pending)
            save.assert_called_once()
            self.assertEqual([r["position"] for r in queued], [1, 2, 3, 4])
            self.assertEqual([r["params"]["seed"] for r in reload_queue()._items], list(range(4)))

    def test_failed_write_rolls_back_each_pending_mutation(self):
        q = queue.JobQueue()
        q._items = [{"job_id": "first"}, {"job_id": "second"}]
        q._paused = True
        q._current = {"job_id": "current", "ctx": {"prompt_id": "ours"}}
        with (
            patch.object(q, "_save_unlocked", side_effect=OSError),
            patch.object(q, "_cleanup_staging") as cleanup,
            patch.object(comfy, "cancel_prompt") as cancel,
        ):
            for operation in (q.pause, q.resume, lambda: q.reorder(["second"]),
                              lambda: q.cancel_job("first"), q.stop_all):
                with self.assertRaises(OSError):
                    operation()
                self.assertEqual([r["job_id"] for r in q._items], ["first", "second"])
                self.assertTrue(q._paused)
                self.assertFalse(q._stop_requested)
        cleanup.assert_not_called()
        cancel.assert_not_called()


class TestHistoryFinalization(unittest.TestCase):
    def test_retry_after_commit_does_not_append_or_repeat_retention(self):
        stored = [{"id": "old", "bookmarked": False}, {"id": "kept", "bookmarked": True}]
        rewrite = Mock(side_effect=lambda records: stored.__setitem__(slice(None), records))
        with (
            patch.object(history, "ensure_migrated", side_effect=lambda: list(stored)),
            patch.object(history, "_save_image_copy", return_value=None) as copy_image,
            patch.object(history, "_rewrite_unlocked", rewrite),
            patch.object(history, "_remove_record_files", side_effect=OSError("restart after commit")) as retention,
            patch.object(history.config, "history_limit", return_value=1),
        ):
            with self.assertRaisesRegex(OSError, "restart after commit"):
                history.log_generation("qwen", "prompt", {"seed": 7}, finalization_key=("job1", "prompt1"))
            again = history.log_generation("qwen", "prompt", {"seed": 7}, finalization_key=("job1", "prompt1"))
            self.assertEqual([r["id"] for r in stored], ["kept", again["id"]])
            self.assertEqual(pipeline.check_and_finish({"job_id": "job1", "prompt_id": "prompt1"})["gen_id"], again["id"])
            rewrite.assert_called_once()
            retention.assert_called_once()
            self.assertEqual(copy_image.call_count, 4)

            second = history.log_generation(
                "qwen", "prompt", {"seed": 7}, finalization_key=("job2", "prompt2"), _skip_retention=True,
            )
            self.assertNotEqual(second["id"], again["id"])
