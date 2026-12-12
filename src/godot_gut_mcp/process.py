"""Run Godot in a separate process and track its state."""

import asyncio
import contextlib
import os
import signal
import subprocess
import sys
import time
from typing import Awaitable, Callable, Sequence

DEFAULT_TIMEOUT_SECONDS = 120.0
TIMEOUT_ENV_VAR = "GODOT_MCP_TIMEOUT"
MAX_FINISHED_PROCESSES = 20

OutputCallback = Callable[[str], Awaitable[None]]


def get_timeout_seconds() -> float:
    """Return the configured process timeout in seconds."""
    try:
        value = float(os.environ.get(TIMEOUT_ENV_VAR, DEFAULT_TIMEOUT_SECONDS))
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_TIMEOUT_SECONDS


async def kill_process_tree(process: asyncio.subprocess.Process) -> None:
    """Terminate the process and all of its children."""
    if process.returncode is not None:
        return

    if sys.platform == "win32":
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/PID",
                str(process.pid),
                "/T",
                "/F",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            await killer.wait()
        except (FileNotFoundError, OSError):
            pass
        with contextlib.suppress(ProcessLookupError, OSError):
            process.kill()
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        with contextlib.suppress(ProcessLookupError, OSError):
            process.kill()

    try:
        await asyncio.wait_for(process.wait(), 5)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError, OSError):
            process.kill()


class ProcessHandle:
    """A running Godot process with captured output and status."""

    def __init__(
        self,
        process_id: str,
        command: Sequence[str],
        operation: str,
        *,
        timeout_seconds: float,
        env: dict[str, str] | None,
        cwd: str | None,
        on_output: OutputCallback | None,
    ) -> None:
        self.process_id = process_id
        self.command = list(command)
        self.operation = operation
        self.timeout_seconds = timeout_seconds
        self.status = "pending"
        self.pid: int | None = None
        self.exit_code: int | None = None
        self.error: str | None = None
        self.timed_out = False
        self.cancelled = False
        self.output: list[str] = []
        self.started = time.monotonic()
        self.finished: float | None = None
        self._env = env
        self._cwd = cwd
        self._on_output = on_output
        self._process: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def output_text(self) -> str:
        return "".join(self.output)

    @property
    def duration_seconds(self) -> float:
        return max(0.0, (self.finished or time.monotonic()) - self.started)

    @property
    def is_running(self) -> bool:
        return self.status == "running"

    async def start(self) -> None:
        kwargs = (
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
            if sys.platform == "win32"
            else {"start_new_session": True}
        )
        try:
            self._process = await asyncio.create_subprocess_exec(
                *self.command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=self._cwd,
                env=self._env,
                **kwargs,
            )
        except (OSError, ValueError) as exc:
            self.status = "failed"
            self.error = f"Failed to start Godot process: {exc}"
            self.finished = time.monotonic()
            return

        self.pid = self._process.pid
        self.status = "running"
        self._task = asyncio.create_task(self._monitor())

    async def wait(self) -> "ProcessHandle":
        if self._task is not None:
            await self._task
        return self

    async def cancel(self) -> "ProcessHandle":
        if self.status in ("completed", "failed", "timed_out", "cancelled"):
            return self
        self.cancelled = True
        if self._process is None:
            self.status = "cancelled"
            self.finished = time.monotonic()
            return self
        await kill_process_tree(self._process)
        if self._task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        return self

    def snapshot(self, tail: int = 4000) -> dict:
        text = self.output_text
        if tail and len(text) > tail:
            text = text[-tail:]
        return {
            "process_id": self.process_id,
            "operation": self.operation,
            "status": self.status,
            "pid": self.pid,
            "command": list(self.command),
            "exit_code": self.exit_code,
            "duration_seconds": round(self.duration_seconds, 3),
            "timeout_seconds": self.timeout_seconds,
            "timed_out": self.timed_out,
            "cancelled": self.cancelled,
            "error": self.error,
            "output": text,
        }

    async def _monitor(self) -> None:
        assert self._process is not None
        reader = asyncio.create_task(self._read_output())
        try:
            try:
                await asyncio.wait_for(self._process.wait(), self.timeout_seconds)
            except asyncio.TimeoutError:
                self.timed_out = True
                self.error = (
                    f"Godot process '{self.operation}' exceeded the configured "
                    f"{self.timeout_seconds:g}-second timeout and was terminated."
                )
                await kill_process_tree(self._process)
            except asyncio.CancelledError:
                self.cancelled = True
                self.error = f"Godot process '{self.operation}' was cancelled."
                await kill_process_tree(self._process)
                self.exit_code = self._process.returncode
                self.status = "cancelled"
                self.finished = time.monotonic()
                raise

            try:
                await asyncio.wait_for(reader, 5)
            except asyncio.TimeoutError:
                reader.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reader

            self.exit_code = self._process.returncode
            if self.timed_out:
                self.status = "timed_out"
            elif self.cancelled:
                self.status = "cancelled"
            elif self.exit_code == 0:
                self.status = "completed"
            else:
                self.status = "failed"
                self.error = (
                    self.error
                    or f"Godot process exited with code {self.exit_code}."
                )
            self.finished = time.monotonic()
        finally:
            if not reader.done():
                reader.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reader

    async def _read_output(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        buffer = ""
        while True:
            chunk = await self._process.stdout.read(65536)
            if not chunk:
                break
            buffer += chunk.decode("utf-8", errors="replace")
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                await self._emit(line + "\n")
        if buffer:
            await self._emit(buffer)

    async def _emit(self, text: str) -> None:
        self.output.append(text)
        if self._on_output is None:
            return
        try:
            await self._on_output(text)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass


class ProcessManager:
    """Start and track Godot processes for the MCP server."""

    def __init__(self) -> None:
        self._handles: dict[str, ProcessHandle] = {}
        self._counter = 0

    async def start(
        self,
        command: Sequence[str],
        operation: str,
        *,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        on_output: OutputCallback | None = None,
    ) -> ProcessHandle:
        self._counter += 1
        handle = ProcessHandle(
            f"godot-{self._counter}",
            command,
            operation,
            timeout_seconds=get_timeout_seconds(),
            env=env,
            cwd=cwd,
            on_output=on_output,
        )
        self._handles[handle.process_id] = handle
        await handle.start()
        self._prune()
        return handle

    async def run(
        self,
        command: Sequence[str],
        operation: str,
        *,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        on_output: OutputCallback | None = None,
    ) -> ProcessHandle:
        handle = await self.start(
            command,
            operation,
            env=env,
            cwd=cwd,
            on_output=on_output,
        )
        return await handle.wait()

    def get(self, process_id: str) -> ProcessHandle | None:
        return self._handles.get(process_id)

    async def shutdown(self) -> None:
        running = [handle for handle in self._handles.values() if handle.is_running]
        if running:
            await asyncio.gather(
                *(handle.cancel() for handle in running),
                return_exceptions=True,
            )

    def _prune(self) -> None:
        finished = [
            handle
            for handle in self._handles.values()
            if handle.status not in ("pending", "running")
        ]
        for handle in finished[:-MAX_FINISHED_PROCESSES]:
            self._handles.pop(handle.process_id, None)
