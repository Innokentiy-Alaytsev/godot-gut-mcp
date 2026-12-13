# Godot GUT MCP

[English](README.en.md) | [Español](README.md)

An MCP server that lets AI assistants (Claude, Cursor, etc.) run your Godot
unit tests with [GUT](https://github.com/bitwes/Gut) and read the results in a
structured form. It is built for the loop "the AI writes code -> runs the tests
-> reads the failures -> fixes them".

## Requirements

- Python 3.10 or newer
- Godot 4.x
- [GUT 9.5.0+](https://github.com/bitwes/Gut) installed in your project
  (`res://addons/gut/`). Older GUT versions are still attempted, but runs
  return a `gut_version_warning` because their results may be incomplete or
  unparseable.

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
| `import_project_resources` | Imports pending or changed Godot assets on demand, optionally in the background |
| `run_all_tests` | Runs the full test suite and returns the compact result |
| `run_test_file` | Runs one test script |
| `get_failures` | Returns the failed tests of the last run, without rerunning them |
| `run_godot` | Runs Godot with an arbitrary argument list |
| `get_process_status` | Returns the state of a tracked process |
| `wait_for_process` | Waits for a background process to finish |
| `cancel_process` | Stops a tracked process and its child processes |

## Resource import

Godot must import non-native source assets into `res://.godot/imported/` before
the Resource Loader can load them. This server does **not** import
automatically, so test runs stay fast unless you explicitly ask for an import.
Import is manual and slow: its cost scales with the changed assets and can reach
minutes or more on large projects. All processes are killed after
`GODOT_MCP_TIMEOUT` (default 120 seconds), including background imports started
with `wait=false`. `GODOT_MCP_TIMEOUT` is configured in the MCP server
environment, not per call; if an import is killed by the timeout, ask the user to
raise it rather than retrying (a server restart is required).

Call `import_project_resources`, or set `import_resources=true` on
`run_all_tests`, `run_test_file`, or `run_godot`, only when an
importable asset was added or changed since the last import:

- images: `.png`, `.jpg`, `.jpeg`, `.webp`, `.svg`, `.tga`, `.bmp`, `.exr`,
  `.hdr`, `.dds`, `.ktx`
- audio: `.wav`, `.ogg`, `.mp3`
- fonts: `.ttf`, `.ttc`, `.otf`, `.otc`, `.woff`, `.woff2`, `.fnt`
- 3D models/scenes: `.glb`, `.gltf`, `.fbx`, `.obj`, `.dae`, `.blend`
- video: `.ogv`
- translations: `.csv`, `.po`

Do **not** import for `.gd` scripts, `.tscn`/`.scn` scenes, `.tres`/`.res`
resources, `.gdshader`/`.gdshaderinc` shaders, or `.json`/`.txt`/`.cfg` data.
Godot loads those directly; a `.tscn` or `.gd` file never needs import itself. A
new scene or script that references an importable asset still requires importing
that asset. Also import when `.godot/imported/` is missing. The same editor scan
refreshes Godot's global class cache, so it can also fix an unresolved newly
added `class_name` even though the `.gd` file itself is not imported.

`import_project_resources` runs `godot --headless --path <project> --import`, so
it imports only pending or changed assets. Prefer calling it once when several
runs need the same assets instead of enabling the per-run option repeatedly.

Set `wait=false` to start the import in the background. The tool returns
immediately with a `process_id`; use `get_process_status` to check it,
`wait_for_process` to wait for completion, or `cancel_process` to stop it. The
server serializes imports and test runs, so a background import blocks tests
until it finishes. Avoid starting `run_godot` during a background import: it is
not serialized and uses the same `.godot` cache.

Failure behavior: test tools continue after a non-zero import and report the
import under `import` with `status: "failed"`; `run_godot` and
`import_project_resources` return an error. Timeouts and cancellations stop the
run.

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

The timeout applies to every Godot process, including `import_project_resources`
and the optional import step requested by `import_resources=true`. When it
expires, the server terminates the process tree (on Windows with
`taskkill /T /F`; on POSIX with `SIGKILL` to the process group) and returns a
structured error with the process id, status, exit code, duration and timeout.

## Example response

```json
{
  "status": "failed",
  "error": null,
  "summary": { "passing": 1, "failing": 1, "risky": 0, "pending": 1, "all_passed": false },
  "tests": {
    "failed": [
      {
        "file": "res://test/test_example.gd",
        "test": "test_basic_sum",
        "message": "expected to equal [2]: two plus two must be four",
        "line": 4
      }
    ],
    "risky": [],
    "pending": [
      {
        "file": "res://test/test_example.gd",
        "test": "test_basic_sum_later",
        "message": "waiting for player"
      }
    ],
    "passed": { "res://test/test_example.gd": ["test_basic_sum_ok"] }
  }
}
```

`get_failures` always returns an object with a single `failures` key: a list of
failed tests, `[]` when every test passed, and `{"failures": null}` when there
are no results or the run itself errored — in that case use the run tool result,
which carries `error` and `errors`.

In `orphans`, `source` is the leaked node's script/name as GUT prints it; `test`
is only the scope that was running when GUT noticed the leak, so autoload leaks
can be filed under any test.

## License

MIT
