# claude-code-mcp

An MCP server that gives Claude Desktop coding-agent tools on your own machine: files, git, commands, background jobs, processes and optional LLM sub-agents. Built in Python with the official MCP SDK (`FastMCP`). Developed for Windows.

## Installation

Requires Python 3.10+ and, for the git tools, Git.

```
git clone https://github.com/millerzhenya69-art/claude-code-mcp.git
cd claude-code-mcp
pip install -r requirements.txt
copy config.example.json config.json
```

Set `allowed_roots` in `config.json`, then add the server to `claude_desktop_config.json` and restart Claude Desktop:

```json
{
  "mcpServers": {
    "claude-code-mcp": {
      "command": "python",
      "args": ["C:\\path\\to\\claude-code-mcp\\server.py"]
    }
  }
}
```

**Create `config.json` before the first launch.** Without it, the server falls back to built-in defaults that allow access to your whole home directory.

## Configuration (`config.json`)

| Key | Purpose |
|---|---|
| `allowed_roots` | Directories where the server may read and write files. |
| `allowed_download_hosts` | Hosts permitted for `download_file` (redirects are checked too). |
| `projects` | `{"name": {"root": "...", "changelog": "CHANGELOG.md", "commands": {"test": "...", "lint": "..."}}}`; only `root` is required. |
| `default_project` | Used when no `project` or `directory` is given; may be `null`. |
| `command_timeout_ms` | Default timeout for `run_command`. |
| `max_call_seconds` | Cap on synchronous waiting in one call (default 50, maximum 55). |
| `max_read_bytes`, `max_download_bytes` | Size limits for reading and downloading. |
| `log_file`, `log_max_bytes`, `log_backups` | Action log location and rotation. By default `actions.log` next to the server. |
| `subagents` | LLM providers and limits, see below. |

Extra roots can be added with the `CLAUDE_MCP_ALLOWED_ROOTS` environment variable (separated by `;`). `CLAUDE_MCP_CONFIG` points to another config file.

## Security

This server lets a model act on your computer. Keep `allowed_roots` narrow.

- The resolved path is checked (after `..`, symlinks and junctions). NTFS streams are rejected.
- The server's own code, `config.json`, `requirements.txt`, the log and `claude_desktop_config.json` can only be changed with `allow_protected=true`. `secrets.json` is not accessible to file tools.
- `delete_path`, `kill_process` and `dump_process` require `confirm=true`, as do modifying HTTP requests to external hosts.
- Destructive commands in `run_command` and `job_start` require `danger=true`. This guards against mistakes; it is **not a sandbox** and will not detect obfuscated commands. A command can reach anything your user account can, including paths outside `allowed_roots`.
- File contents are not logged; tokens and passwords are masked.

## Tools (47)

**Files:** `list_allowed_roots`, `list_directory`, `read_file`, `read_many_files`, `write_file`, `edit_file`, `edit_many`, `create_directory`, `delete_path`, `move_path`, `copy_path`, `glob_files`, `search_files`, `find_file`, `outline_file`. Encoding, BOM and line endings are preserved; search respects `.gitignore`.

**Git:** `git_status`, `git_diff`, `git_show`, `git_log`, `git_add`, `git_commit`, `git_init`, `git_branch`.

**Commands and jobs:** `run_command`, `run_batch_redirected`, `job_start`, `job_status`, `job_output`, `job_list`, `job_stop`, `find_executable`.

**Projects:** `list_projects`, `project_tree`, `search_in_code`, `find_references`, `add_changelog_entry`, `read_changelog`, `detect_project`, `run_check`.

**System and network:** `list_processes`, `process_details`, `kill_process`, `dump_process`, `download_file`, `http_request`.

**Sub-agents:** `call_subagents`, `subagents_status`.

## Sub-agents (optional)

Sub-agents send tasks to Gemini or any OpenAI-compatible API. They are read-only. **The files you pass to them are uploaded to the provider.**

1. Copy the `subagents` section from `config.subagents.example.json` into `config.json` and set your models.
2. Copy `secrets.example.json` to `secrets.json` and put your keys there. `secrets.json` is in `.gitignore`.

## Structure

```
server.py   entry point
core/       configuration, path security, text I/O, command checks, jobs, LLM clients
tools/      MCP tool definitions
```

## License

MIT, see [LICENSE](LICENSE).
