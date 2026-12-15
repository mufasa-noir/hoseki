# Changelog

All notable changes to this project are documented here.

## [Hoseki:v0.4.1]

### Added — master listen toggle

- The popup now has a **Listen for tool calls** switch that pauses and resumes
  tool-call listening without reloading the chat tab. The setting is stored as
  `enabled` (default `true`), the toolbar badge shows `OFF` while paused, and
  the popup status reads `Adapter paused on <host>`.
- The content script starts and stops its `MutationObserver` and polling
  interval live in response to `chrome.storage.onChanged`.

### Added — CodeMirror full-text bridge

- New `page-bridge.js` content script, registered with `world: "MAIN"` in both
  the Chrome and Firefox manifests. CodeMirror keeps the real document on a
  JavaScript property, and only mounts the lines near the viewport, so long
  `tool` blocks were silently truncated. The bridge reads the underlying
  document (`cmTile.root.view.state.doc`, the older `cmView…` shape, or
  CodeMirror 5) and copies it onto a DOM attribute that the isolated content
  script reads synchronously.
- Only editors in the current reply are serialized, so a long chat is not
  walked on every check.
- `hosekiDiagnose()` now reports `editorBridge` and the character count of each
  code block, and the content script warns when the bridge is missing on a
  CodeMirror site.

### Added — raw payloads

- A `tool` block can now carry a small JSON header, then a line containing
  `---HOSEKI-RAW---`, then the raw `write_file` content or `apply_patch`
  diff. The extension maps it to `content` / `unified_diff`, so large writes
  no longer depend on perfect JSON string escaping. The original single-JSON
  form still works.
- The text fallback accepts fences of three or more backticks, so a raw
  payload that itself contains a line of three backticks can be wrapped in a
  four-backtick fence.

### Fixed — large writes and parsing

- CodeMirror sites (GLM) no longer truncate long `tool` blocks: the bridge
  supplies the full editor document before extraction, so big writes parse
  even though the page only mounts the visible lines.
- The parser repairs literal newlines and tabs inside JSON strings and strips
  trailing commas only outside string literals. A forgotten escape, or a `,}`
  inside a content string, no longer loses or corrupts the call.
- Malformed or cut-off `tool` blocks now show an overlay warning instead of
  failing silently; the console and `hosekiDiagnose()` report the reason and a
  short preview for each failure.
- A raw payload read from a truncated or flattened CodeMirror dump is refused
  rather than written with lost newlines.

### Changed — prompts and docs

- `preamble.md`: large-file guidance now recommends the raw payload form over
  ~20 KB, keeps chunking for files that exceed the reply limit, and documents
  the marker and fence rules.
- Updated `README.md`, `README_ja.md`, `docs/architecture.md`,
  `docs/SELECTORS.md`, `docs/SELECTORS_ja.md`, `docs/checklist.md`, and
  `docs/protocol.md` for the listen toggle, the bridge, raw payloads, and the
  new failure reporting.

## [Hoseki:v0.4.1]

### Added — `smart_grep`

New optional arguments (all default to the previous behaviour):

- `sort`: `"relevance"` (default) | `"count"` (per-file match count, desc) |
  `"path"` (lexical). No effect in `files` mode.
- `exclude`: list of globs, same syntax as `glob`, applied after it; exclude
  wins on conflict.
- `max_output_tokens`: trim rendered entries from the bottom to roughly this
  token budget (4 chars ≈ 1 token; `tiktoken` is used when available).
- `broad_warn_at`: match-count threshold for the broad-query warning
  (default 200).
- `within`: `{path, start_line, end_line}` — search one file and line range,
  with absolute line numbers.
- `newer_than`: ISO-8601 mtime filter; `"session"` means "since process start".
- `word`: token-boundary alias for `whole_word`; documented as ignored when
  `regex=true`.
- `recursive`: default `true`; `false` searches only the immediate directory
  and matches globs against basenames.
- `query` may now be an **array of strings** (AND: every term must appear in
  the file). Multi-term results get a per-term heading.
- `mode="json"`: structured output, one object per match with `path`, `line`,
  optional `context`, `why_ranked`, `count`, and `identical_copies`.
- `max_results`: optional per-call override of the server's match budget, so
  the omission footer can tell the truth about what clipped the result.

### Changed — `smart_grep` rendering

- **Identical-file collapse**: byte-identical (SHA-256) files are shown once
  at the lexically first path, annotated with the copy count and, when the
  copies share a directory shape, their pattern
  (`(+ 5 identical copies in fpm-output/*/probe.json)`). The collapsed entry
  keeps the best rank among its members.
- **Omission / budget footer**: when `max_files`/`max_results` clip the
  result, a footer reports omitted file and match counts. When
  `max_output_tokens` causes the clipping, the budget line takes precedence
  and includes the omitted counts.
- File headings now carry a `[name]` / `[path]` / `[density]` ranking reason;
  `count` output is always `[density]`.

### Tests

- Added `tests/test_smart_grep_features.py` covering the acceptance cases,
  including the literal-vs-regex canary regression (`[canary]` returns zero
  literal matches and many regex matches).
- Updated one pre-existing test whose three fixtures were byte-identical; they
  now have distinct contents so the collapse feature does not mask the
  max_files truncation it was checking.
