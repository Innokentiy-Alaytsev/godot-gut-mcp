"""Parse the JUnit XML results written by GUT and own the temporary file."""

import atexit
import ctypes
import os
import re
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from ctypes import wintypes
from pathlib import Path
from typing import Any

_DELETE_ON_CLOSE = 0x04000000
_FILE_SHARE_READ_WRITE_DELETE = 0x00000001 | 0x00000002 | 0x00000004
_GENERIC_READ = 0x80000000
_DELETE = 0x00010000
_OPEN_EXISTING = 3
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_STATUS = {
    "pass": "passed",
    "fail": "failed",
    "no asserts": "risky",
    "risky": "risky",
    "skipped": "pending",
    "pending": "pending",
}
INVALID_RESULTS = "GUT did not produce valid JUnit XML results."
_MIN_GUT_VERSION = (9, 5, 0)
_VERSION_LOG_RE = re.compile(r"GUT version:\s*(\d+)\.(\d+)\.(\d+)")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_HOOK_FAILED_RE = re.compile(
    r"(\d+) assert\(s\) in before_all/after_all methods failed"
)
_ORPHAN_COUNT_RE = re.compile(r"^\s*=?\s*(\d+)\s+Orphans?$")
_ORPHAN_NODE_RE = re.compile(r"^\*\s\[")
_ORPHAN_GROUP_RE = re.compile(r"^-\s+(.+)$")
_ORPHAN_SOURCE_RE = re.compile(r"\(\s*([^()]+?\.gd)(?:/([^()]*))?\s*\)")
_ORPHAN_RULE_RE = re.compile(r"^=+$")
_ORPHAN_END_RE = re.compile(r"^(?:Totals|Run Summary)\b|^\[ERROR\]:")
_REPORT_SCRIPT_RE = re.compile(r"^res://.+\.gd$")
_LOG_ERROR_RE = re.compile(
    r"\[(ERROR|Failed|Risky|Pending)\]:\s*(\S.*)$", re.MULTILINE
)
_FAILURE_LINE_RE = re.compile(r"\s+at line:?\s*(\d+)\s*$")


def gut_version_warning(output: str) -> str | None:
    """Return a warning when the run used a GUT older than the minimum version."""
    match = _VERSION_LOG_RE.search(output or "")
    if not match:
        return None
    version = tuple(int(part) for part in match.groups())
    if version >= _MIN_GUT_VERSION:
        return None
    reported = ".".join(str(part) for part in version)
    required = ".".join(str(part) for part in _MIN_GUT_VERSION)
    return (
        f"GUT {reported} is older than the supported {required}; "
        "results may be incomplete or unparseable, for example failure "
        "messages containing '<' or '&'."
    )


class ResultsFile:
    """Temp file GUT writes its JUnit XML results to."""

    def __init__(self) -> None:
        self.path: str | None = None
        self._text: str | None = None
        self._handle: int | None = None
        self._created: float | None = None
        self.error: str | None = None
        atexit.register(self.close)

    def reset(self) -> None:
        """Replace the previous results with a new empty file."""
        self.close()
        fd, self.path = tempfile.mkstemp(prefix="godot-gut-", suffix=".xml")
        os.close(fd)
        self._created = time.time() - 1

    def adopt(self) -> None:
        """Take ownership of the file GUT just wrote."""
        if self._text is not None:
            return
        self.error = None
        path = self._results_path()
        if path is None:
            return

        try:
            with open(path, encoding="utf-8", errors="replace") as results:
                self._text = results.read()
        except OSError as exc:
            self.error = f"Could not read GUT results: {exc}"
            return

        if sys.platform == "win32":
            self._handle = self._open_with_delete_on_close(path)
        else:
            try:
                os.unlink(path)
            except OSError:
                pass

    def _results_path(self) -> str | None:
        """Resolve GUT's timestamped file when it ignored the requested name."""
        if self.path is None:
            return None

        try:
            if os.path.getsize(self.path) > 0:
                return self.path
        except OSError:
            pass

        path = Path(self.path)
        try:
            matches = [
                candidate
                for candidate in path.parent.glob(f"{path.stem}_*.xml")
                if candidate.stat().st_mtime >= (self._created or 0)
            ]
            matches.sort(key=lambda candidate: candidate.stat().st_mtime, reverse=True)
        except OSError:
            return self.path
        if not matches:
            return self.path

        try:
            os.unlink(self.path)
        except OSError:
            pass
        self.path = str(matches[0])
        return self.path

    def _open_with_delete_on_close(self, path: str) -> int | None:
        create_file = ctypes.windll.kernel32.CreateFileW
        create_file.restype = wintypes.HANDLE
        create_file.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        )
        try:
            handle = create_file(
                path,
                _GENERIC_READ | _DELETE,
                _FILE_SHARE_READ_WRITE_DELETE,
                None,
                _OPEN_EXISTING,
                _DELETE_ON_CLOSE,
                None,
            )
        except OSError:
            return None
        return None if handle in (None, -1, _INVALID_HANDLE) else handle

    def read(self) -> str:
        """Return the results XML, or an empty string when there is none."""
        return self._text or ""

    def close(self) -> None:
        if self._handle is not None:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(self._handle))
            self._handle = None
        if self.path:
            try:
                os.unlink(self.path)
            except OSError:
                pass
        self.path = None
        self._text = None
        self._created = None
        self.error = None


def _summary(
    passing: int = 0,
    failing: int = 0,
    risky: int = 0,
    pending: int = 0,
    *,
    all_passed: bool = True,
) -> dict:
    return {
        "passing": passing,
        "failing": failing,
        "risky": risky,
        "pending": pending,
        "all_passed": all_passed,
    }


def _int_attr(element: ET.Element, name: str) -> int:
    try:
        return int(element.get(name) or 0)
    except ValueError:
        return 0


def _invalid_results() -> dict:
    return {
        "summary": _summary(all_passed=False),
        "tests": [],
        "results_valid": False,
        "results_error": INVALID_RESULTS,
    }


def parse_gut_output(output: str) -> dict:
    """Extract hook failures, orphans and GUT [ERROR] lines from stdout."""
    clean = _ANSI_RE.sub("", output or "")
    hook_failures = sum(int(amount) for amount in _HOOK_FAILED_RE.findall(clean))

    errors = [
        message
        for label, message in _LOG_ERROR_RE.findall(clean)
        if label == "ERROR"
    ]
    orphans = _parse_orphan_block(clean)
    return {
        "hook_failures": hook_failures,
        "orphans": orphans,
        "orphan_count": _orphan_banner(clean),
        "errors": errors,
    }


def _orphan_banner(text: str) -> int | None:
    for line in text.splitlines():
        match = _ORPHAN_COUNT_RE.match(line)
        if match:
            return int(match.group(1))
    return None


def _parse_orphan_block(text: str) -> list[dict[str, Any]]:
    """Parse GUT's detailed orphan dump."""
    orphans: list[dict[str, Any]] = []
    started = False
    test = ""
    group_level: int | None = None
    for raw in text.splitlines():
        if not started:
            match = _ORPHAN_COUNT_RE.match(raw)
            if match:
                started = True
            continue
        line = raw.strip()
        if not line:
            # A blank line after the nodes ends the block.
            if orphans:
                break
            continue
        if _ORPHAN_RULE_RE.match(line):
            continue
        if _ORPHAN_END_RE.match(line):
            break
        level = len(raw) - len(raw.lstrip())
        if _ORPHAN_NODE_RE.match(line):
            source = _ORPHAN_SOURCE_RE.search(line)
            text_name = line.removeprefix("*").strip()
            if source:
                text_name = source.group(1).rsplit("/", 1)[-1]
                if source.group(2):
                    text_name += f"/{source.group(2)}"
            orphans.append({"test": test, "source": text_name})
            continue
        heading_match = _REPORT_SCRIPT_RE.match(line)
        group_match = _ORPHAN_GROUP_RE.match(line)
        if heading_match and group_level is not None and level > group_level:
            # A script heading inside a group was printed by GUT as a bare
            # line; it is not one of the dump's own headings.
            continue
        if group_match:
            if group_level is None or level < group_level:
                group_level = level
            test = group_match.group(1)
            continue
        if heading_match:
            group_level = None
            test = ""
    return orphans


def _split_failure(text: str) -> tuple[str, int | None]:
    """Split GUT's "message\\n    at line N" into the message and the line."""
    match = _FAILURE_LINE_RE.search(text)
    if not match:
        return text.strip(), None
    message = text[: match.start()].rstrip(" :\t")
    return message, int(match.group(1))


def parse_gut_xml(xml: str | None) -> dict:
    """Convert GUT's JUnit XML results into a structured result."""
    try:
        root = ET.fromstring(xml)
    except (TypeError, ET.ParseError):
        return _invalid_results()
    if root.tag != "testsuites":
        return _invalid_results()

    tests = []
    suites_with_failed_tests: set[int] = set()
    for suite in root.iter("testsuite"):
        for case in suite.iter("testcase"):
            failure = case.find("failure")
            skipped = case.find("skipped")
            status = _STATUS.get(case.get("status") or "", "risky")
            if failure is not None:
                status = "failed"
            elif skipped is not None:
                status = "pending"

            file = case.get("classname")
            if file and not file.startswith("res://"):
                file = f"res://{file}"

            entry = {"file": file, "test": case.get("name"), "status": status}
            assertions = _int_attr(case, "assertions")
            if assertions:
                entry["assertions"] = assertions
            if failure is not None:
                message, line = _split_failure((failure.text or "").strip())
                if message:
                    entry["message"] = message
                if line is not None:
                    entry["line"] = line
                suites_with_failed_tests.add(id(suite))
            elif skipped is not None:
                message, _line = _split_failure((skipped.text or "").strip())
                if message:
                    entry["message"] = message
            tests.append(entry)

    counts = {"passed": 0, "failed": 0, "risky": 0, "pending": 0}
    for test in tests:
        counts[test["status"]] = counts.get(test["status"], 0) + 1

    # testsuite/@failures counts failing assertions, so it is only compared with
    # testcases in the one safe case: a failing suite with no <failure> testcase.
    suite_only_failures = sum(
        _int_attr(suite, "failures")
        for suite in root.iter("testsuite")
        if _int_attr(suite, "failures") and id(suite) not in suites_with_failed_tests
    )
    missing_test_failures = max(0, _int_attr(root, "failures") - counts["failed"])
    unreported_failures = max(missing_test_failures, suite_only_failures)

    summary = _summary(
        passing=counts["passed"],
        failing=counts["failed"],
        risky=counts["risky"],
        pending=counts["pending"],
        all_passed=counts["failed"] == 0 and unreported_failures == 0,
    )
    result = {
        "summary": summary,
        "tests": tests,
        "results_valid": True,
        "unreported_failures": unreported_failures,
    }
    if suite_only_failures:
        result["suite_failures"] = suite_only_failures
    if any(case.find("skipped") is not None for case in root.iter("testcase")):
        result["has_pending"] = True
    return result
