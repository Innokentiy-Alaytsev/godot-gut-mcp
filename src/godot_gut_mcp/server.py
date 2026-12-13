"""MCP server that runs Godot/GUT tests through an asynchronous process manager."""

import asyncio
import copy
import json
import re
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.fastmcp import Context, FastMCP
from mcp.types import CallToolResult, TextContent

from .parser import (
    INVALID_RESULTS,
    ResultsFile,
    gut_version_warning,
    parse_gut_output,
    parse_gut_xml,
)
from .process import ProcessHandle
from .progress import ProgressReporter
from .runner import GutRunner

runner = GutRunner()
processes = runner.manager
results_file = ResultsFile()
_last_test_run: dict[str, Any] | None = None

_IMPORT_OPERATION = "Godot project import"
_IMPORT_PREPARING = "preparing - importing project resources"
_HOOK_FAILURE_RE = re.compile(
    r"before_all/after_all assert failed|assert\(s\) in before_all/after_all",
    re.IGNORECASE,
)

_import_lock = asyncio.Lock()
_import_tasks: set[asyncio.Task[None]] = set()


@asynccontextmanager
async def lifespan(_server: FastMCP):
    """Stop background Godot processes when the MCP server shuts down."""
    try:
        yield
    finally:
        await processes.shutdown()
        if _import_tasks:
            await asyncio.gather(*list(_import_tasks), return_exceptions=True)


_IMPORT_RULES = """\
Godot asset import is manual and slow — its cost scales with the changed assets
and can reach minutes or more on large projects. Call import_project_resources
only when an importable asset (image, audio, font, 3D model, video, translation)
was added or changed and the next run loads it, or when `.godot/imported/` is
missing or a new class_name is unresolved. Scripts, scenes, resources, shaders
and json/txt/cfg load directly. Processes are killed after GODOT_MCP_TIMEOUT
(default 120s), which also applies with wait=false. If killed by this timeout,
stop and ask the user to raise it (server restart required); do not retry.
GUT 9.5.0 or newer is required. Older GUT versions are still attempted, but their
runs carry a gut_version_warning because failure messages may break the results.\
"""

mcp = FastMCP("godot-gut", lifespan=lifespan, instructions=_IMPORT_RULES)


def _mark_incomplete(payload: dict[str, Any]) -> None:
    summary = payload.get("summary")
    if isinstance(summary, dict):
        summary["all_passed"] = False


def _read_results() -> dict[str, Any]:
    """Adopt and parse the current results file."""
    results_file.adopt()
    parsed = parse_gut_xml(results_file.read())
    if results_file.error:
        parsed["results_valid"] = False
        parsed["results_error"] = results_file.error
    return parsed


def _last_result_payload(
    payload: dict[str, Any],
    result: ProcessHandle | None,
    parsed: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize the last-run payload to the same schema for every outcome."""
    normalized = dict(payload)
    if parsed is not None:
        normalized.setdefault("summary", parsed.get("summary") or {})
        normalized.setdefault("tests", parsed.get("tests") or [])
    summary = normalized.setdefault("summary", {})
    normalized.setdefault("tests", [])
    normalized.setdefault("error", None)
    if "status" not in normalized:
        normalized["status"] = (
            "completed"
            if summary.get("all_passed", True)
            else "tests_failed"
        )
    if result is not None:
        normalized.setdefault("process_id", result.process_id)
        normalized.setdefault("process", process_info(result))
    return normalized


def process_info(result: ProcessHandle) -> dict[str, Any]:
    return {
        "process_id": result.process_id,
        "status": result.status,
        "exit_code": result.exit_code,
        "duration_seconds": round(result.duration_seconds, 3),
        "timed_out": result.timed_out,
        "cancelled": result.cancelled,
        **({"error": result.error} if result.error else {}),
    }


def _import_error(result: ProcessHandle) -> str:
    """Build a human-readable import failure message with correct precedence."""
    if result.timed_out:
        return f"{_IMPORT_OPERATION} timed out after {result.timeout_seconds:g}s."
    if result.cancelled:
        return f"{_IMPORT_OPERATION} was cancelled."
    if result.exit_code is None:
        return f"{_IMPORT_OPERATION} failed: {result.error or 'unknown error'}."
    return f"{_IMPORT_OPERATION} exited with code {result.exit_code}."


def _import_summary(result: ProcessHandle) -> dict[str, Any]:
    """Return compact metadata about an import process."""
    return {
        **process_info(result),
        "timeout_seconds": result.timeout_seconds,
    }


def _import_status(result: ProcessHandle) -> dict[str, Any]:
    """Short import outcome for test runs, without raw process output."""
    if result.timed_out:
        return {
            "status": "timeout",
            "error": f"Import timed out after {result.timeout_seconds:g}s.",
        }
    if result.cancelled:
        return {"status": "cancelled", "error": "Import was cancelled."}
    if result.exit_code not in (0, None):
        return {
            "status": "failed",
            "exit_code": result.exit_code,
            "errors": parse_gut_output(result.output_text)["errors"][:20],
        }
    return {"status": "ok"}


def _finished_payload(
    result: ProcessHandle,
    *,
    import_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = process_info(result)
    if result.timed_out or result.cancelled:
        payload["status"] = "error"
        payload["error"] = result.error or "Godot process was terminated."
    info = parse_gut_output(result.output_text)
    if info["orphans"]:
        payload["orphans"] = info["orphans"]
    if import_info is not None:
        payload["import"] = import_info
    return payload


def _tests_payload(
    result: ProcessHandle,
    parsed: dict[str, Any],
    import_status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge parsed GUT results with the process outcome."""
    info = parse_gut_output(result.output_text)
    unreported = int(parsed.pop("unreported_failures", 0) or 0)
    suite_failures = int(parsed.pop("suite_failures", 0) or 0)
    has_pending = bool(parsed.pop("has_pending", False))
    valid = bool(parsed.pop("results_valid", False))
    results_error = parsed.pop("results_error", None)
    payload = dict(parsed)
    payload["_orphans"] = info["orphans"]
    payload["_orphan_count"] = info["orphan_count"]
    if import_status is not None:
        payload["import"] = import_status
    warning = gut_version_warning(result.output_text)
    if warning:
        payload["gut_version_warning"] = warning

    def fail(error: str, details: list[str] | None = None) -> dict[str, Any]:
        payload["status"] = "error"
        payload["error"] = error
        if details:
            payload["errors"] = details
        _mark_incomplete(payload)
        return payload

    if result.timed_out or result.cancelled:
        payload["timed_out"] = result.timed_out
        payload["timeout_seconds"] = result.timeout_seconds
        return fail(
            result.error or "Godot process was stopped before the tests completed."
        )

    if result.error and result.exit_code is None:
        return fail(result.error)

    if not valid:
        return fail(results_error or INVALID_RESULTS, info["errors"] or None)

    summary = payload.get("summary") or {}
    failing = int(summary.get("failing") or 0)
    if result.exit_code not in (0, None):
        summary["all_passed"] = False

    if not payload.get("tests"):
        error = (
            "GUT ran no tests; check test_dir, the test file prefix/suffix, "
            "or the test collection."
        )
        if info["hook_failures"]:
            error += f" {info['hook_failures']} assertion(s) failed in before_all/after_all."
        return fail(error, info["errors"] or None)

    if _HOOK_FAILURE_RE.search(result.output_text):
        payload["suite_failure_warning"] = (
            f"{info['hook_failures']} assertion(s) failed in before_all/after_all; "
            "they are not listed under tests."
            if info["hook_failures"]
            else "GUT reported a before_all/after_all assertion failure; it is not "
            "listed under tests."
        )
    elif suite_failures:
        payload["suite_failure_warning"] = (
            f"GUT reported {suite_failures} failing assertion(s) in test suites "
            "that have no failed test cases; before_all/after_all failures are "
            "counted at suite level and are not listed under tests."
        )

    if unreported and has_pending and not failing and unreported == 1:
        message = (
            "One test has both failing and pending markers; GUT exports it as "
            "pending without a failure element, so its assertion detail is "
            "not available."
        )
        if result.exit_code not in (0, None):
            message += f" Godot exited with code {result.exit_code}."
        return fail(message)

    if unreported or (result.exit_code not in (0, None) and failing == 0):
        if unreported:
            message = (
                f"GUT reported {unreported} failing assertion(s) outside of "
                "test cases, such as before_all/after_all failures."
            )
            if result.exit_code not in (0, None):
                message += f" Godot exited with code {result.exit_code}."
        else:
            message = (
                result.error or f"Godot process exited with code {result.exit_code}."
            )
        return fail(message)

    return payload


def _stamp_tests_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Mark the run outcome: ``None`` when the run failed, else all_passed."""
    summary = payload.get("summary") or {}
    if payload.get("status") == "error":
        passed = None
    else:
        passed = bool(summary.get("all_passed"))
    payload["_passed"] = passed
    return payload


def _test_run_view(payload: dict[str, Any] | None) -> dict[str, Any]:
    """Build the agent-facing result of a test run.

    Tests are grouped by outcome; entries omit their status because the list
    name already states it.  Full process output is kept only for error runs.
    """
    if payload is None:
        return {"error": "No test run results are available."}

    passed = payload.get("_passed")
    tests = payload.get("tests") or []

    def group(name: str) -> list[dict[str, Any]]:
        return [
            {
                key: test[key]
                for key in ("file", "test", "message", "line")
                if key in test
            }
            for test in tests
            if test.get("status") == name
        ]

    view: dict[str, Any] = {
        "status": "passed" if passed else ("failed" if passed is False else "error"),
        "error": payload.get("error"),
        "summary": payload.get("summary") or {},
        "tests": {
            "failed": group("failed"),
            "risky": group("risky"),
            "pending": group("pending"),
            "passed": _passed_by_file(tests),
        },
    }

    if payload.get("errors"):
        view["errors"] = payload["errors"]

    orphans = payload.get("_orphans") or []
    orphan_count = payload.get("_orphan_count")
    if orphans or orphan_count:
        view["orphans"] = {
            "count": len(orphans) or orphan_count or 0,
            "leaks": orphans,
        }

    import_status = payload.get("import")
    if import_status is not None:
        view["import"] = import_status

    warnings = {
        key: payload[flag]
        for key, flag in (
            ("gut_version", "gut_version_warning"),
            ("suite_failure", "suite_failure_warning"),
        )
        if payload.get(flag)
    }
    if warnings:
        view["warnings"] = warnings

    return view


def _passed_by_file(tests: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Passed test names grouped by file, so same-named tests stay distinct."""
    passed: dict[str, list[str]] = {}
    for test in tests:
        if test.get("status") == "passed":
            passed.setdefault(test.get("file") or "", []).append(test["test"])
    return passed


def _process_error(result: ProcessHandle, message: str | None = None) -> dict[str, Any]:
    info = process_info(result)
    return {
        **info,
        "status": "error",
        "error": message or result.error or "Godot process failed.",
        "timeout_seconds": result.timeout_seconds,
    }


async def _run_import(
    *, fatal_nonzero: bool
) -> tuple[ProcessHandle, dict[str, Any], str | None]:
    """Run the import phase and classify its result.

    Timeouts, cancellations and spawn failures are always fatal. A non-zero
    exit is fatal only when ``fatal_nonzero`` is true.
    """
    result = await runner.import_resources()
    info = _import_summary(result)
    if result.timed_out or result.cancelled or result.exit_code is None:
        return result, info, _import_error(result)
    if result.exit_code != 0 and fatal_nonzero:
        return result, info, _import_error(result)
    return result, info, None


def _release_import_lock_when_done(process: ProcessHandle) -> None:
    """Release the import lock after a background import finishes."""

    async def release() -> None:
        try:
            await process.wait()
        except Exception:
            pass
        finally:
            _import_lock.release()

    task = asyncio.create_task(release(), name=f"release-{process.process_id}")
    _import_tasks.add(task)
    task.add_done_callback(_import_tasks.discard)


async def _run_tests(
    *,
    gdir: str | None,
    gtest: str | None,
    include_subdirs: bool,
    import_resources: bool,
    operation: str,
    ctx: Context | None,
) -> dict[str, Any]:
    global _last_test_run

    reporter = ProgressReporter(ctx, operation)
    await reporter.start()

    import_status = None
    async with _import_lock:
        if import_resources:
            await reporter.update(_IMPORT_PREPARING, force=True)
            import_result, _import_info, import_error = await _run_import(
                fatal_nonzero=False
            )
            if import_error:
                await reporter.update(f"not started - {import_error}", force=True)
                message = f"GUT tests could not start: {import_error}"
                payload = _stamp_tests_payload(
                    _last_result_payload(
                        _process_error(import_result, message), import_result
                    )
                )
                _last_test_run = payload
                return _test_run_view(payload)
            import_status = _import_status(import_result)

        await reporter.update("running", force=True)
        results_file.reset()
        try:
            result = await runner.run_tests(
                gdir=gdir,
                gtest=gtest,
                include_subdirs=include_subdirs,
                junit_xml_file=results_file.path,
                on_output=reporter.feed,
                operation=operation,
            )
        except asyncio.CancelledError:
            _last_test_run = _stamp_tests_payload(
                _last_result_payload(
                    {
                        "status": "error",
                        "error": "GUT test run was cancelled.",
                        "cancelled": True,
                    },
                    None,
                    _read_results(),
                )
            )
            if import_status is not None:
                _last_test_run["import"] = import_status
            raise
        except Exception as exc:
            _last_test_run = _stamp_tests_payload(
                _last_result_payload(
                    {"status": "error", "error": f"GUT test run failed: {exc}"},
                    None,
                    _read_results(),
                )
            )
            if import_status is not None:
                _last_test_run["import"] = import_status
            raise
        finally:
            results_file.adopt()

    parsed = _read_results()
    await reporter.finish(result, summary=parsed.get("summary"))
    payload = _tests_payload(result, parsed, import_status)
    _last_test_run = _stamp_tests_payload(payload)
    return _test_run_view(payload)


@mcp.tool()
async def import_project_resources(wait: bool = True, ctx: Context = None) -> dict:
    """Import before a run that loads a newly added/changed importable asset, or
    when `.godot/imported/` is missing or a new class_name is unresolved. Prefer
    one call before several runs.

    wait: true blocks; false runs in background and returns process_id for the
    process tools. Both are killed after GODOT_MCP_TIMEOUT; if that happens, ask
    the user to raise it (server restart required) and do not retry. A background
    import blocks test runs until it finishes; avoid starting run_godot during it.

    Failed synchronous imports return status="error"; check background imports
    with the process tools.
    """
    if not wait:
        reporter = ProgressReporter(ctx, _IMPORT_OPERATION)
        await reporter.start()
        await _import_lock.acquire()
        try:
            process = await runner.start_import()
        except BaseException:
            _import_lock.release()
            raise
        if process.is_running:
            _release_import_lock_when_done(process)
            await reporter.update("running", force=True)
            return process_info(process)
        _import_lock.release()
        await reporter.finish(process)
        if process.status != "completed":
            return _process_error(process)
        return process_info(process)

    reporter = ProgressReporter(ctx, _IMPORT_OPERATION)
    await reporter.start()
    async with _import_lock:
        result, _info, error = await _run_import(fatal_nonzero=True)

    await reporter.finish(result)
    if error:
        return _process_error(result, error)
    return process_info(result)


@mcp.tool()
async def run_all_tests(
    test_dir: str = "res://test",
    import_resources: bool = False,
    ctx: Context = None,
) -> dict:
    """Run every GUT test under test_dir and return the test run result.

    status is "passed", "failed" (some tests failed), or "error" (the run could
    not complete; see error).  summary holds the counts: passing, failing,
    risky, pending and all_passed.

    tests groups every testcase by status:
    - failed: list of {file, test, message, line}, where line is the assertion's
      line in the test file;
    - risky: list of {file, test}, no message;
    - pending: list of {file, test, message}, the text passed to pending();
    - passed: {file: [test names]} - names only, no message.

    errors lists GUT's own error lines when the run could not complete.
    orphans appears only when leaked nodes were detected, as
    {count, leaks: [{test, source}]}; source is the script/class that leaked,
    test is the scope in which GUT noticed it.
    warnings appears when a warning applies (gut_version, suite_failure).
    import appears when import_resources was requested, as {status}.
    Raw Godot output is never included.

    import_resources: Import changed assets first. Default false. A non-zero
    import exit still runs tests and reports `import.status` as "failed" (with
    exit_code and errors); an import that times out or is cancelled stops the
    run with `status` "error".
    """
    return await _run_tests(
        gdir=test_dir,
        gtest=None,
        include_subdirs=True,
        import_resources=import_resources,
        operation="GUT test suite",
        ctx=ctx,
    )


@mcp.tool()
async def run_test_file(
    file_path: str,
    import_resources: bool = False,
    ctx: Context = None,
) -> dict:
    """Run a single GUT test script, for example res://test/test_player.gd.

    Returns the same result shape as run_all_tests.

    import_resources: Import changed assets first. Default false. A non-zero
    import exit still runs tests and reports `import.status` as "failed" (with
    exit_code and errors); an import that times out or is cancelled stops the
    run with `status` "error".
    """
    return await _run_tests(
        gdir=None,
        gtest=file_path,
        include_subdirs=False,
        import_resources=import_resources,
        operation=f"GUT test file {file_path}",
        ctx=ctx,
    )


@mcp.tool()
def get_failures() -> Any:
    """Return only the failed tests from the last test run without running GUT again.

    Returns an object with one key, ``failures``:
    - a list of failed tests when the run completed;
    - an empty list when every test passed;
    - null when there are no results or the run itself errored (use the run
      tool result for the error).
    """
    run = _last_test_run
    if run is None or run.get("_passed") is None:
        failures = None
    else:
        failures = copy.deepcopy(_test_run_view(run)["tests"]["failed"])
    # A root null is lost by the SDK's content conversion, so always send JSON.
    return CallToolResult(
        content=[
            TextContent(
                type="text",
                text=json.dumps({"failures": failures}, indent=2),
            )
        ]
    )


@mcp.tool()
async def run_godot(
    args: list[str],
    operation: str = "Godot process",
    wait: bool = True,
    import_resources: bool = False,
    ctx: Context = None,
) -> dict:
    """Run Godot with an arbitrary list of command-line arguments.

    The executable comes from GODOT_PATH.  GODOT_PROJECT_PATH is added as
    --path unless args already contain one.  Set wait=False to return as soon as
    the command starts and monitor it with get_process_status,
    wait_for_process, or cancel_process.

    import_resources: Import changed assets first. Default false. The import
    always finishes before the command starts, even when wait=False. Any import
    failure aborts the command.
    """
    operation = (operation or "").strip() or "Godot process"
    reporter = ProgressReporter(ctx, operation)
    await reporter.start()

    import_info = None
    if import_resources:
        await reporter.update(_IMPORT_PREPARING, force=True)
        async with _import_lock:
            import_result, _import_info, import_error = await _run_import(
                fatal_nonzero=True
            )
        if import_error:
            await reporter.update(f"not started - {import_error}", force=True)
            message = f"Godot command was not started: {import_error}"
            return _process_error(import_result, message)
        import_info = _import_status(import_result)

    process = await runner.start_args(
        args,
        operation=operation,
        on_output=reporter.feed,
    )
    if process.is_running:
        await reporter.update("running", force=True)
    if not wait:
        payload = process_info(process)
        if process.status in ("failed", "timed_out", "cancelled"):
            payload = _process_error(process)
        if import_info is not None:
            payload["import"] = import_info
        return payload

    result = await process.wait()
    await reporter.finish(result)
    payload = _finished_payload(result)
    if import_info is not None:
        payload["import"] = import_info
    return payload


@mcp.tool()
def get_process_status(process_id: str) -> dict:
    """Return the current state of a tracked Godot process."""
    process = processes.get(process_id)
    if process is None:
        return {
            "status": "not_found",
            "error": f"No tracked process with id {process_id!r}.",
        }
    return process_info(process)


@mcp.tool()
async def wait_for_process(process_id: str, ctx: Context = None) -> dict:
    """Wait for a background Godot process to finish and return its result."""
    process = processes.get(process_id)
    if process is None:
        return {
            "status": "not_found",
            "error": f"No tracked process with id {process_id!r}.",
        }
    reporter = ProgressReporter(ctx, process.operation)
    await reporter.start()
    if process.is_running:
        await reporter.update("running", force=True)
    result = await process.wait()
    await reporter.finish(result)
    return _finished_payload(result)


@mcp.tool()
async def cancel_process(process_id: str) -> dict:
    """Stop a tracked Godot process and all of its child processes."""
    process = processes.get(process_id)
    if process is None:
        return {
            "status": "not_found",
            "error": f"No tracked process with id {process_id!r}.",
        }
    result = await process.cancel()
    return process_info(result)


def main():
    """Start the MCP server."""
    mcp.run()


if __name__ == "__main__":
    main()
