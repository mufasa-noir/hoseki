# Tool-call protocol

## Model → bridge

The model emits a fenced code block with the language tag `tool`, one JSON
object per block:

```tool
{"id": "c1", "name": "read_file", "args": {"path": "src/auth.php", "start_line": 1, "end_line": 200}}
```

`name` must be a tool the daemon knows, `args` must be an object, and `id`
identifies the call in its `tool_result`. A missing `id` gets an
`auto-<n>` fallback. Anything that fails strict schema validation is never
executed.

## Large payloads

For `write_file` and `apply_patch`, a small JSON header may be followed by a
line containing exactly `---HOSEKI-RAW---`, then the raw content. The bridge
maps the payload to `content` (`write_file`) or `unified_diff`
(`apply_patch`), so file text never has to be JSON-escaped:

````tool
{"id": "w1", "name": "write_file", "args": {"path": "src/big.py", "mode": "w"}}
---HOSEKI-RAW---
def main():
    print("hello")
````

- The marker must be on its own line. Everything after it is the payload.
- Do not also set `content`/`unified_diff` in the header; the payload wins.
- If the payload contains a line of three backticks, fence the whole block
  with four.
- The chat's output limit still applies; chunk very large files across
  several calls (`mode="a"` for appends).

## Bridge → model

Each executed call produces one `tool_result` block:

````text
```tool_result
{"id": "c1", "ok": true, "output": "…", "truncated": false}
```
````

Failures use `{"id": "c1", "ok": false, "error": "…"}`. When results exceed
the chat's message limit, they are split across messages with a
`[part 1/3]` marker and multiple `tool_result` blocks per message.