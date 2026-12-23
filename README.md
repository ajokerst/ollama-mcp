# ollama-mcp

ollama-mcp is an MCP server that lets Claude (desktop app) hand file work to a
model running in your local [Ollama](https://ollama.com). It is for people who
want large files read, summarised or drafted locally, so that only the short
result goes back to Claude.

## Requirements

- Docker Desktop (Windows or macOS) or Docker Engine (Linux).
- Ollama, running on the same computer, with at least one model.
- The Claude desktop app, or another MCP client that starts stdio servers.

## Install

1. Install Ollama and start it.
2. Pull the two default models:
   - `ollama pull qwen3:8b`
   - `ollama pull qwen2.5-coder:14b` (used for code and config files; see
     `CODE_MODEL` below if your computer cannot run it)
3. Install Docker and start it.
4. Download this repository (**Code**, **Download ZIP**, extract) or `git clone` it.
5. Open a terminal in that folder and run `docker build -t ollama-mcp .`
   (on Windows you can double-click `build.bat`).
6. Choose two folders:
   - a **projects folder** the server may read and create files in;
   - a **read-only folder** it may only read.
7. In the Claude app open Settings, Developer, **Edit Config**. This opens
   `claude_desktop_config.json`.
8. Open `claude_desktop_config.snippet.json` from this repository. Replace every
   placeholder with a full path:
   - `REPLACE_WITH_PROJECTS_FOLDER` (appears twice)
   - `REPLACE_WITH_READONLY_FOLDER` (appears twice)
   - `REPLACE_WITH_THIS_REPO_FOLDER` (appears once)

   On Windows write the paths with forward slashes, for example
   `C:/Users/you/projects`. On macOS or Linux, for example `/home/you/projects`.
   If you do not want a read-only folder, delete its `-v` line and remove
   `;REPLACE_WITH_READONLY_FOLDER=/workspace/reference` from `PATH_MAP`.
9. Copy the `"ollama"` entry into `"mcpServers"` in your config file (or the whole
   snippet if the file is empty) and save.
10. Quit the Claude app completely (on Windows: tray icon, Quit) and reopen it.
11. Ask Claude: "Call server_info from ollama." It should list your folders.

On Linux, the container runs as user id 1000. If it cannot create files, add
`"--user", "YOUR_UID:YOUR_GID",` after `"--rm",` in the config.

## Using it

Ask Claude in plain words, using paths as you see them on your computer, for example:

- "Use ollama to summarise C:/Users/you/projects/app.log in five bullets."
- "Use ollama to list what each file in C:/Users/you/projects/scripts does."
- "Have ollama draft C:/Users/you/projects/README-draft.md from the files in src."

If a job takes longer than about 40 seconds, Claude gets a job id and collects
the result with `get_result`.

## Tools

| Tool | What it does |
|---|---|
| `server_info` | Version, settings and the delegation guide |
| `list_models` | Installed Ollama models |
| `process_file` | Run a task on one file; large files are split |
| `process_files` | Run a task on each file matching a glob (`;` joins patterns, 40 files by default) |
| `write_file_from_model` | Create a new file from `source_paths` / `source_glob` |
| `ask` | Send a self-contained prompt |
| `get_result` | Collect a longer job |

## Settings

Add as `"-e", "NAME=value",` in the config.

| Name | Default | Meaning |
|---|---|---|
| `PATH_MAP` | none (`/workspace`) | `host folder=/container/path;...` for each mounted folder |
| `OLLAMA_URL` | `http://host.docker.internal:11434` | Ollama address |
| `DEFAULT_MODEL` | `qwen3:8b` (set in the Dockerfile) | General model |
| `CODE_MODEL` | `qwen2.5-coder:14b` | Model for code and config files; set empty to use the default model |
| `WRITE_MODEL` | empty | Model for `write_file_from_model` |
| `CODE_MERGE_MODEL` | empty | Model that merges notes on large code files |
| `NUM_CTX` | `16384` | Context size sent to Ollama |
| `CHUNK_CHARS` | `12000` | Chunk size for large files |
| `MAX_SOURCE_CHARS` | `40000` | Above this, sources are summarised one by one first |
| `MAX_FILE_BYTES` | `5242880` | Largest file read |
| `OLLAMA_CONCURRENCY` | `2` | Parallel requests |
| `KEEP_ALIVE` | `30m` | How long Ollama keeps the model loaded |
| `THINK` | `false` | Enable model reasoning (slower) |
| `TOOL_DEADLINE` | `40` | Seconds before a job id is returned |
| `REQUEST_TIMEOUT` | `1800` | Seconds per Ollama request |
| `RESULTS_DIR` | `/workspace/projects/ollama-results` | Where results are saved |
| `PROMPTS_DIR` | `prompts` next to `logic.py` | Prompt files |

To add a folder, add another `-v "HOST:/workspace/name"` line (append `:ro` for
read-only) and add `;HOST=/workspace/name` to `PATH_MAP`.

## What it can access, and what it writes

- It reads files only inside the folders in `PATH_MAP`. Links are resolved first,
  so a link that points outside is refused.
- Only Docker's mounts make a folder read-only; use `:ro`.
- `write_file_from_model` creates new files and never overwrites.
- Every result is saved as `ollama-results/<job id>.md` in the projects folder.
  These files can contain text from your files and the start of your prompts, and
  are never deleted automatically.
- File contents are sent to `OLLAMA_URL`. The short result goes to Claude.
- Do not mount folders that hold passwords or keys.
- Text in a file can steer a local model. Treat results as unverified drafts.

## Editing the code or prompts

With the repository mounted at `/app/src`, changes to `logic.py` apply on the next
tool call. If the new file has a syntax error, the old code keeps running and
results start with a warning. Restart the Claude app after editing
`prompts/claude_instructions.md`, or after adding a tool or changing its
parameters. Changes to `server.py` or `state.py` need `docker build` again.

Keep this repository **outside** the writable projects folder, so that nothing the
server creates can become part of its own code or prompts. If you do not plan to
edit, you can delete the `/app/src` line from the config.

## Known limitations

- Local models miss things and invent details.
- Very large sets of sources can exceed `NUM_CTX`, and Ollama then drops text
  without an error.
- Binary files are skipped; other encodings are read as UTF-8.
- One link pointing outside the allowed folders makes a matching glob fail as a whole.
- Running jobs are lost if the server stops; finished results stay on disk.

## Troubleshooting

- **Cannot reach Ollama:** run
  `docker run --rm curlimages/curl -s http://host.docker.internal:11434/api/tags`.
  On Linux add `--add-host=host.docker.internal:host-gateway`, and set
  `OLLAMA_HOST=0.0.0.0` for the Ollama service (then block port 11434 from your
  network).
- **"model not found":** pull it, or change `DEFAULT_MODEL` / `CODE_MODEL`.
- **"Path is outside the mounted folders":** check that the path is under a folder
  listed in `PATH_MAP` and that both placeholder copies match.
- **Tools do not appear:** check the config is valid JSON, that Docker is running,
  then quit and reopen Claude.

## Tests

`pip install -r requirements.txt pytest` then `python -m pytest -q tests`.

## License

MIT, see `LICENSE`.
