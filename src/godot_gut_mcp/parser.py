import re

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_SCRIPT_HEADING_RE = re.compile(r"^(res://.+?\.gd)(?:\.[A-Za-z_]\w*)?$")
_TEST_LINE_RE = re.compile(r"^([*-])\s*(test_\w+)")
_FAILED_LINE_RE = re.compile(r"^\[Failed\]:\s*(.*)$")
_OTHER_LOG_RE = re.compile(r"^\[(?:Passed|Pending|Risky)\]")
_AT_LINE_RE = re.compile(r"at line:?\s*(-?\d+)")
_BLOCK_END_RE = re.compile(r"^(?:Totals|Terminated|-{3,}|={3,}|-{2,}.*-{2,})$")


def _strip_ansi(text: str) -> str:
    """Remove the color codes GUT prints."""
    return _ANSI_RE.sub("", text)


def _parse_failure_block(lines: list[str], start: int) -> tuple[str | None, int | None, int]:
    """Collect the [Failed] text and line number after a test line."""
    messages: list[str] = []
    line_number: int | None = None
    i = start

    while i < len(lines):
        stripped = lines[i].strip()

        # A new test or script ends the current test block.
        if _SCRIPT_HEADING_RE.match(stripped) or _TEST_LINE_RE.match(stripped):
            break

        failed = _FAILED_LINE_RE.match(stripped)
        if failed:
            block: list[str] = []
            first = failed.group(1).strip()
            if first:
                block.append(first)
            i += 1

            while i < len(lines):
                detail = lines[i].strip()
                if _SCRIPT_HEADING_RE.match(detail) or _TEST_LINE_RE.match(detail):
                    break
                if (
                    _FAILED_LINE_RE.match(detail)
                    or _OTHER_LOG_RE.match(detail)
                    or _BLOCK_END_RE.match(detail)
                ):
                    break
                at_line = _AT_LINE_RE.search(detail)
                if at_line:
                    line_number = int(at_line.group(1))
                    i += 1
                    break
                if detail:
                    block.append(detail)
                i += 1

            if block:
                messages.append("\n".join(block))
            continue

        at_line = _AT_LINE_RE.search(stripped)
        if at_line and line_number is None:
            line_number = int(at_line.group(1))
        i += 1

    return ("\n".join(messages) or None), line_number, i


def parse_gut_output(raw: str) -> dict:
    """Convert raw GUT output into a structured result."""
    clean = _strip_ansi(raw)
    lines = clean.splitlines()

    result = {
        "summary": {},
        "tests": [],
        "raw_tail": raw[-2000:],
    }

    def find_number(label):
        match = re.search(rf"{label}\s+(\d+)", clean)
        return int(match.group(1)) if match else 0

    failing = find_number("Failing Tests")
    result["summary"] = {
        "passing": find_number("Passing Tests"),
        "failing": failing,
        "risky": find_number("Risky Tests"),
        "pending": find_number("Pending"),
        "all_passed": failing == 0,
    }

    entries: dict[tuple[str | None, str], dict] = {}
    current_file: str | None = None
    i = 0

    while i < len(lines):
        stripped = lines[i].strip()

        # GUT prints a script path on its own line before its tests.  Do not
        # treat engine stack traces ("res://addons/gut/gut_cmdln.gd:12") as
        # script headings.
        heading = _SCRIPT_HEADING_RE.match(stripped)
        if heading and not stripped.startswith("res://addons/gut/"):
            current_file = heading.group(1)
            i += 1
            continue

        test_match = _TEST_LINE_RE.match(stripped)
        if not test_match:
            i += 1
            continue

        marker, name = test_match.groups()
        message, line_number, next_index = _parse_failure_block(lines, i + 1)

        key = (current_file, name)
        entry = entries.get(key)
        if entry is None:
            entry = {
                "file": current_file,
                "test": name,
                "status": "passed",
            }
            entries[key] = entry

        if message is not None:
            entry["message"] = message
            entry["line"] = line_number
            entry["status"] = "failed"
        elif marker == "-":
            # The summary prints "-" for every non-passing test.
            entry["status"] = "failed"

        i = next_index

    result["tests"] = list(entries.values())
    return result
