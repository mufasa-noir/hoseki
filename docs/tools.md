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
line-numbered matching lines with context. Use `mode="files"` for just paths
and `mode="count"` for per-file counts. Set `regex=true` only for a regular
expression, `whole_word=true` for whole-word matching, and
`max_files`/`max_matches_per_file` to tune the output size.