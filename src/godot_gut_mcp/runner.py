"""Command construction and process control for Godot/GUT."""

import os
from pathlib import Path
from typing import Sequence

from .process import OutputCallback, ProcessHandle, ProcessManager


class GutRunner:
    """Build Godot command lines and run them through the process manager."""

    def __init__(self, manager: ProcessManager | None = None) -> None:
        self.godot = os.environ.get("GODOT_PATH", "godot")
        self.project = os.environ.get("GODOT_PROJECT_PATH", ".")
        self.env = {**os.environ, "GODOT_DISABLE_LEAK_CHECKS": "1"}
        self.manager = manager or ProcessManager()

    def build_import_command(self) -> list[str]:
        """Build the command that imports pending or changed project assets."""
        return [
            self.godot,
            "--headless",
            "--path",
            self.project,
            "--import",
        ]

    async def start_import(
        self, on_output: OutputCallback | None = None
    ) -> ProcessHandle:
        """Start a project import without waiting for it to finish."""
        return await self.manager.start(
            self.build_import_command(),
            operation="Godot project import",
            env=self.env,
            cwd=self.project,
            on_output=on_output,
        )

    async def import_resources(
        self, on_output: OutputCallback | None = None
    ) -> ProcessHandle:
        """Import pending or changed project assets and wait for completion.

        ``--import`` starts the Godot editor headlessly, imports only the
        source assets that need it (for example images, audio, fonts and 3D
        models), and quits. Scripts and native resources are not imported.
        """
        handle = await self.start_import(on_output=on_output)
        return await handle.wait()

    def build_test_command(
        self,
        gdir: str | None = None,
        gtest: str | None = None,
        include_subdirs: bool = False,
        junit_xml_file: str | None = None,
    ) -> list[str]:
        command = [
            self.godot,
            "--headless",
            "--display-driver",
            "headless",
            "--audio-driver",
            "Dummy",
            "--path",
            self.project,
            "-s",
            "res://addons/gut/gut_cmdln.gd",
            "-gexit",
        ]
        if gdir:
            command.append(f"-gdir={gdir}")
            if include_subdirs:
                command.append("-ginclude_subdirs")
        if gtest:
            command.append(f"-gtest={gtest}")
        if junit_xml_file:
            command.append(f"-gjunit_xml_file={Path(junit_xml_file).as_posix()}")
        return command

    async def run_tests(
        self,
        gdir: str | None = None,
        gtest: str | None = None,
        include_subdirs: bool = False,
        junit_xml_file: str | None = None,
        on_output: OutputCallback | None = None,
        operation: str | None = None,
    ) -> ProcessHandle:
        return await self.manager.run(
            self.build_test_command(
                gdir=gdir,
                gtest=gtest,
                include_subdirs=include_subdirs,
                junit_xml_file=junit_xml_file,
            ),
            operation=operation or "GUT test suite",
            env=self.env,
            cwd=self.project,
            on_output=on_output,
        )

    def build_command(self, args: Sequence[str]) -> list[str]:
        """Build a Godot command, adding the project path unless present."""
        arguments = list(args)
        if not any(
            argument == "--path" or argument.startswith("--path=")
            for argument in arguments
        ):
            arguments = ["--path", self.project, *arguments]
        return [self.godot, *arguments]

    async def run_args(
        self,
        args: Sequence[str],
        operation: str,
        on_output: OutputCallback | None = None,
    ) -> ProcessHandle:
        return await self.manager.run(
            self.build_command(args),
            operation=operation,
            env=self.env,
            cwd=self.project,
            on_output=on_output,
        )

    async def start_args(
        self,
        args: Sequence[str],
        operation: str,
        on_output: OutputCallback | None = None,
    ) -> ProcessHandle:
        return await self.manager.start(
            self.build_command(args),
            operation=operation,
            env=self.env,
            cwd=self.project,
            on_output=on_output,
        )
