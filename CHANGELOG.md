# Changelog

All notable changes to this project are documented here.

## [Hoseki:v0.4.0]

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
