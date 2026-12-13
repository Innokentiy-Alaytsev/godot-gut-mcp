import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from godot_gut_mcp import server
from godot_gut_mcp.runner import GutRunner

SUMMARY_OUTPUT = "Totals\nPassing Tests 1\nFailing Tests 0\n"


class FakeProcess:
    def __init__(
        self,
        status="completed",
        exit_code=0,
        *,
        error=None,
        output="",
        timed_out=False,
        cancelled=False,
        timeout_seconds=120.0,
    ):
        self.process_id = "godot-test"
        self.status = status
        self.exit_code = exit_code
        self.error = error
        self.output_text = output
        self.timed_out = timed_out
        self.cancelled = cancelled
        self.timeout_seconds = timeout_seconds
        self.duration_seconds = 0.1
        self.is_running = status == "running"
        self._done = asyncio.Event()
        if not self.is_running:
            self._done.set()

    def snapshot(self, tail=4000):
        return {
            "process_id": self.process_id,
            "status": self.status,
            "exit_code": self.exit_code,
            "error": self.error,
            "output": self.output_text[-tail:] if tail else self.output_text,
        }

    async def wait(self):
        await self._done.wait()
        return self

    def finish(self, status="completed", exit_code=0, error=None):
        self.status = status
        self.exit_code = exit_code
        self.error = error
        self.is_running = False
        self._done.set()


class FakeRunner:
    def __init__(self, project):
        self.project = project
        self.import_result = None
        self.start_import_result = None
        self.tests_result = None
        self.start_args_result = None
        self.import_calls = 0
        self.start_import_calls = 0
        self.run_tests_calls = 0
        self.start_args_calls = 0

    async def import_resources(self, on_output=None):
        self.import_calls += 1
        return self.import_result

    async def start_import(self, on_output=None):
        self.start_import_calls += 1
        return self.start_import_result

    async def run_tests(self, **kwargs):
        self.run_tests_calls += 1
        return self.tests_result

    async def start_args(self, args, operation, on_output=None):
        self.start_args_calls += 1
        return self.start_args_result


class FakeContext:
    def __init__(self):
        self.messages = []

    async def report_progress(self, progress, total, message=None):
        if message:
            self.messages.append(message)

    async def info(self, message):
        self.messages.append(message)


class RunnerCommandTests(unittest.TestCase):
    def test_import_command_omits_redundant_quit(self):
        command = GutRunner().build_import_command()
        self.assertIn("--import", command)
        self.assertNotIn("--quit", command)


class ServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.original_runner = server.runner
        self.fake = FakeRunner(".")
        server.runner = self.fake
        server._import_lock = asyncio.Lock()
        server._import_tasks.clear()

    async def asyncTearDown(self):
        tasks = list(server._import_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        server._import_tasks.clear()
        server.runner = self.original_runner

    def run_tests(self, import_resources=False):
        return server._run_tests(
            gdir="res://test",
            gtest=None,
            include_subdirs=True,
            import_resources=import_resources,
            operation="GUT test suite",
            ctx=None,
        )

    async def release_background_tasks(self):
        tasks = list(server._import_tasks)
        if tasks:
            await asyncio.gather(*tasks)
        await asyncio.sleep(0)

    async def test_run_tests_skips_import_by_default(self):
        self.fake.tests_result = FakeProcess(output=SUMMARY_OUTPUT)

        payload = await self.run_tests()

        self.assertEqual(self.fake.import_calls, 0)
        self.assertEqual(self.fake.run_tests_calls, 1)
        self.assertNotIn("import", payload)

    async def test_run_tests_import_success_is_reported(self):
        self.fake.import_result = FakeProcess()
        self.fake.tests_result = FakeProcess(output=SUMMARY_OUTPUT)

        payload = await self.run_tests(import_resources=True)

        self.assertEqual(payload["import"]["status"], "completed")
        self.assertEqual(self.fake.run_tests_calls, 1)

    async def test_run_tests_nonzero_import_warns_and_has_diagnostics(self):
        self.fake.import_result = FakeProcess(
            "failed",
            1,
            error="Godot process exited with code 1.",
            output="import details",
        )
        self.fake.tests_result = FakeProcess(output=SUMMARY_OUTPUT)

        payload = await self.run_tests(import_resources=True)

        self.assertIn("import_warning", payload)
        self.assertEqual(payload["import"]["error"], "Godot process exited with code 1.")
        self.assertIn("import details", payload["import"]["output_tail"])
        self.assertEqual(self.fake.run_tests_calls, 1)

    async def test_run_tests_timeout_precedes_exit_code(self):
        self.fake.import_result = FakeProcess(
            "timed_out",
            -1,
            error="Godot process timed out.",
            timed_out=True,
        )
        self.fake.tests_result = FakeProcess(output=SUMMARY_OUTPUT)

        payload = await self.run_tests(import_resources=True)

        self.assertEqual(payload["status"], "error")
        self.assertIn("timed out after 120s", payload["error"])
        self.assertNotIn("exited with code", payload["error"])
        self.assertEqual(self.fake.run_tests_calls, 0)

    async def test_import_tool_wait_false_returns_running_and_releases_lock(self):
        process = FakeProcess("running", None)
        self.fake.start_import_result = process

        payload = await server.import_project_resources(wait=False, ctx=None)

        self.assertEqual(payload["status"], "running")
        self.assertEqual(payload["process_id"], "godot-test")
        self.assertTrue(server._import_lock.locked())

        process.finish()
        await self.release_background_tasks()
        self.assertFalse(server._import_lock.locked())

    async def test_import_tool_wait_false_spawn_failure_is_error(self):
        self.fake.start_import_result = FakeProcess(
            "failed",
            None,
            error="Failed to start Godot process: nope",
        )

        payload = await server.import_project_resources(wait=False, ctx=None)

        self.assertEqual(payload["status"], "error")
        self.assertIn("Failed to start", payload["error"])
        self.assertFalse(server._import_lock.locked())

    async def test_import_tool_wait_true_finishes_progress(self):
        self.fake.import_result = FakeProcess()
        ctx = FakeContext()

        payload = await server.import_project_resources(wait=True, ctx=ctx)

        self.assertEqual(payload["status"], "completed")
        self.assertTrue(
            any(
                message.startswith("Godot project import: completed")
                for message in ctx.messages
            )
        )

    async def test_run_godot_wait_false_running_returns_running(self):
        self.fake.start_args_result = FakeProcess("running", None)

        payload = await server.run_godot(
            args=["--headless"],
            wait=False,
            ctx=None,
        )

        self.assertEqual(payload["status"], "running")
        self.assertNotEqual(payload["status"], "error")

    async def test_import_lock_serializes_test_run(self):
        first = FakeProcess("running", None)
        self.fake.start_import_result = first
        await server.import_project_resources(wait=False, ctx=None)
        self.assertTrue(server._import_lock.locked())

        self.fake.tests_result = FakeProcess(output=SUMMARY_OUTPUT)
        test_run = asyncio.create_task(self.run_tests())
        await asyncio.sleep(0.01)
        self.assertFalse(test_run.done())

        first.finish()
        payload = await test_run

        self.assertEqual(payload["summary"]["passing"], 1)
        self.assertEqual(self.fake.run_tests_calls, 1)
        self.assertFalse(server._import_lock.locked())

    async def test_run_godot_import_failure_finalizes_progress(self):
        self.fake.import_result = FakeProcess(
            "failed",
            1,
            error="Godot process exited with code 1.",
        )
        ctx = FakeContext()

        payload = await server.run_godot(
            args=["--headless"],
            wait=False,
            import_resources=True,
            ctx=ctx,
        )

        self.assertEqual(payload["status"], "error")
        self.assertIn("Godot command was not started", payload["error"])
        self.assertEqual(self.fake.start_args_calls, 0)
        self.assertFalse(server._import_lock.locked())
        self.assertTrue(any("not started" in item for item in ctx.messages))


if __name__ == "__main__":
    unittest.main()
