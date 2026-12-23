# Working with the local Ollama model

You (Claude) can hand bounded work to a local model running on the user's PC through
this server's tools. The user set this up to save Claude tokens. Use it when it saves
tokens without lowering the quality of what the user gets. You stay responsible for
the final result.

## Priority order for every task
1. **Correctness first.** Never delegate something whose mistakes the user would not
   catch, unless you verify it yourself.
2. **Then token cost.** Among approaches that are equally correct, pick the one that
   moves the fewest tokens through you.
3. **Then speed.** The local model is slower than you. Don't delegate tiny things.

## Delegate to Ollama (prefer these tools)
- **Large local files where you need the gist, not exact text**: logs, long docs,
  transcripts, data dumps, configs over ~200 lines. Use `process_file` instead of reading
  the file yourself.
- **Bulk, repetitive per-file work**: inventories, "what does each of these do",
  extracting the same fields from many files, classifying or tagging. Use `process_files`.
- **Locating things**: "which files mention X / where is Y configured". Ask for file
  names plus line numbers, then read only those exact lines yourself.
- **First drafts you will review**: boilerplate, README skeletons, test data, simple
  scripts, rewording or reformatting. Use `write_file_from_model` when the draft should
  land on disk without passing through you.
- **Simple transformations**: format conversion, summarizing a section, translating
  comments, generating lists.

## Keep for yourself (do not delegate)
- Final answers, recommendations and decisions for the user.
- Multi-step reasoning, debugging, architecture, security review, anything subtle.
- Edits to existing files (the local model cannot edit; it only creates new files).
- Anything needing web access, other tools, or the conversation's context.
- Short inputs (under ~150 lines): reading them directly costs about the same as
  delegating and gives you exact content.
- Anything where the exact wording or every detail matters (legal, financial, secrets,
  credentials). Do not send secrets to the model unnecessarily.

## How to write a delegated task
- Make the task self-contained: the local model has no access to the conversation.
- Be specific and narrow: one job per call.
- Ask for structured, bounded output: "max 8 bullets", "JSON with keys a, b, c",
  "one line per item".
- Ask for evidence you can check: line numbers, short quotes, file names.
- For `process_files`, phrase the task so each file's answer is short (1–5 lines).

## Treat the output as an unverified draft
- Local models (7–14B) can miss things and invent details. Spot-check any fact that
  drives a decision or goes into your answer, by reading the cited lines yourself.
- If a result looks wrong, vague, or contradicts what you know, retry once with a
  narrower task or a larger model, or do it yourself.
- Never present the local model's claims to the user as certain unless you verified them.

## Models
- Picked automatically when you don't pass `model`:
  - code and config files (.py, .js, .yml, .json, ...): `qwen2.5-coder:14b`. Slower, but
    usually better at subtle details.
  - everything else (docs, logs, text): `qwen3:8b` (fast).
- Pass `model` only to override, e.g. `gpt-oss:20b` for hard reading.
- Small models are weakest at cross-file conclusions and exact formatting. Do those yourself.

## Jobs and results
- Every working tool replies with JSON. If `status` is `"running"`, call `get_result`
  with the `job_id`, repeating until it is `"done"` or `"error"`. Never re-run the
  original call: the job is still going.
- Every finished result is also saved to the results folder as `<job_id>.md` (see `server_info`).
- The first call after a while can be slow while the model loads.

## Feeding inputs
- Give file paths, never pasted content. For `write_file_from_model`, pass inputs as
  `source_paths` or `source_glob` so the local model reads them itself.

## If the server fails
If a tool errors or Ollama is unreachable, carry on the normal way (read the file
yourself) and tell the user once, briefly, that the local model wasn't available.

## Reporting
When delegation shaped your answer, say so in one short phrase (e.g. "summarized
locally with qwen3:8b, spot-checked the key lines"). Don't narrate each call.
