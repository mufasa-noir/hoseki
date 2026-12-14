# Tools

All paths are relative to the workspace root unless they are absolute paths
that resolve inside it.

Every tool returns:

```json
{"ok": true, "output": "…", "truncated": false}
```

## smart_grep

`smart_grep` is the model-friendly search tool. Pass the exact string in
`query`; it is matched literally and case-insensitively by default, so no regex
escaping is needed.

```json
{"name": "smart_grep", "args": {"query": "TODO", "path": "src"}}
```

The default `mode="snippets"` ranks the most relevant files first and returns
line-numbered matching lines with context. Use `mode="files"` for just paths,
`mode="count"` for per-file counts, or `mode="json"` for structured matches
(one object per match). Set `regex=true` only for a regular expression,
`whole_word=true` (or `word=true`) for whole-word matching, and
`max_files`/`max_matches_per_file` to tune the output size. `word` requires
token boundaries around a literal match and is ignored when `regex=true`.

### Choosing what to rank, search, and show

- `sort="relevance"` (default) ranks by filename/definition relevance.
  `sort="count"` puts the files with the most matches first. `sort="path"`
  is lexical. Sorting is a no-op in `files` mode.
- `query` accepts a string **or a list of strings**. A list means AND: the
  file must contain every term. Example:
  `{"query": ["pm=static", "max_children"]}`.
- `exclude` takes the same glob syntax as `glob` and always wins over it:
  `{"glob": "*", "exclude": ["*.log", "fpm-output/**"]}`.
- Globs are implicitly recursive: `*.log` matches files in subdirectories.
  Pass `recursive=false` to search only the immediate directory; globs then
  match basenames.

### Reading the output

- Files that are byte-identical are collapsed into one entry at the first
  path, annotated with the number of copies:
  `probe.json  (+ 5 identical copies in out/*/probe.json)  (2 matches)`.
- When `max_files` or `max_results` clip the result a footer reports exactly
  how much was omitted:
  `# omitted: 72 files, 213 matches (raise max_files/max_results or add exclude to see more)`.
- A very broad query (more than `broad_warn_at` matches, default 200)
  prepends `# warning: … very broad. Top files by count: …`.
- `max_output_tokens=2000` trims entries from the bottom until the rendering
  fits the budget and says so:
  `# output trimmed to fit 2000-token budget (dropped 8 files, 41 matches)`.
- Each file heading carries a bracketed reason: `[name]` (filename hit),
  `[path]` (directory hit) or `[density]` (match volume). `count` output is
  always `[density]`.

### Narrowing a search

- `within={"path": "fpm_lab_kit.py", "start_line": 700, "end_line": 760}`
  searches only that file and range. Line numbers stay absolute and `path`,
  `glob`, `exclude`, `max_files` are ignored.
- `newer_than="2026-11-07T11:46:00Z"` skips files older than the instant.
  `newer_than="session"` means "since this process started".