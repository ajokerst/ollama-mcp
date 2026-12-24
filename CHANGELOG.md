# Changelog

## 1.0.1 - 2026-12-24

- `write_file_from_model` no longer cuts off a Markdown file that begins with a
  code block.

## 1.0.0 - 2026-12-23

First public version.

Fixes:
- `get_result` only accepts job ids, so it can no longer be used to read other
  `.md` files by passing a path.
- `write_file_from_model` cannot write through a dangling link to a place outside
  the allowed folders, and cannot replace a file that appears while the model is
  working.
- It no longer creates a file when none of the requested sources could be read or
  the model returns nothing, and it names unreadable sources in its reply.
- A read-only folder is reported before the model runs, not after.
- Glob patterns cannot start a search outside the allowed folders or contain `..`.
- With nested folder mappings, the most specific one wins.
- macOS and Linux host paths are shown with forward slashes.
- Very long lines are split, so one-line files are no longer silently cut off.
- No folder names are hardcoded.
