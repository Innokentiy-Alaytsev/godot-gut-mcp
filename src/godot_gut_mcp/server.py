"""MCP server that runs Godot/GUT tests through an asynchronous process manager."""

from contextlib import asynccontextmanager
from typing import Any

from mcp.server.fastmcp import Context, FastMCP

from .parser import parse_gut_output
from .process import ProcessHandle
from .progress import ProgressReporter
from .runner import GutRunner

runner = GutRunner()
processes = runner.manager


@asynccontextmanager
async def lifespan(_server: FastMCP):
    """Stop background Godot processes when the MCP server shuts down."""
    try:
        yield
    finally:
        await processes.shutdown()


mcp = FastMCP("godot-gut", lifespan=lifespan)


def _has_test_results(parsed: dict[str, Any]) -> bool:
    summary = parsed.get("summary") or {}
    if parsed.get("tests"):
        return True
    return any(
        int(summary.get(key) or 0)
        for key in ("passing", "failing", "risky", "pending")
    )


def _mark_incomplete(payload: dict[str, Any]) -> None:
    summary = payload.get("summary")
    if isinstance(summary, dict):
        summary["all_passed"] = False


def _tests_payload(
    result: ProcessHandle,
    parsed: dict[str, Any],
    import_warning: str | None = None,
) -> dict[str, Any]:
    """Merge parsed GUT results with the process outcome."""
    payload = dict(parsed)
    payload["process"] = result.snapshot(tail=4000)
    if import_warning:
        payload["import_warning"] = import_warning

    if result.timed_out or result.cancelled:
        payload["status"] = "error"
        payload["error"] = (
            result.error or "Godot process was stopped before the tests completed."
        )
        payload["timed_out"] = result.timed_out
        payload["timeout_seconds"] = result.timeout_seconds
        _mark_incomplete(payload)
        return payload

    if result.error and result.exit_code is None:
        payload["status"] = "error"
        payload["error"] = result.error
        _mark_incomplete(payload)
        return payload

    if result.exit_code not in (0, None):
        summary = parsed.get("summary") or {}
        has_summary = any(
            int(summary.get(key) or 0)
            for key in ("passing", "failing", "risky", "pending")
        )
        if not _has_test_results(parsed):
            payload["status"] = "error"
            payload["error"] = (
                result.error or f"Godot process exited with code {result.exit_code}."
            )
            _mark_incomplete(payload)
            return payload
        if not has_summary:
            payload["status"] = "error"
            payload["error"] = (
                result.error
                or f"Godot process exited with code {result.exit_code} "
                "before reporting a test summary."
            )
            _mark_incomplete(payload)
            return payload

    return payload


def _process_error(result: ProcessHandle, message: str | None = None) -> dict[str, Any]:
    return {
        "status": "error",
        "error": message or result.error or "Godot process failed.",
        "process_id": result.process_id,
        "timed_out": result.timed_out,
        "timeout_seconds": result.timeout_seconds,
        "exit_code": result.exit_code,
        "duration_seconds": round(result.duration_seconds, 3),
        "process": result.snapshot(tail=4000),
    }


async def _run_tests(
    *,
    gdir: str | None,
    gtest: str | None,
    include_subdirs: bool,
    operation: str,
    ctx: Context | None,
) -> dict[str, Any]:
    reporter = ProgressReporter(ctx, operation)
    await reporter.start()
    await reporter.update("preparing - importing project resources", force=True)

    import_result = await runner.ensure_import()
    if (
        import_result.timed_out
        or import_result.cancelled
        or import_result.exit_code is None
    ):
        if import_result.timed_out:
            await reporter.update(
                f"timed out after {import_result.timeout_seconds:g}s during project import",
                force=True,
            )
        elif import_result.cancelled:
            await reporter.update("cancelled during project import", force=True)
        else:
            await reporter.update(
                f"failed during project import - {import_result.error or 'unknown error'}",
                force=True,
            )
        return _process_error(
            import_result,
            "GUT tests could not start: "
            f"{import_result.error or 'the Godot project import failed.'}",
        )

    import_warning = None
    if import_result.exit_code != 0:
        import_warning = (
            f"Godot project import exited with code {import_result.exit_code}; "
            "tests were still started."
        )

    await reporter.update("running", force=True)
    result = await runner.run_tests(
        gdir=gdir,
        gtest=gtest,
        include_subdirs=include_subdirs,
        on_output=reporter.feed,
        operation=operation,
    )
    parsed = parse_gut_output(result.output_text)
    await reporter.finish(result, summary=parsed.get("summary"))
    return _tests_payload(result, parsed, import_warning)


@mcp.tool()
async def run_all_tests(test_dir: str = "res://test", ctx: Context = None) -> dict:
    """Run every GUT test under test_dir and return a structured summary.

    Godot runs in a separate process, so the MCP server stays responsive while
    the suite is running.
    """
    return await _run_tests(
        gdir=test_dir,
        gtest=None,
        include_subdirs=True,
        operation="GUT test suite",
        ctx=ctx,
    )


@mcp.tool()
async def run_test_file(file_path: str, ctx: Context = None) -> dict:
    """Run a single GUT test script, for example res://test/test_player.gd."""
    return await _run_tests(
        gdir=None,
        gtest=file_path,
        include_subdirs=False,
        operation=f"GUT test file {file_path}",
        ctx=ctx,
    )


@mcp.tool()
async def get_failures(test_dir: str = "res://test", ctx: Context = None) -> list:
    """Return only the failed tests from a full suite run."""
    payload = await _run_tests(
        gdir=test_dir,
        gtest=None,
        include_subdirs=True,
        operation="GUT test suite",
        ctx=ctx,
    )
    if payload.get("status") == "error":
        return [payload]
    return [
        test for test in payload.get("tests", []) if test.get("status") == "failed"
    ]


@mcp.tool()
async def run_godot(
    args: list[str],
    operation: str = "Godot process",
    wait: bool = True,
    ctx: Context = None,
) -> dict:
    """Run Godot with an arbitrary list of command-line arguments.

    The executable comes from GODOT_PATH.  GODOT_PROJECT_PATH is added as
    --path unless args already contain one.  Set wait=False to return
    immediately and monitor the process with get_process_status,
    wait_for_process, or cancel_process.
    """
    operation = (operation or "").strip() or "Godot process"
    reporter = ProgressReporter(ctx, operation)
    await reporter.start()

    process = await runner.start_args(
        args,
        operation=operation,
        on_output=reporter.feed,
    )
    if process.is_running:
        await reporter.update("running", force=True)
    if not wait:
        return process.snapshot(tail=4000)

    result = await process.wait()
    await reporter.finish(result)
    payload = result.snapshot(tail=20000)
    if result.timed_out or result.cancelled:
        payload["status"] = "error"
        payload["error"] = result.error or "Godot process was terminated."
    return payload


@mcp.tool()
def get_process_status(process_id: str) -> dict:
    """Return the current state and recent output of a tracked Godot process."""
    process = processes.get(process_id)
    if process is None:
        return {
            "status": "not_found",
            "error": f"No tracked process with id {process_id!r}.",
        }
    return process.snapshot(tail=4000)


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
    payload = result.snapshot(tail=20000)
    if result.timed_out or result.cancelled:
        payload["status"] = "error"
        payload["error"] = result.error or "Godot process was terminated."
    return payload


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
    return result.snapshot(tail=4000)


def main():
    """Start the MCP server."""
    mcp.run()


if __name__ == "__main__":
    main()
