"""Progress notifications for running Godot processes."""

import re
import time
from typing import Any

from mcp.server.fastmcp import Context

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_TEST_RE = re.compile(r"^[*-]\s+test_")
_MAX_LINE = 120


def _clean(text: str) -> str:
    return _ANSI_RE.sub("", text).strip()


class ProgressReporter:
    """Report the current operation, state, and completed test count."""

    def __init__(
        self,
        ctx: Context | None,
        operation: str,
        *,
        throttle_seconds: float = 0.5,
    ) -> None:
        self._ctx = ctx
        self._operation = operation
        self._throttle = throttle_seconds
        self._last_emit = 0.0
        self._last_line = ""
        self._completed = 0

    async def start(self) -> None:
        await self._send("starting", force=True)

    async def update(self, state: str, *, force: bool = False) -> None:
        await self._send(state, force=force)

    async def feed(self, text: str) -> None:
        line = _clean(text)
        if not line:
            return
        self._last_line = line[:_MAX_LINE]
        if _TEST_RE.match(line):
            self._completed += 1
            await self._send("running", force=True)
        else:
            await self._send("running", force=False)

    async def finish(
        self,
        process: Any,
        summary: dict[str, Any] | None = None,
    ) -> None:
        if getattr(process, "timed_out", False):
            timeout = getattr(process, "timeout_seconds", 0)
            state = f"timed out after {timeout:g}s"
        elif getattr(process, "cancelled", False):
            state = "cancelled"
        elif getattr(process, "exit_code", None) == 0:
            duration = getattr(process, "duration_seconds", 0)
            state = f"completed in {duration:.1f}s"
        else:
            state = f"failed (exit code {getattr(process, 'exit_code', None)})"
        if summary:
            state += (
                f" - {summary.get('passing', 0)} passed, "
                f"{summary.get('failing', 0)} failed"
            )
        await self._send(state, force=True)

    def _message(self, state: str) -> str:
        text = f"{self._operation}: {state}"
        if state == "running" and self._completed:
            word = "test" if self._completed == 1 else "tests"
            text += f" - {self._completed} {word} completed"
        elif state == "running" and self._last_line:
            text += f" - {self._last_line}"
        return text

    async def _send(self, state: str, *, force: bool) -> None:
        if self._ctx is None:
            return
        now = time.monotonic()
        if not force and now - self._last_emit < self._throttle:
            return
        self._last_emit = now
        message = self._message(state)
        try:
            await self._ctx.report_progress(float(self._completed), None, message)
        except TypeError:
            # Older MCP versions do not accept the message argument.
            try:
                await self._ctx.report_progress(float(self._completed), None)
            except Exception:
                return
            try:
                await self._ctx.info(message)
            except Exception:
                pass
        except Exception:
            pass
