"""ollama-mcp v2: an MCP server that lets Claude hand work to a local Ollama model.

Big inputs (files) are read *inside this container* and sent to Ollama directly,
so only the short result travels back to Claude. That is where tokens are saved.

The Claude device bridge drops any tool call that runs past ~60s, so every
working tool waits at most TOOL_DEADLINE seconds, then hands back a job id.
Claude collects the result with get_result. Every finished result is also
saved to RESULTS_DIR, so nothing is lost if the connection drops.
"""
import asyncio
import datetime as dt
import glob
import json
import logging
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass, field

import httpx

import state  # lives outside the reloadable code: jobs survive hot reloads

VERSION = "2.7"

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="[ollama-mcp] %(message)s")
log = logging.getLogger("ollama-mcp")

# ---------- settings ----------
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://host.docker.internal:11434").rstrip("/")
DEFAULT_MODEL = os.environ.get("DEFAULT_MODEL", "").strip()
WRITE_MODEL = os.environ.get("WRITE_MODEL", "").strip()  # optional bigger model for writing
CODE_MERGE_MODEL = os.environ.get("CODE_MERGE_MODEL", "").strip()  # optional, e.g. qwen2.5-coder:14b
# Code/config files: small general models miss subtle distinctions (e.g. expose vs ports),
# so these default to a coder model. Set CODE_MODEL="" to use the default model.
CODE_MODEL = os.environ.get("CODE_MODEL", "qwen2.5-coder:14b").strip()
NUM_CTX = int(os.environ.get("NUM_CTX", "16384"))
CHUNK_CHARS = int(os.environ.get("CHUNK_CHARS", "12000"))
CONCURRENCY = max(1, int(os.environ.get("OLLAMA_CONCURRENCY", "2")))
MAX_FILE_BYTES = int(os.environ.get("MAX_FILE_BYTES", str(5 * 1024 * 1024)))
MAX_SOURCE_CHARS = int(os.environ.get("MAX_SOURCE_CHARS", "40000"))
TIMEOUT = float(os.environ.get("REQUEST_TIMEOUT", "1800"))
KEEP_ALIVE = os.environ.get("KEEP_ALIVE", "30m")
THINK = os.environ.get("THINK", "false").lower() in ("1", "true", "yes")
DEADLINE = float(os.environ.get("TOOL_DEADLINE", "40"))


def parse_path_map(value: str) -> list[tuple[str, str]]:
    """"HOST_FOLDER=/container/path;..." -> pairs, longest host folder first so that a
    nested mapping wins over its parent. Host folders may be Windows or POSIX."""
    pairs = []
    for pair in value.split(";"):
        if "=" not in pair:
            continue
        host, cont = (s.strip() for s in pair.split("=", 1))
        if not host.startswith("/"):  # Windows: normalize to backslashes
            host = host.replace("/", "\\")
        host, cont = host.rstrip("/\\"), cont.rstrip("/")
        if not host or not cont.startswith("/"):
            log.warning("ignoring PATH_MAP entry %r", pair)
            continue
        pairs.append((host, cont))
    return sorted(pairs, key=lambda p: len(p[0]), reverse=True)


# Lets Claude pass the paths it sees on the host.
PATH_MAP = parse_path_map(os.environ.get("PATH_MAP", ""))
ROOTS = [c for _, c in PATH_MAP] or ["/workspace"]
RESULTS_DIR = os.environ.get("RESULTS_DIR", "/workspace/projects/ollama-results")
PROMPTS_DIR = os.environ.get(
    "PROMPTS_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts"))
CODE_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".cs", ".rb",
            ".php", ".sh", ".ps1", ".c", ".cpp", ".h", ".kt", ".swift"}
CONFIG_EXT = {".yml", ".yaml", ".json", ".toml", ".ini", ".cfg", ".conf", ".env", ".xml"}


def auto_model(model: str | None, paths: list[str]) -> str | None:
    """Explicit model wins; otherwise code/config inputs get CODE_MODEL."""
    if model:
        return model
    if CODE_MODEL and paths and all(
            os.path.splitext(p)[1].lower() in CODE_EXT | CONFIG_EXT
            or os.path.basename(p).lower() in ("dockerfile", "makefile") for p in paths):
        return CODE_MODEL
    return None


def load_prompt(name: str, fallback: str) -> str:
    try:
        with open(os.path.join(PROMPTS_DIR, name), encoding="utf-8") as fh:
            return fh.read().strip() or fallback
    except OSError:
        return fallback


def claude_instructions() -> str:
    return load_prompt(
        "claude_instructions.md",
        "Use these tools to hand bounded work (summarizing large files, bulk per-file "
        "extraction, first drafts) to a local model to save tokens. Treat results as "
        "unverified drafts and spot-check anything important.")


def worker_system() -> str:
    return load_prompt(
        "worker_system.md",
        "You are a precise assistant processing a document for another AI. "
        "Follow the task exactly. Be concise; no preamble. Never invent facts.")


# ---------- paths ----------
def to_container_path(p: str) -> str:
    """Translate a host path (or container path) to a path inside the container."""
    raw = p.strip().strip('"')
    win = raw.replace("/", "\\")
    for hprefix, cprefix in PATH_MAP:
        key = hprefix.replace("/", "\\").lower()
        if win.lower() == key or win.lower().startswith(key + "\\"):
            rest = win[len(key):].lstrip("\\").replace("\\", "/")
            return f"{cprefix}/{rest}" if rest else cprefix
    return raw.replace("\\", "/")


def to_display_path(p: str) -> str:
    """Map a container path back to the host path the user knows."""
    for hprefix, cprefix in sorted(PATH_MAP, key=lambda x: len(x[1]), reverse=True):
        if p == cprefix or p.startswith(cprefix + "/"):
            rest = p[len(cprefix):]
            return hprefix + (rest if hprefix.startswith("/") else rest.replace("/", "\\"))
    return p


def check_allowed(path: str) -> str:
    real = os.path.realpath(path)
    if not any(real == r or real.startswith(r + "/") for r in map(os.path.realpath, ROOTS)):
        allowed = ", ".join(w for w, _ in PATH_MAP) or ", ".join(ROOTS)
        raise ValueError(f"Path is outside the mounted folders ({allowed}): {path}")
    return real


def read_text(path: str) -> str:
    real = check_allowed(to_container_path(path))
    if not os.path.isfile(real):
        raise FileNotFoundError(f"Not a file: {path}")
    size = os.path.getsize(real)
    if size > MAX_FILE_BYTES:
        raise ValueError(f"File is {size:,} bytes; limit is {MAX_FILE_BYTES:,} (MAX_FILE_BYTES).")
    with open(real, "rb") as fh:
        data = fh.read()
    if b"\x00" in data[:8192]:
        raise ValueError(f"Looks like a binary file, skipped: {path}")
    return data.decode("utf-8", errors="replace")


def check_pattern(cpat: str) -> None:
    """Refuse a glob that would start searching outside the allowed folders."""
    if ".." in cpat.split("/"):
        raise ValueError(f"'..' is not allowed in a pattern: {cpat}")
    magic = re.search(r"[*?\[]", cpat)
    base = cpat if not magic else (cpat[:magic.start()].rsplit("/", 1)[0] or "/")
    check_allowed(base)


def expand(paths: list[str] | None, pattern: str | None) -> list[str]:
    """Container paths for an explicit list and/or glob pattern(s), deduplicated, sorted.
    Several patterns can be given separated by ';'."""
    out: list[str] = [to_container_path(p) for p in (paths or [])]
    for pat in (pattern or "").split(";"):
        if pat.strip():
            cpat = to_container_path(pat)
            check_pattern(cpat)
            out += [p for p in glob.glob(cpat, recursive=True) if os.path.isfile(p)]
    seen, result = set(), []
    for p in sorted(out):
        if p not in seen:
            seen.add(p)
            check_allowed(p)
            result.append(p)
    return result


def chunk_lines(text: str, size: int) -> list[tuple[int, int, str]]:
    """Split into chunks of whole lines. Returns (first_line, last_line, numbered_text),
    every line prefixed with its real (1-based) line number."""
    chunks, cur, cur_len, first, last = [], [], 0, 1, 0
    width = max(1, size - 8)  # room for the number prefix
    for i, line in enumerate(text.splitlines(), 1):
        # A very long line (minified file, one-line log) is cut into pieces; otherwise
        # one oversized chunk is silently truncated by the model's context window.
        for k in range(0, len(line) or 1, width):
            numbered = f"{i:>5}| {line[k:k + width]}"
            if cur and cur_len + len(numbered) + 1 > size:
                chunks.append((first, last, "\n".join(cur)))
                cur, cur_len = [], 0
            if not cur:
                first = i
            cur.append(numbered)
            cur_len += len(numbered) + 1
            last = i
    if cur or not chunks:
        chunks.append((first, last, "\n".join(cur)))
    return chunks


OUTLINE_RE = re.compile(
    r"^\s*(?:@[\w.]+\s*\(.*|(?:async\s+)?def\s+\w+|class\s+\w+|function\s+\w+|"
    r"(?:export\s+)?(?:const|let)\s+\w+\s*=\s*(?:async\s*)?\(|func\s+\w+|#{1,3}\s+\S.*|"
    r"(?:public|private|protected)\s+[\w<>\[\]]+\s+\w+\s*\()")


def outline(text: str, label: str, limit: int = 250) -> str:
    """Cheap structural map (no model): defs, classes, route decorators, headings."""
    if os.path.splitext(label)[1].lower() not in CODE_EXT | {".md"}:
        return ""
    rows = [f"{i:>5}| {line.strip()[:120]}"
            for i, line in enumerate(text.splitlines(), 1) if OUTLINE_RE.match(line)]
    if len(rows) > limit:
        step = len(rows) / limit
        rows = [rows[int(k * step)] for k in range(limit)]
    return "\n".join(rows)


# ---------- ollama ----------
async def _tags() -> list[dict]:
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(f"{OLLAMA_URL}/api/tags")
        r.raise_for_status()
        return r.json().get("models", [])


async def resolve_model(model: str | None, fallback: str = "") -> str:
    if model:
        return model
    if fallback:
        return fallback
    if DEFAULT_MODEL:
        return DEFAULT_MODEL
    names = [m["name"] for m in await _tags()]
    if not names:
        raise RuntimeError("Ollama has no models installed. Run `ollama pull <model>` first.")
    return names[0]


async def chat(prompt: str, model: str, system: str | None = None,
               temperature: float = 0.2, json_mode: bool = False) -> str:
    messages = ([{"role": "system", "content": system}] if system else []) + [
        {"role": "user", "content": prompt}]
    body = {
        "model": model,
        "messages": messages,
        "stream": False,
        "keep_alive": KEEP_ALIVE,
        "options": {"temperature": temperature, "num_ctx": NUM_CTX},
    }
    if json_mode:
        body["format"] = "json"
    if not THINK:
        body["think"] = False  # reasoning models (qwen3, deepseek-r1) answer much faster
    async with state.slots(CONCURRENCY):
        log.info("chat model=%s prompt_chars=%d", model, len(prompt))
        async with httpx.AsyncClient(timeout=TIMEOUT) as c:
            r = await c.post(f"{OLLAMA_URL}/api/chat", json=body)
    if r.status_code >= 400:
        raise RuntimeError(f"Ollama error {r.status_code}: {r.text[:500]}")
    content = (r.json().get("message") or {}).get("content", "")
    return re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()


# ---------- jobs ----------
@dataclass
class Job:
    id: str
    tool: str
    label: str
    model: str = ""
    status: str = "running"
    progress: str = "starting"
    result: str = ""
    error: str = ""
    saved_to: str = ""
    started: float = field(default_factory=time.time)
    task: asyncio.Task | None = None


JOBS: dict = state.JOBS


def save_result(job: Job) -> None:
    try:
        os.makedirs(RESULTS_DIR, exist_ok=True)
        path = os.path.join(RESULTS_DIR, f"{job.id}.md")
        stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        body = job.result if job.status == "done" else f"ERROR: {job.error}"
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(f"<!-- job {job.id} | {job.tool} | {job.label} | model {job.model} | "
                     f"{job.status} | {stamp} | {time.time() - job.started:.0f}s -->\n\n{body}\n")
        job.saved_to = to_display_path(path)
    except OSError as e:
        log.warning("could not save result for %s: %s", job.id, e)


def job_view(job: Job) -> str:
    view = {"job_id": job.id, "status": job.status, "tool": job.tool,
            "elapsed_s": round(time.time() - job.started)}
    if job.status == "running":
        view["progress"] = job.progress
        view["next"] = f"Call get_result with job_id='{job.id}'. Do not re-run the original call."
    elif job.status == "done":
        view["model"] = job.model
        view["result"] = job.result
    else:
        view["error"] = job.error
    if job.saved_to:
        view["saved_to"] = job.saved_to
    return json.dumps(view, ensure_ascii=False, indent=1)


async def start_job(tool: str, label: str, work) -> str:
    """Run `work(job)` in the background; return the result if it finishes within
    DEADLINE, otherwise a job id to collect later with get_result."""
    job = Job(id=uuid.uuid4().hex[:8], tool=tool, label=label)
    JOBS[job.id] = job

    async def runner():
        try:
            job.result = await work(job)
            job.status = "done"
        except Exception as e:  # report, don't crash the server
            job.status, job.error = "error", f"{type(e).__name__}: {e}"
        save_result(job)
        log.info("job %s %s in %.0fs", job.id, job.status, time.time() - job.started)

    job.task = asyncio.create_task(runner())
    await asyncio.wait({job.task}, timeout=DEADLINE)
    return job_view(job)


async def run_task_on_text(job: Job, text: str, task: str, model: str, label: str,
                           merge_model: str | None = None) -> str:
    total_lines = len(text.splitlines())
    parts = chunk_lines(text, CHUNK_CHARS)
    rules = ("Lines are prefixed with their real line number ('  123| code'). When you cite "
             "a line, use that number exactly.")
    if len(parts) == 1:
        if re.search(r"line\s*(number|no\b|#|ref)|\bcite|which line", task, re.I):
            # numbers only when the task wants line references
            return await chat(f"TASK:\n{task}\n\n{rules}\n\nDOCUMENT {label} "
                              f"(lines 1-{total_lines}):\n<<<\n{parts[0][2]}\n>>>",
                              model, worker_system())
        # Plain text: line-number prefixes confuse small models on short files.
        return await chat(f"TASK:\n{task}\n\nDOCUMENT {label}:\n<<<\n{text}\n>>>",
                          model, worker_system())
    done = 0

    async def one(i: int, first: int, last: int, body: str) -> str:
        nonlocal done
        out = await chat(
            f"TASK (to be applied later to the whole file):\n{task}\n\n"
            f"You see part {i} of {len(parts)} of {label}: lines {first}-{last} of {total_lines}. "
            f"{rules}\nWrite compact notes on what THIS part contains that is relevant to the "
            f"task: key functions/sections, what they do, and their line numbers. Max 12 lines."
            f"\n<<<\n{body}\n>>>", model, worker_system())
        done += 1
        job.progress = f"{label}: chunk {done}/{len(parts)} done"
        return f"[part {i}/{len(parts)}, lines {first}-{last}]\n{out}"

    job.progress = f"{label}: 0/{len(parts)} chunks"
    notes = await asyncio.gather(*(one(i, f, l, t) for i, (f, l, t) in enumerate(parts, 1)))
    job.progress = f"{label}: merging {len(parts)} chunk notes"
    ol = outline(text, label)
    return await chat(
        f"TASK:\n{task}\n\nYou are answering for the WHOLE file {label} ({total_lines} lines). "
        f"Below are notes from all {len(parts)} parts, in order"
        + (", plus a structural outline with exact line numbers" if ol else "") + ".\n"
        "Rules: cover the whole file in proportion to its content; do NOT focus on the first "
        "part; the most important logic is often in later parts. Use only line numbers that "
        "appear in the notes or outline.\n\n"
        + (f"OUTLINE:\n<<<\n{ol}\n>>>\n\n" if ol else "")
        + "PART NOTES:\n<<<\n" + "\n\n".join(notes) + "\n>>>",
        merge_model or model, worker_system())


def _tidy_cell(cell: str) -> str:
    """Turn JSON-ish cell values like ["a", "b"] or "a", "b" into plain a, b."""
    c = cell.strip()
    if c.startswith("[") and c.endswith("]"):
        try:
            items = json.loads(c)
            if isinstance(items, list):
                return " " + ", ".join(str(i) for i in items) + " "
        except ValueError:
            pass
    if re.fullmatch(r'"[^"]*"(\s*,\s*"[^"]*")*', c):
        return " " + ", ".join(re.findall(r'"([^"]*)"', c)) + " "
    return cell


def tidy_markdown_tables(text: str) -> str:
    """Small models format table cells inconsistently; normalize them in code."""
    out = []
    for line in text.splitlines():
        if line.lstrip().startswith("|") and not re.fullmatch(r"[\s|:\-]+", line):
            parts = line.split("|")
            line = "|".join([parts[0]] + [_tidy_cell(p) for p in parts[1:-1]] + [parts[-1]])
        out.append(line)
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


# ---------- tools ----------
# Every tool here is registered by server.py. Signatures are read at startup, so changing
# a tool's parameters (or adding a tool) needs a Claude restart; changing bodies does not.
TOOLS = ["server_info", "list_models", "get_result", "process_file", "process_files",
         "write_file_from_model", "ask"]



async def server_info() -> str:
    """Version, settings, and the full delegation guide: when to use these tools and when
    not to. Call this once at the start of any session where you plan to delegate."""
    return (f"ollama-mcp v{VERSION} (logic.py loaded from {os.path.abspath(__file__)}) | "
            f"ollama {OLLAMA_URL} | default model {DEFAULT_MODEL or '(first installed)'} | "
            f"code/config model {CODE_MODEL} | write model {WRITE_MODEL or DEFAULT_MODEL} | code merge model "
            f"{CODE_MERGE_MODEL or '(same as the file model)'} | chunk {CHUNK_CHARS} chars x{CONCURRENCY} "
            f"parallel | deadline {DEADLINE:.0f}s | results {to_display_path(RESULTS_DIR)} | "
            f"folders: " + ", ".join([w for w, _ in PATH_MAP] or ROOTS) + "\n\n" + claude_instructions())


async def list_models() -> str:
    """List the models installed in the local Ollama, with size and parameter count."""
    rows = []
    for m in await _tags():
        d = m.get("details", {})
        rows.append(f"{m['name']}  |  {m.get('size', 0) / 1e9:.1f} GB  |  "
                    f"{d.get('parameter_size', '?')}  |  {d.get('quantization_level', '?')}")
    return (f"Default model: {DEFAULT_MODEL or '(first in list)'}\n"
            + ("\n".join(rows) or "No models installed."))


async def get_result(job_id: str) -> str:
    """Collect a job started by process_file, process_files, write_file_from_model or ask.
    Waits up to ~40s. Returns status running (with progress), done (with result) or error.
    If still running, call get_result again."""
    # job_id becomes part of a file name, so accept only the form this server issues.
    if not re.fullmatch(r"[0-9a-f]{8}", job_id or ""):
        return json.dumps({"job_id": job_id, "status": "unknown", "error": "Not a valid job id."})
    job = JOBS.get(job_id)
    if job is None:  # e.g. server restarted: fall back to the saved file
        path = os.path.join(RESULTS_DIR, f"{job_id}.md")
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                return json.dumps({"job_id": job_id, "status": "done (from disk)",
                                   "result": fh.read(), "saved_to": to_display_path(path)},
                                  ensure_ascii=False, indent=1)
        return json.dumps({"job_id": job_id, "status": "unknown",
                           "error": "No such job and no saved result."})
    if job.status == "running" and job.task:
        await asyncio.wait({job.task}, timeout=DEADLINE)
    return job_view(job)


async def process_file(path: str, task: str, model: str | None = None) -> str:
    """Local model reads ONE file and does `task` on it, e.g. "summarize in 5 bullets
    with line numbers", "list every TODO with line numbers", "extract all env vars as JSON".

    USE for files over ~20 KB (or ~200 lines) when you need a summary, inventory or
    extraction, not exact code. The file never passes through you, which saves tokens.
    Big files are split by lines (with real line numbers), each part is noted, and a merge
    step covers the whole file using a structural outline.
    DON'T USE for files you must edit, or when exact wording matters: read those yourself.
    Verify the 1-2 claims that matter by reading only the cited lines.
    Call server_info once per session first.

    Returns JSON. If status is "running", call get_result with the job_id (repeat
    until done); never re-run the original call. Results are also saved to disk."""
    async def work(job: Job) -> str:
        job.model = await resolve_model(auto_model(model, [path]))
        is_code = os.path.splitext(path)[1].lower() in CODE_EXT
        return await run_task_on_text(job, read_text(path), task, job.model,
                                      os.path.basename(path),
                                      merge_model=(CODE_MERGE_MODEL if is_code else None))
    return await start_job("process_file", path, work)


async def process_files(pattern: str, task: str, model: str | None = None,
                        max_files: int = 40) -> str:
    """Run `task` on EVERY file matching a glob (use ** to recurse). Several patterns can
    be joined with ';', e.g. C:\\Users\\you\\projects\\**\\docker-compose.yml;C:\\Users\\you\\projects\\**\\compose.yaml
    Returns one short result per file.

    USE for 3+ files or any bulk, repetitive extraction (inventories, "what does each
    file do", same fields from many files). Phrase the task so each answer is 1-5 lines.
    Afterwards, verify 1-2 claims yourself by reading only the relevant lines.
    Keep cross-file reasoning (comparisons, conflicts, conclusions) for yourself.
    Call server_info once per session first.

    Returns JSON. If status is "running", call get_result with the job_id (repeat
    until done); never re-run the original call. Results are also saved to disk."""
    async def work(job: Job) -> str:
        files = expand(None, pattern)
        job.model = await resolve_model(auto_model(model, files))
        if not files:
            return f"No files match {pattern}"
        limit = max(1, max_files)
        todo, skipped = files[:limit], len(files) - limit
        finished = 0

        async def one(p: str) -> str:
            nonlocal finished
            try:
                res = await run_task_on_text(job, read_text(p), task, job.model, os.path.basename(p))
            except Exception as e:
                res = f"ERROR: {e}"
            finished += 1
            job.progress = f"{finished}/{len(todo)} files done"
            return f"## {to_display_path(p)}\n{res}"

        job.progress = f"0/{len(todo)} files"
        out = await asyncio.gather(*(one(p) for p in todo))
        if skipped > 0:
            out.append(f"(+{skipped} more files not processed; raise max_files to include them)")
        return "\n\n".join(out)
    return await start_job("process_files", pattern, work)


def writable_target(cpath: str, path: str) -> str:
    """The real path a new file may be created at. Raises if it is outside the allowed
    folders, already exists (a link counts), or its folder is read-only."""
    name = os.path.basename(cpath)
    if name in ("", ".", ".."):
        raise ValueError(f"Not a file name: {path}")
    folder = check_allowed(os.path.dirname(cpath) or "/")
    target = os.path.join(folder, name)
    if os.path.lexists(target):
        raise FileExistsError(f"Refusing to overwrite existing file: {path}")
    while not os.path.exists(folder):
        folder = os.path.dirname(folder)
    if not os.access(folder, os.W_OK):
        raise PermissionError(f"That folder is read-only: {path}")
    return target


def strip_outer_fence(content: str, target: str) -> str:
    """Remove a code fence the model put around the whole file.

    A Markdown file may simply begin with a code block, so there the fence is
    removed only when it clearly wraps everything.
    """
    if not content.startswith("```"):
        return content
    first, _, rest = content.partition("\n")
    if target.lower().endswith((".md", ".markdown")) and first.strip("` ").lower() not in ("md", "markdown"):
        body = rest.rstrip()
        if not body.endswith("```") or re.search(r"^```", body[:-3], re.M):
            return content
    return rest.rsplit("```", 1)[0]


async def write_file_from_model(path: str, instructions: str, model: str | None = None,
                                source_paths: list[str] | None = None,
                                source_glob: str | None = None) -> str:
    """Local model writes a NEW file (draft, README, docs, inventory table, boilerplate)
    straight to disk; you only get a short confirmation, so the content never passes
    through you. Give inputs as `source_paths` (list) and/or `source_glob` (several
    patterns can be joined with ';'). Do NOT paste data into `instructions`.
    With several sources, the model first extracts facts from each file separately
    (accurate, like process_files), then writes from those notes.

    USE for drafts, docs, tables and boilerplate you will skim. DON'T USE for code that
    must be exact, to change existing files (it never overwrites), or for cross-file
    conclusions (conflicts, comparisons, rankings): do those yourself and add them after.
    Afterwards, read the first ~15 lines to check it. Call server_info once per session first.

    Returns JSON. If status is "running", call get_result with the job_id (repeat
    until done); never re-run the original call. Results are also saved to disk."""
    async def work(job: Job) -> str:
        job.model = await resolve_model(model, WRITE_MODEL)
        cpath = to_container_path(path)
        target = writable_target(cpath, path)
        files = expand(source_paths, source_glob)
        sources = []
        for p in files:
            try:
                sources.append((p, read_text(p)))
            except Exception as e:
                sources.append((p, f"(could not read: {e})"))
        unreadable = [p for p, t in sources if t.startswith("(could not read: ")]
        if (source_paths or source_glob) and len(unreadable) == len(sources):
            raise ValueError("None of the requested source files could be read, so nothing "
                             "was written.")

        def ident(p: str) -> str:
            disp = to_display_path(p)
            folder = os.path.basename(os.path.dirname(p))
            return f"folder={folder} | file={disp}"

        if len(sources) > 1 or sum(len(t) for _, t in sources) > MAX_SOURCE_CHARS:
            # Per-file extraction first: small, focused, accurate (same path as process_files).
            finished = 0

            async def extract(p: str, t: str) -> tuple[str, str]:
                nonlocal finished
                task = (
                    f"You are reading ONE source file: {ident(p)}.\n"
                    "Extract every fact from THIS file that the writing job below needs. "
                    "Be literal and complete; list items exactly as written in the file. "
                    "Do not guess, generalize, or compare with other files. Note explicitly when "
                    "something is absent, commented out, or only internal. Write plain text "
                    "lines (no JSON, no brackets, no quotes). Start your notes with "
                    f"the line 'SOURCE: {ident(p)}'.\n\n"
                    f"WRITING JOB:\n{instructions}")
                notes = await run_task_on_text(job, t, task, extract_model, os.path.basename(p))
                finished += 1
                job.progress = f"extracting facts {finished}/{len(sources)} files"
                return p, notes

            extract_model = await resolve_model(auto_model(model, [p for p, _ in sources]),
                                                job.model)
            job.progress = f"extracting facts 0/{len(sources)} files"
            sources = list(await asyncio.gather(*(extract(p, t) for p, t in sources)))
            kind = "EXTRACTED FACTS"
        else:
            kind = "SOURCE MATERIAL"
        material = "\n\n".join(
            f"=== SOURCE {i} of {len(sources)}: {ident(p)} ===\n{t}\n=== END SOURCE {i} ==="
            for i, (p, t) in enumerate(sources, 1))
        prompt = instructions
        if material:
            prompt += (
                f"\n\n{kind}: {len(sources)} sources, numbered 1-{len(sources)}.\n"
                "Rules:\n"
                "- Facts inside a SOURCE block belong ONLY to that source. Never move a fact "
                "from one source to another.\n"
                "- Identify each source by the folder name in its header line, never by a "
                "name found inside its facts (service names, anchors, images are not identifiers).\n"
                f"- Every one of the {len(sources)} sources must appear exactly once, in the "
                "given order. Do not split a source into several entries.\n"
                "- Use ONLY the facts given; do not add anything.\n"
                "- Format values the same way for every entry: plain text, comma-separated, "
                "no brackets or quotes, values copied exactly as they appear in the facts "
                "(do not shorten them).\n"
                f"<<<\n{material}\n>>>")
        prompt += "\n\nOutput ONLY the file content, with no commentary and no code fences."
        job.progress = "writing"
        content = await chat(prompt, job.model, worker_system(), temperature=0.2)
        content = strip_outer_fence(content, target)
        if not content.strip():
            raise ValueError("The model returned no text, so no file was created.")
        if target.lower().endswith((".md", ".markdown")):
            content = tidy_markdown_tables(content)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        # "x" never replaces or follows anything that appeared while the model ran.
        with open(target, "x", encoding="utf-8") as fh:
            fh.write(content)
        lines = content.count("\n") + 1
        return (f"Wrote {path} ({len(content):,} chars, {lines} lines) from {len(sources)} "
                f"source files. First line: {content.splitlines()[0][:150]!r}"
                + (f" WARNING: could not read {len(unreadable)}: "
                   + ", ".join(to_display_path(p) for p in unreadable) if unreadable else ""))
    return await start_job("write_file_from_model", path, work)


async def ask(prompt: str, model: str | None = None, system: str | None = None,
              temperature: float = 0.2, json_output: bool = False) -> str:
    """Send a self-contained prompt to the local model (it cannot see this conversation).
    USE for cheap, bounded work: rewording, classification, simple boilerplate, lists.
    DON'T USE for judgment calls, debugging or final answers: keep those yourself.
    Set json_output=true to force a JSON reply.

    Returns JSON. If status is "running", call get_result with the job_id (repeat
    until done); never re-run the original call. Results are also saved to disk."""
    async def work(job: Job) -> str:
        job.model = await resolve_model(model)
        return await chat(prompt, job.model, system or worker_system(), temperature, json_output)
    return await start_job("ask", prompt[:60], work)
