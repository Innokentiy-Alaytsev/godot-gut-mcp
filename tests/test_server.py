import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from godot_gut_mcp import parser, server
from godot_gut_mcp.runner import GutRunner

SUMMARY_XML = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites name="GutTests" tests="1" failures="0">
  <testsuite name="test/test_example.gd" tests="1" failures="0" skipped="0">
    <testcase name="test_example" status="pass" classname="test/test_example.gd" time="0.001"/>
  </testsuite>
</testsuites>
"""

VERSION_OUTPUT = "Godot version:  4.4.0\nGUT version:  {version}\n"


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

    def snapshot(self):
        return {
            "process_id": self.process_id,
            "status": self.status,
            "exit_code": self.exit_code,
            "error": self.error,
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
        self.tests_xml = SUMMARY_XML
        self.timestamped = False
        self.run_gate = None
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
        if self.run_gate is not None:
            await self.run_gate.wait()
        path = Path(kwargs["junit_xml_file"])
        if self.timestamped:
            path = path.with_name(f"{path.stem}_1234567890.xml")
        path.write_text(self.tests_xml, encoding="utf-8")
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

    def test_test_command_passes_junit_xml_file(self):
        command = GutRunner().build_test_command(
            junit_xml_file=r"C:\tmp\results.xml"
        )
        self.assertIn("-gjunit_xml_file=C:/tmp/results.xml", command)

    def test_old_gut_version_warns(self):
        warning = parser.gut_version_warning(VERSION_OUTPUT.format(version="9.3.0"))
        self.assertIn("9.3.0", warning)
        self.assertIn("9.5.0", warning)

    def test_supported_gut_version_does_not_warn(self):
        for version in ("9.5.0", "9.6.1", "10.0.0"):
            with self.subTest(version=version):
                self.assertIsNone(
                    parser.gut_version_warning(VERSION_OUTPUT.format(version=version))
                )

    def test_orphan_header_with_equals_is_parsed(self):
        parsed = parser.parse_gut_output(
            "res://test/test_example.gd\n"
            "    = 1 Orphans\n"
            "    ==============================================\n"
            "res://test/test_example.gd\n"
            "    - test_leaky\n"
            "        * [<Node#1>(a.gd/A)]\n"
        )

        self.assertEqual(
            parsed["orphans"],
            [{"test": "test_leaky", "source": "a.gd/A"}],
        )

    def test_module_level_orphans_are_not_attributed_to_a_test_file(self):
        parsed = parser.parse_gut_output(
            "res://test/a.gd\n"
            "= 2 Orphans\n"
            "res://test/a.gd\n"
            "    - test_x\n"
            "        * [<Node#1>(res://test/a.gd/Helper)]\n"
            "- Outside Tests\n"
            "    * [<Node#2>(filter_r3_cascade.gd/IdentityFilterCascadeR3)]\n"
        )

        self.assertEqual(
            parsed["orphans"],
            [
                {"test": "test_x", "source": "a.gd/Helper"},
                {
                    "test": "Outside Tests",
                    "source": "filter_r3_cascade.gd/IdentityFilterCascadeR3",
                },
            ],
        )

    def test_autoload_leak_source_is_stable_across_runs(self):
        leaks = (
            "        * [<Node#1>(filter_r3_cascade.gd/IdentityFilterCascadeR3)]\n"
            "        * [<Node#2>(transform_q1.gd/IdentityTransformQ1)]\n"
        )
        autoload_leaks = [
            {
                "test": "Outside Tests",
                "source": "filter_r3_cascade.gd/IdentityFilterCascadeR3",
            },
            {
                "test": "Outside Tests",
                "source": "transform_q1.gd/IdentityTransformQ1",
            },
        ]
        full = parser.parse_gut_output(
            "= 2 Orphans\n"
            "res://test/unit/db/test_db.gd\n"
            "    - Outside Tests\n"
            + leaks
            + "res://test/unit/soci/test_soci_01_query.gd\n"
            "    - test_query\n"
            "        * [<Node#3>(transform_r3.gd/IdentityTransformR3)]\n"
        )["orphans"]
        single = parser.parse_gut_output(
            "= 3 Orphans\n"
            "res://test/unit/soci/test_soci_01_query.gd\n"
            "    - Outside Tests\n"
            + leaks
            + "        * [<Node#3>(transform_r3.gd/IdentityTransformR3)]\n"
        )["orphans"]

        self.assertEqual(
            full,
            autoload_leaks
            + [
                {
                    "test": "test_query",
                    "source": "transform_r3.gd/IdentityTransformR3",
                }
            ],
        )
        self.assertEqual(
            single,
            autoload_leaks
            + [
                {
                    "test": "Outside Tests",
                    "source": "transform_r3.gd/IdentityTransformR3",
                }
            ],
        )

    def test_leak_from_the_heading_file_is_attributed(self):
        parsed = parser.parse_gut_output(
            "= 1 Orphans\n"
            "res://test/unit/db/test_db.gd\n"
            "    - test_db_helper_01_ok\n"
            "        * [<Node#9>(res://test/unit/db/test_db.gd/TestDbHelper)]\n"
        )

        self.assertEqual(
            parsed["orphans"],
            [{"test": "test_db_helper_01_ok", "source": "test_db.gd/TestDbHelper"}],
        )

    def test_errors_are_parsed_from_multiple_lines(self):
        parsed = parser.parse_gut_output(
            "Godot Engine v4.4.0\n"
            "[ERROR]: Could not find script: res://test/does_not_exist.gd\n"
            "some log line\n"
            "[ERROR]: The path [res://no_such_dir] does not exist\n"
            "Totals\n"
        )

        self.assertEqual(
            parsed["errors"],
            [
                "Could not find script: res://test/does_not_exist.gd",
                "The path [res://no_such_dir] does not exist",
            ],
        )

    def test_stray_line_before_orphan_dump_does_not_drop_leaks(self):
        banner = "\n==============================================\n= 2 Orphans\n==============================================\n"
        nodes = (
            "        * [<Node#1>(filter_r3_cascade.gd/IdentityFilterCascadeR3)]\n"
            "        * [<Node#2>(transform_q1.gd/IdentityTransformQ1)]\n"
        )
        body = "res://test/unit/db/test_db.gd\n    - Outside Tests\n" + nodes
        # A run that never started prints "end_run" between banner and dump.
        parsed = parser.parse_gut_output(
            banner + "end_run\n" + body + "[ERROR]: Could not find script: res://x.gd\n"
        )

        self.assertEqual(len(parsed["orphans"]), 2)
        self.assertEqual(parsed["orphan_count"], 2)
        self.assertEqual(parsed["errors"], ["Could not find script: res://x.gd"])

    def test_orphan_block_ends_at_summary_or_blank_after_nodes(self):
        def parse(extra: str) -> list:
            return parser.parse_gut_output(
                "\n= 1 Orphans\n"
                "res://test/a.gd\n    - test_x\n"
                "        * [<Node#1>(a.gd/A)]\n"
                + extra
            )["orphans"]

        self.assertEqual(len(parse("Totals\n------\n")), 1)
        self.assertEqual(len(parse("Run Summary\n")), 1)
        self.assertEqual(len(parse("[ERROR]: late\n")), 1)
        self.assertEqual(len(parse("\nPassing Tests 1\n")), 1)
        # Stray lines before any node are skipped, not treated as the end.
        self.assertEqual(len(parse("end_run\n")), 1)

    def test_failure_line_is_extracted_from_message(self):
        xml = (
            '<?xml version="1.0"?><testsuites><testsuite name="test/t.gd">'
            '<testcase name="test_x" status="fail" classname="test/t.gd">'
            "<failure message=\"failed\"><![CDATA[params[0] [10] expected to "
            "equal [0]:  \n    at line 51]]></failure>"
            "</testcase></testsuite></testsuites>"
        )

        parsed = parser.parse_gut_xml(xml)

        self.assertEqual(
            parsed["tests"][0]["message"], "params[0] [10] expected to equal [0]"
        )
        self.assertEqual(parsed["tests"][0]["line"], 51)

    def test_message_without_gut_line_suffix_is_unchanged(self):
        xml = (
            '<?xml version="1.0"?><testsuites><testsuite name="test/t.gd">'
            '<testcase name="test_x" status="fail" classname="test/t.gd">'
            "<failure message=\"failed\">expected [1] to equal [2]</failure>"
            "</testcase></testsuite></testsuites>"
        )

        parsed = parser.parse_gut_xml(xml)

        self.assertEqual(parsed["tests"][0]["message"], "expected [1] to equal [2]")
        self.assertNotIn("line", parsed["tests"][0])

    def test_pending_message_drops_gut_line_suffix(self):
        xml = (
            '<?xml version="1.0"?><testsuites><testsuite name="test/t.gd">'
            '<testcase name="test_x" status="pending" classname="test/t.gd">'
            "<skipped message=\"pending\"><![CDATA[waiting for player"
            "\n    at line 7]]></skipped>"
            "</testcase></testsuite></testsuites>"
        )

        parsed = parser.parse_gut_xml(xml)

        self.assertEqual(parsed["tests"][0]["message"], "waiting for player")
        self.assertNotIn("line", parsed["tests"][0])

    def test_malformed_unescaped_message_is_rejected(self):
        xml = (
            '<?xml version="1.0"?><testsuites><testsuite name="test/a.gd">'
            '<testcase name="test_a" status="fail" classname="test/a.gd">'
            "<failure message=\"failed\">a < b & c</failure>"
            "</testcase></testsuite></testsuites>"
        )

        self.assertFalse(parser.parse_gut_xml(xml)["results_valid"])


def failures_payload():
    """Parsed JSON get_failures puts on the wire."""
    return json.loads(server.get_failures().content[0].text)["failures"]


class ServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.original_runner = server.runner
        self.fake = FakeRunner(".")
        server.runner = self.fake
        server._import_lock = asyncio.Lock()
        server._import_tasks.clear()
        server._last_test_run = None
        server.results_file.close()

    async def asyncTearDown(self):
        tasks = list(server._import_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        server._import_tasks.clear()
        server.runner = self.original_runner
        server._last_test_run = None
        server.results_file.close()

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
        self.fake.tests_result = FakeProcess()

        payload = await self.run_tests()

        self.assertEqual(self.fake.import_calls, 0)
        self.assertEqual(self.fake.run_tests_calls, 1)
        self.assertNotIn("import", payload)

    async def test_run_tests_reads_failure_message_from_junit_xml(self):
        self.fake.tests_xml = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites name="GutTests" tests="1" failures="1">
  <testsuite name="test/test_example.gd" tests="1" failures="1" skipped="0">
    <testcase name="test_example" status="fail" classname="test/test_example.gd" time="0.001">
      <failure message="failed">expected [1] to equal [2]</failure>
    </testcase>
  </testsuite>
</testsuites>
"""
        self.fake.tests_result = FakeProcess()

        payload = await self.run_tests()

        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["summary"]["failing"], 1)
        self.assertNotIn("status", payload["tests"]["failed"][0])
        self.assertEqual(
            payload["tests"]["failed"][0]["message"], "expected [1] to equal [2]"
        )

    async def test_suite_level_failure_is_not_all_green(self):
        self.fake.tests_xml = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites name="GutTests" tests="1" failures="0">
  <testsuite name="test/test_setup.gd" tests="1" failures="1" skipped="0">
    <testcase name="test_example" status="pass" classname="test/test_setup.gd" time="0.001"/>
  </testsuite>
</testsuites>
"""
        self.fake.tests_result = FakeProcess(
            "failed",
            1,
            error="Godot process exited with code 1.",
            output="before_all failed",
        )

        payload = await self.run_tests()

        self.assertEqual(payload["status"], "error")
        self.assertFalse(payload["summary"]["all_passed"])
        self.assertIn("outside of test cases", payload["error"])
        self.assertNotIn("process", payload)

    async def test_suite_failure_with_failed_testcase_does_not_warn(self):
        self.fake.tests_xml = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites name="GutTests" tests="2" failures="1">
  <testsuite name="test/test_setup.gd" tests="2" failures="1" skipped="0">
    <testcase name="test_ok" status="pass" classname="test/test_setup.gd"/>
    <testcase name="test_fail" status="fail" classname="test/test_setup.gd">
      <failure message="failed"><![CDATA[expected [1] to equal [2]]]></failure>
    </testcase>
  </testsuite>
</testsuites>
"""
        self.fake.tests_result = FakeProcess("failed", 1)

        payload = await self.run_tests()

        self.assertEqual(payload["summary"]["failing"], 1)
        self.assertFalse(payload["summary"]["all_passed"])
        self.assertNotIn("warnings", payload)
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["tests"]["failed"][0]["test"], "test_fail")

    async def test_multi_assert_failure_is_not_a_suite_error(self):
        self.fake.tests_xml = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites name="GutTests" tests="2" failures="1">
  <testsuite name="test/test_example.gd" tests="2" failures="2" skipped="0">
    <testcase name="test_ok" status="pass" classname="test/test_example.gd"/>
    <testcase name="test_example" status="fail" classname="test/test_example.gd">
      <failure message="failed"><![CDATA[expected [1] to equal [2]]]></failure>
    </testcase>
  </testsuite>
</testsuites>
"""
        self.fake.tests_result = FakeProcess(
            "failed",
            1,
            error="Godot process exited with code 1.",
            output=VERSION_OUTPUT.format(version="9.5.0"),
        )

        payload = await self.run_tests()

        self.assertEqual(payload["status"], "failed")
        self.assertNotIn("warnings", payload)
        self.assertFalse(payload["summary"]["all_passed"])
        self.assertEqual(payload["summary"]["failing"], 1)

        failures = failures_payload()
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["test"], "test_example")

    async def test_passing_run_returns_test_names(self):
        self.fake.tests_xml = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites name="GutTests" tests="2" failures="0">
  <testsuite name="test/test_example.gd" tests="2" failures="0" skipped="0">
    <testcase name="test_a" status="pass" classname="test/test_example.gd"/>
    <testcase name="test_b" status="pass" classname="test/test_example.gd"/>
  </testsuite>
</testsuites>
"""
        self.fake.tests_result = FakeProcess()

        payload = await self.run_tests()

        self.assertEqual(payload["status"], "passed")
        self.assertIsNone(payload["error"])
        self.assertEqual(payload["tests"]["failed"], [])
        self.assertEqual(
            payload["tests"]["passed"],
            {"res://test/test_example.gd": ["test_a", "test_b"]},
        )

    async def test_failing_run_lists_only_failures_and_skipped(self):
        self.fake.tests_xml = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites name="GutTests" tests="3" failures="1">
  <testsuite name="test/test_example.gd" tests="3" failures="1" skipped="1">
    <testcase name="test_ok" status="pass" classname="test/test_example.gd"/>
    <testcase name="test_bad" status="fail" classname="test/test_example.gd">
      <failure message="failed"><![CDATA[expected [1] to equal [2]]]></failure>
    </testcase>
    <testcase name="test_pending" status="pending" classname="test/test_example.gd">
      <skipped message="pending"><![CDATA[pending]]></skipped>
    </testcase>
  </testsuite>
</testsuites>
"""
        self.fake.tests_result = FakeProcess("failed", 1)

        payload = await self.run_tests()

        self.assertEqual(payload["tests"]["failed"][0]["test"], "test_bad")
        self.assertEqual(
            payload["tests"]["pending"],
            [
                {
                    "file": "res://test/test_example.gd",
                    "test": "test_pending",
                    "message": "pending",
                }
            ],
        )
        self.assertEqual(
            payload["tests"]["passed"], {"res://test/test_example.gd": ["test_ok"]}
        )

    async def test_get_failures_returns_plain_test_list(self):
        self.fake.tests_xml = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites name="GutTests" tests="2" failures="1">
  <testsuite name="test/test_example.gd" tests="2" failures="1" skipped="0">
    <testcase name="test_ok" status="pass" classname="test/test_example.gd"/>
    <testcase name="test_bad" status="fail" classname="test/test_example.gd">
      <failure message="failed"><![CDATA[expected [1] to equal [2]]]></failure>
    </testcase>
  </testsuite>
</testsuites>
"""
        self.fake.tests_result = FakeProcess("failed", 1)

        await self.run_tests()
        failures = failures_payload()

        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["test"], "test_bad")
        self.assertEqual(failures[0]["message"], "expected [1] to equal [2]")

    async def test_hook_failure_is_warned_next_to_failed_testcase(self):
        self.fake.tests_xml = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites name="GutTests" tests="1" failures="1">
  <testsuite name="test/test_setup.gd" tests="1" failures="2" skipped="0">
    <testcase name="test_fail" status="fail" classname="test/test_setup.gd">
      <failure message="failed"><![CDATA[expected [1] to equal [2]]]></failure>
    </testcase>
  </testsuite>
</testsuites>
"""
        self.fake.tests_result = FakeProcess(
            "failed",
            1,
            output="before_all/after_all assert failed: 1 assert(s) failed",
        )

        payload = await self.run_tests()

        self.assertIn("before_all/after_all", payload["warnings"]["suite_failure"])
        self.assertNotIn("assertions", payload["tests"]["failed"][0])

    async def test_skipped_assertions_and_orphans_are_reported(self):
        self.fake.tests_xml = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites name="GutTests" tests="2" failures="1">
  <testsuite name="test/test_example.gd" tests="2" failures="1" skipped="1">
    <testcase name="test_bad" status="fail" assertions="3" classname="test/test_example.gd">
      <failure message="failed"><![CDATA[expected [1] to equal [2]]]></failure>
    </testcase>
    <testcase name="test_pending" status="pending" classname="test/test_example.gd">
      <skipped message="pending"><![CDATA[waiting for player]]></skipped>
    </testcase>
  </testsuite>
</testsuites>
"""
        self.fake.tests_result = FakeProcess(
            "failed",
            1,
            output=(
                "res://test/test_example.gd\n"
                "- test_pending\n"
                "    Pending:  waiting for player\n"
                "2 Orphans\n"
                "res://test/test_example.gd\n"
                "    - test_pending\n"
                "        * [Node:1234]\n"
                "Totals\n"
                "---- 2 assert(s) in before_all/after_all methods failed ----\n"
            ),
        )

        payload = await self.run_tests()

        self.assertEqual(
            payload["tests"]["pending"],
            [
                {
                    "file": "res://test/test_example.gd",
                    "test": "test_pending",
                    "message": "waiting for player",
                }
            ],
        )
        self.assertEqual(
            payload["orphans"],
            {
                "count": 1,
                "leaks": [
                    {"test": "test_pending", "source": "[Node:1234]"}
                ],
            },
        )
        self.assertIn("2 assertion(s) failed", payload["warnings"]["suite_failure"])
        self.assertNotIn("process", payload)

    async def test_passed_tests_are_grouped_by_file(self):
        self.fake.tests_xml = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites name="GutTests" tests="2" failures="0">
  <testsuite name="test/a.gd" tests="1" failures="0" skipped="0">
    <testcase name="test_same" status="pass" classname="test/a.gd"/>
  </testsuite>
  <testsuite name="test/b.gd" tests="1" failures="0" skipped="0">
    <testcase name="test_same" status="pass" classname="test/b.gd"/>
  </testsuite>
</testsuites>
"""
        self.fake.tests_result = FakeProcess()

        payload = await self.run_tests()

        self.assertEqual(
            payload["tests"]["passed"],
            {"res://test/a.gd": ["test_same"], "res://test/b.gd": ["test_same"]},
        )

    async def test_failed_import_is_structured(self):
        self.fake.import_result = FakeProcess(
            "failed",
            1,
            output=(
                "Loading resource: res://bad.png\n"
                "[ERROR]: Couldn't open file 'res://bad.png'.\n"
            ),
        )
        self.fake.tests_result = FakeProcess()

        payload = await self.run_tests(import_resources=True)

        self.assertEqual(
            payload["import"],
            {
                "status": "failed",
                "exit_code": 1,
                "errors": ["Couldn't open file 'res://bad.png'."],
            },
        )

    async def test_get_failures_is_empty_after_success(self):
        self.fake.tests_result = FakeProcess()

        await self.run_tests()

        self.assertEqual(failures_payload(), [])

    async def test_get_failures_wire_shape_is_always_an_object(self):
        self.fake.tests_result = FakeProcess()

        await self.run_tests()
        shaped = json.loads(server.get_failures().content[0].text)
        self.assertIsInstance(shaped, dict)
        self.assertEqual(shaped, {"failures": []})

        server._last_test_run = None
        shaped = json.loads(server.get_failures().content[0].text)
        self.assertIsInstance(shaped, dict)
        self.assertEqual(shaped, {"failures": None})

    async def test_missing_test_file_reports_errors_without_raw_output(self):
        self.fake.tests_xml = ""
        self.fake.tests_result = FakeProcess(
            "failed",
            1,
            output=(
                "Godot Engine v4.4.0\n"
                "SCRIPT ERROR: Parse Error: Could not find script.\n"
                "[ERROR]: Failed to load resource 'res://test/does_not_exist.gd'.\n"
            ),
        )

        payload = await self.run_tests()

        self.assertEqual(payload["status"], "error")
        self.assertEqual(
            payload["errors"],
            ["Failed to load resource 'res://test/does_not_exist.gd'."],
        )
        self.assertNotIn("process", payload)
        self.assertNotIn("output", str(payload))

    async def test_no_orphans_is_minimal(self):
        self.fake.tests_result = FakeProcess()

        payload = await self.run_tests()

        self.assertNotIn("orphans", payload)

    async def test_orphans_keep_group_name_and_source(self):
        self.fake.tests_result = FakeProcess(
            output=(
                "res://test/test_example.gd\n"
                "- Outside Tests\n"
                "    * test_params<parameterized>\n"
                "1 Orphans\n"
                "res://test/test_example.gd\n"
                "    - Outside Tests\n"
                "        * [<Node#1>(a.gd/A)]\n"
                "Totals\n"
                "Orphans   1\n"
            )
        )

        payload = await self.run_tests()

        self.assertEqual(
            payload["orphans"],
            {
                "count": 1,
                "leaks": [
                    {"test": "Outside Tests", "source": "a.gd/A"}
                ],
            },
        )

    async def test_end_of_run_orphans_do_not_hide_count(self):
        self.fake.tests_result = FakeProcess(
            output=(
                "res://test/test_example.gd\n"
                "  - test_one\n"
                "    1 Orphans\n"
                "      * [Node:1]\n"
                "Totals\n"
                "Orphans   2\n"
            )
        )

        payload = await self.run_tests()

        self.assertEqual(payload["orphans"]["count"], 1)

    async def test_pending_test_with_failing_assert_is_described(self):
        self.fake.tests_xml = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites name="GutTests" tests="2" failures="1">
  <testsuite name="test/test_pending.gd" tests="2" failures="1" skipped="1">
    <testcase name="test_ok" status="pass" classname="test/test_pending.gd"/>
    <testcase name="test_pending" status="pending" classname="test/test_pending.gd">
      <skipped message="pending"><![CDATA[pending]]></skipped>
    </testcase>
  </testsuite>
</testsuites>
"""
        self.fake.tests_result = FakeProcess("failed", 1)

        payload = await self.run_tests()

        self.assertEqual(payload["status"], "error")
        self.assertIn("failing and pending markers", payload["error"])
        self.assertNotIn("before_all/after_all", payload["error"])

    async def test_missing_results_is_error(self):
        self.fake.tests_xml = ""
        self.fake.tests_result = FakeProcess()

        payload = await self.run_tests()

        self.assertEqual(payload["status"], "error")
        self.assertFalse(payload["summary"]["all_passed"])
        self.assertEqual(
            set(payload["summary"]),
            {"passing", "failing", "risky", "pending", "all_passed"},
        )

    async def test_malformed_results_is_error(self):
        self.fake.tests_xml = "<testsuites>"
        self.fake.tests_result = FakeProcess()

        payload = await self.run_tests()

        self.assertEqual(payload["status"], "error")
        self.assertFalse(payload["summary"]["all_passed"])

    async def test_zero_test_run_is_not_reportable_as_success(self):
        self.fake.tests_xml = (
            '<?xml version="1.0"?><testsuites name="GutTests" '
            'tests="0" failures="0"></testsuites>'
        )
        self.fake.tests_result = FakeProcess()

        payload = await self.run_tests()

        self.assertEqual(payload["status"], "error")
        self.assertIn("ran no tests", payload["error"])
        self.assertFalse(payload["summary"]["all_passed"])
        self.assertEqual(payload["tests"]["failed"], [])

    async def test_summary_counts_all_gut_statuses(self):
        self.fake.tests_xml = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites name="GutTests" tests="4" failures="0">
  <testsuite name="test/statuses.gd" tests="4" failures="0" skipped="1">
    <testcase name="test_pass" status="pass" classname="test/statuses.gd"/>
    <testcase name="test_risky" status="no asserts" classname="test/statuses.gd"/>
    <testcase name="test_skipped" status="skipped" classname="test/statuses.gd"/>
    <testcase name="test_pending" status="pending" classname="test/statuses.gd"/>
  </testsuite>
</testsuites>
"""
        self.fake.tests_result = FakeProcess()

        payload = await self.run_tests()

        summary = payload["summary"]
        self.assertEqual(summary["passing"], 1)
        self.assertEqual(summary["failing"], 0)
        self.assertEqual(summary["risky"], 1)
        self.assertEqual(summary["pending"], 2)
        self.assertEqual(
            sum(summary[key] for key in ("passing", "failing", "risky", "pending")),
            4,
        )

    async def test_timestamped_results_file_is_read(self):
        self.fake.timestamped = True
        self.fake.tests_result = FakeProcess()

        payload = await self.run_tests()

        self.assertEqual(payload["summary"]["passing"], 1)

    async def test_spawn_failure_reports_error(self):
        self.fake.tests_result = FakeProcess(
            "failed",
            None,
            error="Failed to start Godot process: nope",
        )

        payload = await self.run_tests()

        self.assertEqual(payload["status"], "error")
        self.assertIn("Failed to start", payload["error"])
        self.assertEqual(server._last_test_run["status"], "error")

    async def test_result_shape_is_consistent(self):
        observed = []

        self.fake.tests_result = FakeProcess()
        observed.append(await self.run_tests())

        self.fake.import_result = FakeProcess(
            "failed", None, error="Godot process timed out.", timed_out=True
        )
        observed.append(await self.run_tests(import_resources=True))

        self.fake.run_gate = asyncio.Event()
        task = asyncio.create_task(self.run_tests())
        await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(observed[0]["status"], "passed")
        self.assertEqual(observed[1]["status"], "error")

        self.fake.run_gate = None
        self.fake.tests_xml = "<testsuites>"
        observed.append(await self.run_tests())

        for payload in observed:
            self.assertTrue(
                {"status", "error", "summary", "tests"} <= set(payload),
                payload,
            )
            self.assertEqual(
                set(payload["tests"]), {"failed", "risky", "pending", "passed"}
            )

    async def test_old_gut_run_has_version_warning(self):
        self.fake.tests_result = FakeProcess(
            output=VERSION_OUTPUT.format(version="9.3.0")
        )

        payload = await self.run_tests()

        warnings = payload["warnings"]["gut_version"]
        self.assertIn("9.3.0", warnings)
        self.assertIn("9.5.0", warnings)

    async def test_current_gut_run_has_no_version_warning(self):
        self.fake.tests_result = FakeProcess(
            output=VERSION_OUTPUT.format(version="9.5.0")
        )

        payload = await self.run_tests()

        self.assertNotIn("warnings", payload)

    async def test_cancelled_run_records_error(self):
        self.fake.run_gate = asyncio.Event()
        task = asyncio.create_task(self.run_tests())
        await asyncio.sleep(0.01)

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertIsNone(failures_payload())

    async def test_run_tests_import_success_is_reported(self):
        self.fake.import_result = FakeProcess()
        self.fake.tests_result = FakeProcess()

        payload = await self.run_tests(import_resources=True)

        self.assertEqual(payload["status"], "passed")
        self.assertEqual(payload["import"], {"status": "ok"})
        self.assertNotIn("warnings", payload)
        self.assertEqual(self.fake.run_tests_calls, 1)

    async def test_run_tests_nonzero_import_reports_structured_errors(self):
        self.fake.import_result = FakeProcess(
            "failed",
            1,
            error="Godot process exited with code 1.",
            output="[ERROR]: Couldn't open file 'res://bad.png'.\n",
        )
        self.fake.tests_result = FakeProcess()

        payload = await self.run_tests(import_resources=True)

        self.assertEqual(payload["status"], "passed")
        self.assertEqual(
            payload["import"],
            {
                "status": "failed",
                "exit_code": 1,
                "errors": ["Couldn't open file 'res://bad.png'."],
            },
        )
        self.assertEqual(self.fake.run_tests_calls, 1)

    async def test_run_tests_timeout_precedes_exit_code(self):
        self.fake.import_result = FakeProcess(
            "timed_out",
            -1,
            error="Godot process timed out.",
            timed_out=True,
        )
        self.fake.tests_result = FakeProcess()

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

        self.fake.tests_result = FakeProcess()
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


class ResultsFileTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_adopt_falls_back_when_delete_on_close_fails(self):
        results = parser.ResultsFile()
        results.reset()
        Path(results.path).write_text(SUMMARY_XML, encoding="utf-8")
        try:
            with mock.patch.object(
                parser.ctypes.windll.kernel32, "CreateFileW", return_value=-1
            ):
                results.adopt()
            self.assertEqual(results.read(), SUMMARY_XML)
        finally:
            path = results.path
            results.close()
            self.assertFalse(Path(path).exists())


if __name__ == "__main__":
    unittest.main()
