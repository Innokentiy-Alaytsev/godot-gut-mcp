# Godot GUT MCP

[English](README.en.md) | [Español](README.md)

An MCP server that lets AI assistants (Claude, Cursor, etc.) run your Godot
unit tests with [GUT](https://github.com/bitwes/Gut) and read the results in a
structured form. It is built for the loop "the AI writes code -> runs the tests
-> reads the failures -> fixes them".

## Requirements

- Python 3.10 or newer
- Godot 4.x
- [GUT 9.x](https://github.com/bitwes/Gut) installed in your project
  (`res://addons/gut/`)

## Installation

```bash
pip install godot-gut-mcp
```

## Claude Desktop configuration

Add this to your `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "godot-gut": {
      "command": "uv",
      "args": ["run", "--with", "godot-gut-mcp", "godot-gut-mcp"],
      "env": {
        "GODOT_PATH": "C:/path/to/godot.exe",
        "GODOT_PROJECT_PATH": "C:/path/to/your/project",
        "GODOT_MCP_TIMEOUT": "120"
      }
    }
  }
}
```

- `GODOT_PATH`: path to the Godot executable.
- `GODOT_PROJECT_PATH`: path to the project directory (the one containing
  `project.godot`).
- `GODOT_MCP_TIMEOUT`: optional process timeout in seconds. Default: `120`.

## Available tools

| Tool | What it does |
|---|---|
| `run_all_tests` | Runs the full test suite and returns a structured summary |
| `run_test_file` | Runs one test script |
| `get_failures` | Returns only failed tests, including the error message and line |
| `run_godot` | Runs Godot with an arbitrary argument list |
| `get_process_status` | Returns the state and recent output of a tracked process |
| `wait_for_process` | Waits for a background process to finish |
| `cancel_process` | Stops a tracked process and its child processes |

## Process control

Godot is started in a separate OS process with `asyncio.create_subprocess_exec`.
The MCP server keeps handling requests while tests are running, and it monitors
the child process until it exits, times out, or is cancelled.

`run_godot` accepts any Godot command-line arguments. The project path from
`GODOT_PROJECT_PATH` is added as `--path` unless the arguments already contain
one. Set `wait=false` to start a process in the background and use the process
tools above to monitor it. Use `--headless` and `--quit` for non-interactive
commands; otherwise Godot may keep running until the timeout expires.

### Progress

When the MCP client supports progress notifications, the server reports the
operation name, state, and the number of completed tests, for example:

```text
GUT test suite: running - 12 tests completed
```

GUT does not announce the total number of tests before running them, so the
server reports a count rather than a percentage.

### Timeout

The timeout applies to every Godot process, including the project import step.
When it expires, the server terminates the process tree (on Windows with
`taskkill /T /F`; on POSIX with `SIGKILL` to the process group) and returns a
structured error containing the operation name, timeout value, duration, and
captured output.

## Example response

```json
{
  "summary": { "passing": 1, "failing": 1, "all_passed": false },
  "tests": [
    {
      "test": "test_basic_sum",
      "status": "failed",
      "message": "expected to equal [2]: two plus two must be four",
      "line": 4
    }
  ]
}
```

## License

MIT
