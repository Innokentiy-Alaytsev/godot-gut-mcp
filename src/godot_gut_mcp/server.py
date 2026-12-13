"""MCP server that runs Godot/GUT tests through an asynchronous process manager."""

import asyncio
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.fastmcp import Context, FastMCP

from .parser import parse_gut_output
from .process import ProcessHandle
from .progress import ProgressReporter
from .runner import GutRunner

runner = GutRunner()
processes = runner.manager

_IMPORT_OPERATION = "Godot project import"
_IMPORT_PREPARING = "preparing - importing project resources"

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
stop and ask the user to raise it (server restart required); do not retry.\
"""

mcp = FastMCP("godot-gut", lifespan=lifespan, instructions=_IMPORT_RULES)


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
    summary: dict[str, Any] = {
        "process_id": result.process_id,
        "status": result.status,
        "exit_code": result.exit_code,
        "duration_seconds": round(result.duration_seconds, 3),
        "timeout_seconds": result.timeout_seconds,
        "timed_out": result.timed_out,
        "cancelled": result.cancelled,
    }
    if result.error:
        summary["error"] = result.error
    if result.status != "completed":
        summary["output_tail"] = result.output_text[-2000:]
    return summary


def _finished_payload(
    result: ProcessHandle,
    *,
    tail: int = 20000,
    import_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = result.snapshot(tail=tail)
    if result.timed_out or result.cancelled:
        payload["status"] = "error"
        payload["error"] = result.error or "Godot process was terminated."
    if import_info is not None:
        payload["import"] = import_info
    return payload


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
    reporter = ProgressReporter(ctx, operation)
    await reporter.start()

    import_warning = None
    import_info = None
    async with _import_lock:
        if import_resources:
            await reporter.update(_IMPORT_PREPARING, force=True)
            import_result, import_info, import_error = await _run_import(
                fatal_nonzero=False
            )
            if import_error:
                await reporter.update(f"not started - {import_error}", force=True)
                message = f"GUT tests could not start: {import_error}"
                return _process_error(import_result, message)
            if import_result.exit_code not in (0, None):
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
    payload = _tests_payload(result, parsed, import_warning)
    if import_info is not None:
        payload["import"] = import_info
    return payload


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
            return process.snapshot(tail=4000)
        _import_lock.release()
        await reporter.finish(process)
        if process.status != "completed":
            return _process_error(process)
        return process.snapshot(tail=4000)

    reporter = ProgressReporter(ctx, _IMPORT_OPERATION)
    await reporter.start()
    async with _import_lock:
        result, _info, error = await _run_import(fatal_nonzero=True)

    await reporter.finish(result)
    if error:
        return _process_error(result, error)
    return result.snapshot(tail=4000)


@mcp.tool()
async def run_all_tests(
    test_dir: str = "res://test",
    import_resources: bool = False,
    ctx: Context = None,
) -> dict:
    """Run every GUT test under test_dir and return a structured summary.

    Godot runs in a separate process, so the MCP server stays responsive while
    the suite is running.

    import_resources: Import changed assets first. Default false. A non-zero
    import exit still runs tests and adds import_warning.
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

    import_resources: Import changed assets first. Default false. A non-zero
    import exit still runs tests and adds import_warning.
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
async def get_failures(
    test_dir: str = "res://test",
    import_resources: bool = False,
    ctx: Context = None,
) -> list:
    """Return only the failed tests from a full suite run.

    import_resources: Import changed assets first. Default false. A non-zero
    import exit still runs tests and adds import_warning.
    """
    payload = await _run_tests(
        gdir=test_dir,
        gtest=None,
        include_subdirs=True,
        import_resources=import_resources,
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
            import_result, import_info, import_error = await _run_import(
                fatal_nonzero=True
            )
        if import_error:
            await reporter.update(f"not started - {import_error}", force=True)
            message = f"Godot command was not started: {import_error}"
            return _process_error(import_result, message)

    process = await runner.start_args(
        args,
        operation=operation,
        on_output=reporter.feed,
    )
    if process.is_running:
        await reporter.update("running", force=True)
    if not wait:
        payload = process.snapshot(tail=4000)
        if process.status in ("failed", "timed_out", "cancelled"):
            payload = _process_error(process)
        if import_info is not None:
            payload["import"] = import_info
        return payload

    result = await process.wait()
    await reporter.finish(result)
    return _finished_payload(result, tail=20000, import_info=import_info)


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
    return _finished_payload(result, tail=20000)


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
