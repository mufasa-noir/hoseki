"""Model-friendly text search.

`smart_grep` is a companion to `grep` for the common case where the model
already knows the exact string it is looking for. It treats the query as
literal text by default, is case-insensitive, ranks files by relevance, and
returns compact, grouped, line-numbered snippets with context. The goal is to
answer "where is this string and what does it look like there?" in one call,
without making the model learn regex escaping or issue several searches.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator, Literal

from pydantic import BaseModel, ConfigDict, Field

from hoseki.context import ToolContext
from hoseki.errors import ToolError
from hoseki.ignore import DEFAULT_IGNORE_DIRS, IgnoreRules
from hoseki.secrets import is_denied
from hoseki.tools.base import ToolResult

_MAX_SNIPPET_COLUMNS = 500
_MAX_TRACKED_LINES = 1_000

# Declaration patterns used only to boost the ranking of files where the
# query appears as a symbol name. They deliberately ignore comments and
# string literals that merely contain the query.
_DECL_NAME = re.compile(
    r"^\s*(?:(?:export|pub|public|private|protected|static|async|abstract|"
    r"final|default|override|declare)\s+)*"
    r"(?:def|class|function|fn|func|interface|type|struct|enum|trait|"
    r"module)\s+([A-Za-z_$][\w$]*)"
)
_ASSIGN_NAME = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)"
)


class SmartGrepArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Exact text to find. Treated literally unless regex=true.",
    )
    path: str = Field(
        ".",
        description="File or directory to search, relative to the workspace.",
    )
    glob: str | None = Field(
        None,
        description="Optional file glob filter, e.g. '**/*.py'.",
    )
    mode: Literal["snippets", "files", "count"] = Field(
        "snippets",
        description="snippets = ranked matching lines with context; "
                    "files = matching paths only; count = per-file counts.",
    )
    case_sensitive: bool = Field(
        False,
        description="Match case exactly. Default is case-insensitive.",
    )
    whole_word: bool = Field(
        False,
        description="Only match the query as a whole word.",
    )
    regex: bool = Field(
        False,
        description="Treat query as a regular expression. Default is literal.",
    )
    context: int = Field(
        1,
        ge=0,
        le=5,
        description="Lines of context before/after each match.",
    )
    max_files: int = Field(
        20,
        ge=1,
        le=100,
        description="Maximum number of files to return.",
    )
    max_matches_per_file: int = Field(
        3,
        ge=1,
        le=20,
        description="Maximum snippets to show per file in snippets mode.",
    )
    respect_ignore: bool = Field(
        True,
        description="Skip .gitignore'd paths and common build/cache dirs.",
    )


@dataclass
class _FileHit:
    path: Path
    rel: str
    match_lines: list[int]
    match_count: int
    exact_case_count: int
    definition_hits: int
    size: int
    path_hit: bool


def smart_grep(args: SmartGrepArgs, ctx: ToolContext) -> ToolResult:
    if "\x00" in args.query:
        raise ToolError("query contains a NUL byte")
    if "\n" in args.query or "\r" in args.query:
        raise ToolError("query must be a single line")
    if not args.query.strip():
        raise ToolError("query must not be blank")

    regex = _compile_pattern(args)
    target = ctx.check_path_allowed(args.path)
    if not target.exists():
        raise ToolError(f"not found: {args.path}")

    rules = ctx.ignore_rules() if args.respect_ignore else None

    candidates: Iterable[Path] | None
    if target.is_file() or not _can_prefilter(target, ctx, rules):
        candidates = None
    else:
        candidates = _rg_candidate_files(args, target, ctx)
    source = (
        _iter_walk_candidates(target, ctx, rules)
        if candidates is None
        else candidates
    )

    hits: list[_FileHit] = []
    for path in source:
        hit = _scan_file(path, args, ctx, rules, regex)
        if hit is not None:
            hits.append(hit)

    if not hits:
        return ToolResult(ok=True, output="(no matches)")

    # Stable sort: ties fall back to the relative path in ascending order.
    hits.sort(key=lambda h: h.rel)
    hits.sort(key=_rank_key, reverse=True)

    if args.mode == "files":
        return _render_files(hits, args, ctx)
    if args.mode == "count":
        return _render_counts(hits, args, ctx)
    return _render_snippets(hits, args, ctx)


# --------------------------------------------------------------------- match


def _compile_pattern(args: SmartGrepArgs) -> re.Pattern[str]:
    raw = args.query if args.regex else re.escape(args.query)
    if args.whole_word:
        if args.regex:
            raw = rf"(?<!\w)(?:{raw})(?!\w)"
        else:
            left = r"(?<!\w)" if _is_word_char(args.query[0]) else ""
            right = r"(?!\w)" if _is_word_char(args.query[-1]) else ""
            raw = f"{left}(?:{raw}){right}"
    flags = 0 if args.case_sensitive else re.IGNORECASE
    try:
        return re.compile(raw, flags)
    except re.error as e:
        raise ToolError(f"invalid regex: {e}")


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _names_match(name: str, args: SmartGrepArgs) -> bool:
    if args.case_sensitive:
        return name == args.query
    return name.lower() == args.query.lower()


def _definition_name(line: str) -> str | None:
    match = _DECL_NAME.match(line) or _ASSIGN_NAME.match(line)
    return match.group(1) if match else None


# -------------------------------------------------------------------- files


def _can_prefilter(
    target: Path, ctx: ToolContext, rules: IgnoreRules | None
) -> bool:
    """True when ripgrep can safely enumerate candidates for `target`.

    Explicit searches inside an ignored directory (e.g. `path="node_modules"`)
    must be walked in Python so they behave the same as `grep`: the user asked
    for that directory, so the default skip list should not silently win.
    """
    if rules is None:
        return True
    try:
        rel = target.relative_to(ctx.jail.root)
    except ValueError:
        return False
    current = ctx.jail.root
    for part in rel.parts:
        current = current / part
        if rules.is_ignored_dir(current):
            return False
    return True


def _rg_candidate_files(
    args: SmartGrepArgs, target: Path, ctx: ToolContext
) -> list[Path] | None:
    """Use ripgrep as a fast, permissive prefilter.

    The prefilter is deliberately case-insensitive and not whole-word: it may
    return a superset of the final matches, and the Python scanner applies the
    exact matching rules afterwards. This keeps its semantics safe.
    """
    if args.regex:
        # Rust regex and Python regex differ. Do not risk missing a match.
        return None
    rg = shutil.which("rg")
    if rg is None:
        return None

    cmd = [
        rg,
        "--files-with-matches",
        "--color",
        "never",
        "--hidden",  # match os.walk(), which sees hidden files
        "--fixed-strings",
        "-i",
        "-e",
        args.query,
    ]
    if args.respect_ignore:
        for d in DEFAULT_IGNORE_DIRS:
            cmd.extend(["--glob", f"!{d}/**", "--glob", f"!**/{d}/**"])
        for d in ctx.ignore.extra_dirs:
            cmd.extend(["--glob", f"!{d}/**", "--glob", f"!**/{d}/**"])
        for f in ctx.ignore.extra_files:
            cmd.extend(["--glob", f"!{f}", "--glob", f"!**/{f}"])
    else:
        cmd.append("--no-ignore")

    # A secret path must never be searchable, even by the prefilter.
    for f in ctx.secrets.deny_globs:
        cmd.extend(["--glob", f"!{f}", "--glob", f"!**/{f}"])

    # The user's glob is applied in Python (PurePath.match) so its semantics
    # are identical whether or not ripgrep is installed. Restricting it here
    # could silently drop candidates when the glob dialects disagree.
    cmd.append(str(target))

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode not in (0, 1):
        return None

    base = target if target.is_dir() else target.parent
    paths: list[Path] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        path = Path(line)
        if not path.is_absolute():
            path = base / path
        paths.append(path)
    return paths


def _iter_walk_candidates(
    target: Path, ctx: ToolContext, rules: IgnoreRules | None
) -> Iterator[Path]:
    if target.is_file():
        yield target
        return

    for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
        if rules is not None:
            dirnames[:] = [
                d for d in dirnames
                if not rules.is_ignored_dir(Path(dirpath) / d)
            ]

        try:
            dir_rel = Path(dirpath).relative_to(ctx.jail.root)
        except ValueError:
            dirnames[:] = []
            continue

        dirnames[:] = [
            d for d in dirnames
            if not is_denied(
                (dir_rel / d).as_posix(), ctx.secrets.deny_globs
            )
        ]
        for name in filenames:
            yield Path(dirpath) / name


def _scan_file(
    path: Path,
    args: SmartGrepArgs,
    ctx: ToolContext,
    rules: IgnoreRules | None,
    regex: re.Pattern[str],
) -> _FileHit | None:
    try:
        rel_path = path.relative_to(ctx.jail.root)
    except ValueError:
        return None
    rel = rel_path.as_posix()

    if is_denied(rel, ctx.secrets.deny_globs):
        return None
    if rules is not None and rules.is_ignored_file(path):
        return None
    if args.glob and not rel_path.match(args.glob):
        return None
    if path.is_symlink() or not path.is_file():
        return None

    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size > ctx.limits.max_file_bytes:
        return None

    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw[:8192]:
        return None

    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if not lines:
        return None

    match_lines: list[int] = []
    match_count = 0
    exact_case_count = 0
    definition_hits = 0

    for line_no, line in enumerate(lines, start=1):
        if regex.search(line):
            match_count += 1
            if len(match_lines) < _MAX_TRACKED_LINES:
                match_lines.append(line_no)
            if not args.case_sensitive and args.query in line:
                exact_case_count += 1
        if not args.regex:
            name = _definition_name(line)
            if name is not None and _names_match(name, args):
                definition_hits += 1

    if match_count == 0:
        return None

    path_hit = not args.regex and args.query.lower() in rel.lower()
    return _FileHit(
        path=path,
        rel=rel,
        match_lines=match_lines,
        match_count=match_count,
        exact_case_count=exact_case_count,
        definition_hits=definition_hits,
        size=size,
        path_hit=path_hit,
    )


# ------------------------------------------------------------------- ranking


def _rank_key(hit: _FileHit) -> tuple[int, int, int, int, int]:
    """Relevance order: filename, definition, volume, exact case, density."""
    density = hit.match_count * 1_000_000 // max(hit.size, 1)
    return (
        int(hit.path_hit),
        min(hit.definition_hits, 10),
        min(hit.match_count, 100),
        min(hit.exact_case_count, 50),
        density,
    )


# ------------------------------------------------------------------ rendering


def _file_cap(args: SmartGrepArgs, ctx: ToolContext) -> int:
    return max(1, min(args.max_files, ctx.limits.max_grep_results))


def _render_files(
    hits: list[_FileHit], args: SmartGrepArgs, ctx: ToolContext
) -> ToolResult:
    shown = hits[: _file_cap(args, ctx)]
    return ToolResult(
        ok=True,
        output="\n".join(hit.rel for hit in shown),
        truncated=len(shown) < len(hits),
    )


def _render_counts(
    hits: list[_FileHit], args: SmartGrepArgs, ctx: ToolContext
) -> ToolResult:
    shown = hits[: _file_cap(args, ctx)]
    return ToolResult(
        ok=True,
        output="\n".join(f"{hit.rel}:{hit.match_count}" for hit in shown),
        truncated=len(shown) < len(hits),
    )


def _render_snippets(
    hits: list[_FileHit], args: SmartGrepArgs, ctx: ToolContext
) -> ToolResult:
    total_files = len(hits)
    total_matches = sum(hit.match_count for hit in hits)
    cap = _file_cap(args, ctx)
    budget = max(1, ctx.limits.max_grep_results)

    flags = ["regex" if args.regex else "literal"]
    if not args.case_sensitive:
        flags.append("case-insensitive")
    if args.whole_word:
        flags.append("whole-word")

    out: list[str] = [
        f"# {_plural(total_matches, 'match', 'matches')} in "
        f"{_plural(total_files, 'file')} for {args.query!r} "
        f"({', '.join(flags)})"
    ]

    shown_files = 0
    shown_matches = 0
    for hit in hits[:cap]:
        take = min(
            len(hit.match_lines),
            args.max_matches_per_file,
            budget - shown_matches,
        )
        if take <= 0:
            break
        block = _snippet_block(hit, args.context, take, ctx)
        if block is None:
            continue
        heading = (
            f"{hit.rel}  "
            f"({_plural(hit.match_count, 'match', 'matches')}"
        )
        if take < hit.match_count:
            heading += f", showing first {take}"
        heading += ")"
        out.append("")
        out.append(heading)
        out.extend(block)
        shown_files += 1
        shown_matches += take

    truncated = shown_files < total_files or shown_matches < total_matches
    if truncated:
        out.insert(
            1,
            f"# showing {_plural(shown_matches, 'match', 'matches')} in "
            f"{_plural(shown_files, 'file')}",
        )

    text, output_truncated = _limit_output("\n".join(out), ctx)
    return ToolResult(
        ok=True,
        output=text,
        truncated=truncated or output_truncated,
    )


def _snippet_block(
    hit: _FileHit,
    context: int,
    take: int,
    ctx: ToolContext,
) -> list[str] | None:
    try:
        raw = hit.path.read_bytes()
    except OSError:
        return None
    if len(raw) > ctx.limits.max_file_bytes or b"\x00" in raw[:8192]:
        return None

    lines = raw.decode("utf-8", errors="replace").splitlines()
    if not lines:
        return None

    selected = hit.match_lines[:take]
    ranges: list[tuple[int, int]] = []
    for line_no in selected:
        lo = max(1, line_no - context)
        hi = min(len(lines), line_no + context)
        if ranges and lo <= ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], max(ranges[-1][1], hi))
        else:
            ranges.append((lo, hi))

    if not ranges:
        return None

    match_set = set(hit.match_lines)
    width = len(str(max(hi for _, hi in ranges)))
    block: list[str] = []
    for lo, hi in ranges:
        for line_no in range(lo, hi + 1):
            marker = ":" if line_no in match_set else "-"
            text = lines[line_no - 1][:_MAX_SNIPPET_COLUMNS]
            block.append(f"{line_no:>{width}}{marker} {text}")
    return block


def _limit_output(text: str, ctx: ToolContext) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= ctx.limits.max_output_bytes:
        return text, False
    cut = encoded[: ctx.limits.max_output_bytes].decode(
        "utf-8", errors="ignore"
    )
    last_nl = cut.rfind("\n")
    if last_nl > 0:
        cut = cut[:last_nl]
    return cut, True


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    if count == 1:
        return f"{count} {singular}"
    return f"{count} {plural or singular + 's'}"
