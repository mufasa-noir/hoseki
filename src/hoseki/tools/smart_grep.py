"""Model-friendly text search.

`smart_grep` is a companion to `grep` for the common case where the model
already knows the exact string it is looking for. It treats the query as
literal text by default, is case-insensitive, ranks files by relevance, and
returns compact, grouped, line-numbered snippets with context. The goal is to
answer "where is this string and what does it look like there?" in one call,
without making the model learn regex escaping or issue several searches.

Beyond the original behaviour it can:

- sort results by filename relevance, match count, or path (``sort``);
- search for several terms at once, requiring all of them (array ``query``);
- exclude paths with the same glob syntax as ``glob`` (``exclude``);
- collapse byte-identical files into one entry with a copy annotation;
- report how many files/matches were omitted when clipping;
- warn when a query is very broad (``broad_warn_at``);
- trim output to a token budget (``max_output_tokens``);
- restrict to a line range (``within``) or to recent files (``newer_than``);
- return structured output (``mode="json"``).
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Iterable, Iterator, Literal

from pydantic import BaseModel, ConfigDict, Field

from hoseki.context import ToolContext
from hoseki.errors import ToolError
from hoseki.ignore import DEFAULT_IGNORE_DIRS, IgnoreRules
from hoseki.secrets import is_denied
from hoseki.tools.base import ToolResult

_MAX_SNIPPET_COLUMNS = 500
_MAX_TRACKED_LINES = 1_000

# Wall-clock instant at which this process was imported. Used by the
# ``newer_than="session"`` alias.
_PROCESS_START = time.time()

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


class WithinRange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(..., min_length=1,
                      description="File to search.")
    start_line: int = Field(1, ge=1, description="First line (1-based).")
    end_line: int | None = Field(
        None, ge=1, description="Last line (1-based, inclusive)."
    )


class SmartGrepArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str | list[str] = Field(
        ...,
        description="Exact text to find. Pass a list of strings to require "
                    "all of them (AND). Each term is literal unless "
                    "regex=true.",
    )
    path: str = Field(
        ".",
        description="File or directory to search, relative to the workspace.",
    )
    glob: str | None = Field(
        None,
        description="Optional file glob filter, e.g. '**/*.py'. Globs are "
                    "implicitly recursive: '*.log' matches nested files.",
    )
    exclude: list[str] = Field(
        default_factory=list,
        description="Glob patterns to skip. Same syntax as glob; exclude "
                    "always wins over glob.",
    )
    mode: Literal["snippets", "files", "count", "json"] = Field(
        "snippets",
        description="snippets = ranked matching lines with context; "
                    "files = matching paths only; count = per-file counts; "
                    "json = structured, one entry per match.",
    )
    sort: Literal["relevance", "count", "path"] = Field(
        "relevance",
        description="relevance = filename/definition/volume score (default); "
                    "count = per-file match count, descending; path = lexical "
                    "path order. No effect in files mode.",
    )
    case_sensitive: bool = Field(
        False,
        description="Match case exactly. Default is case-insensitive.",
    )
    whole_word: bool = Field(
        False,
        description="Only match the query as a whole word.",
    )
    word: bool = Field(
        False,
        description="Alias for whole_word. Requires token boundaries around "
                    "literal matches. Ignored when regex=true.",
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
    recursive: bool = Field(
        True,
        description="Search subdirectories. When false only the immediate "
                    "directory is searched and globs match basenames. The "
                    "default diverges from shell glob semantics on purpose.",
    )
    max_files: int = Field(
        20,
        ge=1,
        le=100,
        description="Maximum number of files to return.",
    )
    max_results: int | None = Field(
        None,
        ge=1,
        description="Maximum matches to return. Defaults to the server's "
                    "max_grep_results limit.",
    )
    max_matches_per_file: int = Field(
        3,
        ge=1,
        le=20,
        description="Maximum snippets to show per file in snippets mode.",
    )
    max_output_tokens: int | None = Field(
        None,
        ge=1,
        description="Trim the rendered output to roughly this many tokens "
                    "(approximate: 4 characters per token). Only affects "
                    "text modes.",
    )
    broad_warn_at: int = Field(
        200,
        ge=1,
        description="Warn when a query produces more matches than this.",
    )
    within: WithinRange | None = Field(
        None,
        description="Search only this file and line range. Ignores path, "
                    "glob, exclude and max_files. Line numbers stay absolute.",
    )
    newer_than: str | None = Field(
        None,
        description="ISO-8601 timestamp; skip files whose mtime is older. "
                    "The alias 'session' means 'since this process started'.",
    )
    respect_ignore: bool = Field(
        True,
        description="Skip .gitignore'd paths and common build/cache dirs.",
    )


@dataclass
class _TermHit:
    query: str
    match_lines: list[int]
    match_count: int
    exact_case_count: int
    definition_hits: int
    in_path: bool


@dataclass
class _FileHit:
    path: Path
    rel: str
    terms: list[_TermHit]
    size: int
    digest: str
    path_hit: bool
    name_hit: bool

    @property
    def match_count(self) -> int:
        return sum(term.match_count for term in self.terms)


@dataclass
class _Group:
    """A set of byte-identical files sharing one representative."""

    rep: _FileHit
    members: list[_FileHit]


@dataclass
class _Entry:
    """One rendered block (a file, or a single line) and its match count."""

    lines: list[str]
    matches: int


def smart_grep(args: SmartGrepArgs, ctx: ToolContext) -> ToolResult:
    terms = _normalise_terms(args.query)
    patterns = [_compile_pattern(term, args) for term in terms]
    newer_epoch = _parse_newer_than(args.newer_than)
    rules = ctx.ignore_rules() if args.respect_ignore else None

    if args.within is not None:
        hits = _search_within(args, ctx, rules, terms, patterns, newer_epoch)
    else:
        hits = _search_walk(args, ctx, rules, terms, patterns, newer_epoch)

    if not hits:
        return ToolResult(
            ok=True,
            output="[]" if args.mode == "json" else "(no matches)",
        )

    # "files" mode never re-orders: sort is documented as a no-op there.
    sort = "relevance" if args.mode == "files" else args.sort
    groups = _collapse(_order_hits(hits, sort))
    cap = len(groups) if args.within is not None else _file_cap(args, ctx)

    if args.mode == "files":
        return _render_files(groups, args, ctx, cap)
    if args.mode == "count":
        return _render_counts(groups, args, ctx, cap)
    if args.mode == "json":
        return _render_json(groups, args, ctx, cap)
    return _render_snippets(groups, args, ctx, cap)


# ------------------------------------------------------------------- search


def _search_walk(
    args: SmartGrepArgs,
    ctx: ToolContext,
    rules: IgnoreRules | None,
    terms: list[str],
    patterns: list[re.Pattern[str]],
    newer_epoch: float | None,
) -> list[_FileHit]:
    target = ctx.check_path_allowed(args.path)
    if not target.exists():
        raise ToolError(f"not found: {args.path}")

    candidates: Iterable[Path] | None = None
    prefilter_ok = (
        len(terms) == 1
        and not args.regex
        and args.recursive
        and not target.is_file()
        and _can_prefilter(target, ctx, rules)
    )
    if prefilter_ok:
        candidates = _rg_candidate_files(
            terms[0], target, ctx, args.respect_ignore
        )
    source = (
        _iter_walk_candidates(target, ctx, rules, args.recursive)
        if candidates is None
        else candidates
    )

    hits: list[_FileHit] = []
    for path in source:
        hit = _scan_file(
            path, terms, patterns, args, ctx, rules, newer_epoch
        )
        if hit is not None:
            hits.append(hit)
    return hits


def _search_within(
    args: SmartGrepArgs,
    ctx: ToolContext,
    rules: IgnoreRules | None,
    terms: list[str],
    patterns: list[re.Pattern[str]],
    newer_epoch: float | None,
) -> list[_FileHit]:
    within = args.within
    assert within is not None
    if within.end_line is not None and within.end_line < within.start_line:
        raise ToolError("within.end_line must be >= within.start_line")
    target = ctx.check_path_allowed(within.path)
    if not target.exists():
        raise ToolError(f"not found: {within.path}")
    if target.is_dir():
        raise ToolError("within.path must be a file")

    hit = _scan_file(
        target,
        terms,
        patterns,
        args,
        ctx,
        rules,
        newer_epoch,
        line_range=(within.start_line, within.end_line),
    )
    return [hit] if hit is not None else []


def _normalise_terms(query: str | list[str]) -> list[str]:
    terms = [query] if isinstance(query, str) else list(query)
    if not terms:
        raise ToolError("query must contain at least one term")
    for term in terms:
        if not isinstance(term, str):
            raise ToolError("query terms must be strings")
        if "\x00" in term:
            raise ToolError("query contains a NUL byte")
        if "\n" in term or "\r" in term:
            raise ToolError("query must be a single line")
        if not term.strip():
            raise ToolError("query must not be blank")
        if len(term) > 500:
            raise ToolError("query term too long (max 500 characters)")
    return terms


def _parse_newer_than(value: str | None) -> float | None:
    if value is None:
        return None
    if value == "session":
        return _PROCESS_START
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ToolError(
            f"newer_than: invalid ISO-8601 timestamp {value!r}"
        ) from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


# --------------------------------------------------------------------- match


def _compile_pattern(term: str, args: SmartGrepArgs) -> re.Pattern[str]:
    raw = term if args.regex else re.escape(term)
    if args.regex:
        # Preserve the historical whole_word=true + regex=true behaviour.
        if args.whole_word:
            raw = rf"(?<!\w)(?:{raw})(?!\w)"
        # `word` is documented as ignored when regex=true.
    elif args.word or args.whole_word:
        left = r"(?<!\w)" if _is_word_char(term[0]) else ""
        right = r"(?!\w)" if _is_word_char(term[-1]) else ""
        raw = f"{left}(?:{raw}){right}"
    flags = 0 if args.case_sensitive else re.IGNORECASE
    try:
        return re.compile(raw, flags)
    except re.error as e:
        raise ToolError(f"invalid regex: {e}")


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _names_match(name: str, term: str, args: SmartGrepArgs) -> bool:
    if args.case_sensitive:
        return name == term
    return name.lower() == term.lower()


def _definition_name(line: str) -> str | None:
    match = _DECL_NAME.match(line) or _ASSIGN_NAME.match(line)
    return match.group(1) if match else None


def _glob_hit(rel: str, pattern: str, basename_only: bool = False) -> bool:
    """Match a workspace-relative posix path against a glob.

    `PurePath.match` gives the historical right-anchored behaviour (a bare
    ``*.log`` matches at any depth). ``fnmatch`` is also consulted so that a
    ``dir/**`` pattern excludes the whole subtree, which PurePath.match does
    not handle for nested paths.
    """
    subject = rel.rsplit("/", 1)[-1] if basename_only else rel
    try:
        if PurePosixPath(subject).match(pattern):
            return True
    except (ValueError, TypeError):
        pass
    return fnmatch.fnmatchcase(subject, pattern)


# --------------------------------------------------------------------- files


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
    term: str, target: Path, ctx: ToolContext, respect_ignore: bool
) -> list[Path] | None:
    """Use ripgrep as a fast, permissive prefilter.

    The prefilter is deliberately case-insensitive and not whole-word: it may
    return a superset of the final matches, and the Python scanner applies the
    exact matching rules afterwards. This keeps its semantics safe.
    """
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
        term,
    ]
    # Never let ripgrep's own ignore handling shrink the candidate set to less
    # than the Python walker would produce: subdirectory .gitignore files and
    # global gitignore rules are not consulted by IgnoreRules, so ripgrep must
    # not silently drop those files. The Python scanner re-applies the exact
    # ignore rules afterwards, so a superset is always safe.
    cmd.append("--no-ignore")
    if respect_ignore:
        # Prune the big directories early; the scanner still verifies every
        # file it receives.
        for d in DEFAULT_IGNORE_DIRS:
            cmd.extend(["--glob", f"!{d}/**", "--glob", f"!**/{d}/**"])
        for d in ctx.ignore.extra_dirs:
            cmd.extend(["--glob", f"!{d}/**", "--glob", f"!**/{d}/**"])
        for f in ctx.ignore.extra_files:
            cmd.extend(["--glob", f"!{f}", "--glob", f"!**/{f}"])

    # A secret path must never be searchable, even by the prefilter.
    for f in ctx.secrets.deny_globs:
        cmd.extend(["--glob", f"!{f}", "--glob", f"!**/{f}"])

    # The user's glob/exclude are applied in Python (PurePath.match) so its
    # semantics are identical whether or not ripgrep is installed.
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
    target: Path,
    ctx: ToolContext,
    rules: IgnoreRules | None,
    recursive: bool,
) -> Iterator[Path]:
    if target.is_file():
        yield target
        return

    for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
        if not recursive:
            dirnames[:] = []
        elif rules is not None:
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
    terms: list[str],
    patterns: list[re.Pattern[str]],
    args: SmartGrepArgs,
    ctx: ToolContext,
    rules: IgnoreRules | None,
    newer_epoch: float | None,
    line_range: tuple[int, int | None] | None = None,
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
    if line_range is None:
        if args.glob and not _glob_hit(
            rel, args.glob, basename_only=not args.recursive
        ):
            return None
        if any(
            _glob_hit(rel, pat, basename_only=not args.recursive)
            for pat in args.exclude
        ):
            return None
    if path.is_symlink() or not path.is_file():
        return None

    try:
        stat = path.stat()
    except OSError:
        return None
    if stat.st_size > ctx.limits.max_file_bytes:
        return None
    if newer_epoch is not None and stat.st_mtime < newer_epoch:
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

    lo, hi = 1, None
    if line_range is not None:
        lo, hi = line_range

    term_hits: list[_TermHit] = []
    for term, pattern in zip(terms, patterns):
        match_lines: list[int] = []
        match_count = 0
        exact_case_count = 0
        definition_hits = 0

        for line_no, line in enumerate(lines, start=1):
            if line_no < lo or (hi is not None and line_no > hi):
                continue
            if pattern.search(line):
                match_count += 1
                if len(match_lines) < _MAX_TRACKED_LINES:
                    match_lines.append(line_no)
                if not args.case_sensitive and term in line:
                    exact_case_count += 1
            if not args.regex:
                name = _definition_name(line)
                if name is not None and _names_match(name, term, args):
                    definition_hits += 1

        if match_count == 0:
            # Multi-term queries use AND: every term must be present.
            return None

        in_path = not args.regex and term.lower() in rel.lower()
        term_hits.append(
            _TermHit(
                query=term,
                match_lines=match_lines,
                match_count=match_count,
                exact_case_count=exact_case_count,
                definition_hits=definition_hits,
                in_path=in_path,
            )
        )

    lowered_rel = rel.lower()
    lowered_name = rel_path.name.lower()
    path_hit = not args.regex and any(
        term.lower() in lowered_rel for term in terms
    )
    name_hit = not args.regex and any(
        term.lower() in lowered_name for term in terms
    )
    try:
        digest = hashlib.sha256(raw).hexdigest()
    except Exception:
        digest = rel

    return _FileHit(
        path=path,
        rel=rel,
        terms=term_hits,
        size=stat.st_size,
        digest=digest,
        path_hit=path_hit,
        name_hit=name_hit,
    )


# ------------------------------------------------------------------- ranking


def _order_hits(hits: list[_FileHit], sort: str) -> list[_FileHit]:
    # Stable sorts: ties fall back to the relative path in ascending order.
    ordered = sorted(hits, key=lambda h: h.rel)
    if sort == "count":
        ordered.sort(key=lambda h: h.match_count, reverse=True)
    elif sort == "relevance":
        ordered.sort(key=_rank_key, reverse=True)
    return ordered


def _rank_key(hit: _FileHit) -> tuple[int, int, int, int, int]:
    """Relevance order summed over terms: name, definition, volume, case."""
    columns = [_term_rank(hit, term) for term in hit.terms]
    return tuple(sum(col) for col in zip(*columns))  # type: ignore[return-value]


def _term_rank(hit: _FileHit, term: _TermHit) -> tuple[int, int, int, int, int]:
    density = term.match_count * 1_000_000 // max(hit.size, 1)
    return (
        int(term.in_path),
        min(term.definition_hits, 10),
        min(term.match_count, 100),
        min(term.exact_case_count, 50),
        density,
    )


def _collapse(hits: list[_FileHit]) -> list[_Group]:
    """Merge byte-identical files, preserving first (best-ranked) position."""
    groups: dict[str, _Group] = {}
    order: list[str] = []
    for hit in hits:
        group = groups.get(hit.digest)
        if group is None:
            groups[hit.digest] = _Group(rep=hit, members=[hit])
            order.append(hit.digest)
        else:
            group.members.append(hit)
            if hit.rel < group.rep.rel:
                group.rep = hit
    return [groups[digest] for digest in order]


def _copy_rels(group: _Group) -> list[str]:
    return sorted(m.rel for m in group.members if m is not group.rep)


# ------------------------------------------------------------------ rendering


def _file_cap(args: SmartGrepArgs, ctx: ToolContext) -> int:
    return max(1, min(args.max_files, ctx.limits.max_grep_results))


def _match_budget(args: SmartGrepArgs, ctx: ToolContext) -> int:
    limit = ctx.limits.max_grep_results
    if args.max_results is not None:
        limit = min(args.max_results, limit)
    return max(1, limit)


def _why_ranked(group: _Group, args: SmartGrepArgs) -> str:
    if args.mode == "count" or args.sort == "count":
        return "density"
    # The group's position came from its best-ranked member (first in the
    # sorted member list), which may not be the lexically-first path shown.
    best = group.members[0]
    if best.name_hit:
        return "name"
    if best.path_hit:
        return "path"
    return "density"


def _render_files(
    groups: list[_Group], args: SmartGrepArgs, ctx: ToolContext, cap: int
) -> ToolResult:
    total_files = len(groups)
    total_matches = sum(group.rep.match_count for group in groups)
    entries = [
        _Entry(
            [group.rep.rel + _copies_annotation(_copy_rels(group))],
            group.rep.match_count,
        )
        for group in groups[:cap]
    ]
    entries, trimmed = _apply_token_budget(entries, [], args)
    files_shown = len(entries)
    matches_shown = sum(entry.matches for entry in entries)

    lines = [entry.lines[0] for entry in entries]
    footer = _omission_footer(
        total_files, files_shown, total_matches, matches_shown, trimmed, args
    )
    if footer:
        lines.append(footer)

    text, output_truncated = _limit_output("\n".join(lines), ctx)
    return ToolResult(
        ok=True,
        output=text or "(no matches)",
        truncated=(
            files_shown < total_files or trimmed or output_truncated
        ),
    )


def _render_counts(
    groups: list[_Group], args: SmartGrepArgs, ctx: ToolContext, cap: int
) -> ToolResult:
    total_files = len(groups)
    total_matches = sum(group.rep.match_count for group in groups)
    warning = _broad_warning(groups, total_matches, args)

    entries: list[_Entry] = []
    for group in groups[:cap]:
        copies = _copy_rels(group)
        count = group.rep.match_count
        if copies:
            line = f"{group.rep.rel} (+{len(copies)}): {count}  [density]"
        else:
            line = f"{group.rep.rel}:{count}  [density]"
        entries.append(_Entry([line], count))

    header = [warning] if warning else []
    entries, trimmed = _apply_token_budget(entries, header, args)
    files_shown = len(entries)
    matches_shown = sum(entry.matches for entry in entries)

    lines = list(header) + [entry.lines[0] for entry in entries]
    footer = _omission_footer(
        total_files, files_shown, total_matches, matches_shown, trimmed, args
    )
    if footer:
        lines.append(footer)

    text, output_truncated = _limit_output("\n".join(lines), ctx)
    return ToolResult(
        ok=True,
        output=text,
        truncated=(
            files_shown < total_files or trimmed or output_truncated
        ),
    )


def _render_snippets(
    groups: list[_Group], args: SmartGrepArgs, ctx: ToolContext, cap: int
) -> ToolResult:
    terms = _normalise_terms(args.query)
    multi = len(terms) > 1
    total_files = len(groups)
    total_matches = sum(group.rep.match_count for group in groups)
    match_budget = _match_budget(args, ctx)

    flags = ["regex" if args.regex else "literal"]
    if not args.case_sensitive:
        flags.append("case-insensitive")
    if (args.word or args.whole_word) and not args.regex:
        flags.append("whole-word")

    title = (
        f"# {_plural(total_matches, 'match', 'matches')} in "
        f"{_plural(total_files, 'file')} for {_query_repr(terms)} "
        f"({', '.join(flags)})"
    )
    warning = _broad_warning(groups, total_matches, args)
    header = ([warning] if warning else []) + [title]

    entries: list[_Entry] = []
    shown_matches = 0
    for group in groups[:cap]:
        if shown_matches >= match_budget:
            break
        lines = _read_lines(group.rep.path, ctx)
        if lines is None:
            continue

        block: list[str] = []
        take_total = 0
        for term in group.rep.terms:
            room = min(
                args.max_matches_per_file - take_total,
                match_budget - shown_matches - take_total,
            )
            if room <= 0:
                break
            take = min(len(term.match_lines), room)
            if take <= 0:
                continue
            snippet = _snippet_block(
                lines,
                term.match_lines[:take],
                args.context,
                indent="  " if multi else "",
                all_matches=term.match_lines,
            )
            if not snippet:
                continue
            if multi:
                block.append(f"  # {term.query}")
            block.extend(snippet)
            take_total += take

        if take_total <= 0:
            continue

        heading = _snippet_heading(
            group, _why_ranked(group, args), take_total
        )
        entries.append(_Entry([heading, *block], take_total))
        shown_matches += take_total

    entries, trimmed = _apply_token_budget(entries, header, args)
    files_shown = len(entries)
    shown_matches = sum(entry.matches for entry in entries)
    clipped = files_shown < total_files or shown_matches < total_matches

    body = list(header)
    if clipped:
        body.append(
            f"# showing {_plural(shown_matches, 'match', 'matches')} in "
            f"{_plural(files_shown, 'file')}"
        )
    for entry in entries:
        body.extend(entry.lines)

    footer = _omission_footer(
        total_files, files_shown, total_matches, shown_matches, trimmed, args
    )
    if footer:
        body.append(footer)

    text, output_truncated = _limit_output("\n".join(body), ctx)
    return ToolResult(
        ok=True,
        output=text,
        truncated=clipped or trimmed or output_truncated,
    )


def _render_json(
    groups: list[_Group], args: SmartGrepArgs, ctx: ToolContext, cap: int
) -> ToolResult:
    terms = _normalise_terms(args.query)
    multi = len(terms) > 1
    total_matches = sum(group.rep.match_count for group in groups)
    remaining = _match_budget(args, ctx)

    entries: list[dict[str, object]] = []
    for group in groups[:cap]:
        if remaining <= 0:
            break
        lines = _read_lines(group.rep.path, ctx) if args.context else None
        copies = len(_copy_rels(group))
        reason = _why_ranked(group, args)
        for term in group.rep.terms:
            for line_no in term.match_lines:
                if remaining <= 0:
                    break
                entry: dict[str, object] = {
                    "path": group.rep.rel,
                    "line": line_no,
                    "why_ranked": reason,
                    "count": group.rep.match_count,
                    "identical_copies": copies,
                }
                if args.context and lines is not None:
                    entry["context"] = _context_lines(
                        lines, line_no, args.context
                    )
                if multi:
                    entry["term"] = term.query
                entries.append(entry)
                remaining -= 1

    output = json.dumps(entries, ensure_ascii=False)
    return ToolResult(
        ok=True,
        output=output,
        truncated=len(entries) < total_matches,
    )


def _snippet_heading(group: _Group, reason: str, take_total: int) -> str:
    hit = group.rep
    heading = hit.rel + _copies_annotation(_copy_rels(group))
    heading += f"  [{reason}]"
    heading += f"  ({_plural(hit.match_count, 'match', 'matches')}"
    if take_total < hit.match_count:
        heading += f", showing first {take_total}"
    heading += ")"
    return heading


def _copies_annotation(copies: list[str]) -> str:
    count = len(copies)
    if count == 0:
        return ""
    if count == 1:
        return "  (+ 1 identical copy)"
    shape = _copy_shape(copies)
    if shape:
        return f"  (+ {count} identical copies in {shape})"
    return f"  (+ {count} identical copies)"


def _copy_shape(copies: list[str]) -> str | None:
    """Describe the common directory shape of identical copies, if uniform."""
    parts = [copy.split("/") for copy in copies]
    if len({len(p) for p in parts}) != 1:
        return None
    # Only claim a "directory shape" when the filenames agree.
    if len({p[-1] for p in parts}) != 1:
        return None
    shape: list[str] = []
    wildcard = False
    for index in range(len(parts[0])):
        values = {p[index] for p in parts}
        if len(values) == 1:
            shape.append(values.pop())
        else:
            shape.append("*")
            wildcard = True
    return "/".join(shape) if wildcard else None


def _snippet_block(
    lines: list[str],
    selected: list[int],
    context: int,
    indent: str = "",
    all_matches: list[int] | None = None,
) -> list[str]:
    selected = [line for line in selected if 1 <= line <= len(lines)]
    if not selected:
        return []

    ranges: list[tuple[int, int]] = []
    for line_no in selected:
        lo = max(1, line_no - context)
        hi = min(len(lines), line_no + context)
        if ranges and lo <= ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], max(ranges[-1][1], hi))
        else:
            ranges.append((lo, hi))

    if not ranges:
        return []

    match_set = set(all_matches if all_matches is not None else selected)
    width = len(str(max(hi for _, hi in ranges)))
    block: list[str] = []
    for lo, hi in ranges:
        for line_no in range(lo, hi + 1):
            marker = ":" if line_no in match_set else "-"
            text = lines[line_no - 1][:_MAX_SNIPPET_COLUMNS]
            block.append(f"{indent}{line_no:>{width}}{marker} {text}")
    return block


def _read_lines(path: Path, ctx: ToolContext) -> list[str] | None:
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if len(raw) > ctx.limits.max_file_bytes or b"\x00" in raw[:8192]:
        return None
    return raw.decode("utf-8", errors="replace").splitlines()


def _context_lines(
    lines: list[str], line_no: int, context: int
) -> list[str]:
    lo = max(1, line_no - context)
    hi = min(len(lines), line_no + context)
    return [
        lines[index - 1][:_MAX_SNIPPET_COLUMNS]
        for index in range(lo, hi + 1)
        if index != line_no
    ]


def _broad_warning(
    groups: list[_Group], total_matches: int, args: SmartGrepArgs
) -> str | None:
    if total_matches <= args.broad_warn_at:
        return None
    top = sorted(
        groups, key=lambda g: (-g.rep.match_count, g.rep.rel)
    )[:3]
    listing = ", ".join(
        f"{group.rep.rel} ({group.rep.match_count})" for group in top
    )
    if len(groups) > 3:
        listing += ", ..."
    return (
        f"# warning: {total_matches} matches — very broad. "
        f"Top files by count: {listing}"
    )


def _omission_footer(
    total_files: int,
    files_shown: int,
    total_matches: int,
    matches_shown: int,
    budget_trimmed: bool,
    args: SmartGrepArgs,
) -> str | None:
    omitted_files = total_files - files_shown
    omitted_matches = total_matches - matches_shown
    if budget_trimmed:
        return (
            f"# output trimmed to fit {args.max_output_tokens}-token budget "
            f"(dropped {omitted_files} files, {omitted_matches} matches)"
        )
    if omitted_files or omitted_matches:
        return (
            f"# omitted: {omitted_files} files, {omitted_matches} matches "
            f"(raise max_files/max_results or add exclude to see more)"
        )
    return None


@lru_cache(maxsize=1)
def _encoder():  # pragma: no cover - depends on optional install
    try:
        import tiktoken  # type: ignore
    except Exception:
        return None
    try:
        return tiktoken.get_encoding("cl100k_base")
    except Exception:
        return None


def _token_count(text: str) -> int:
    encoder = _encoder()
    if encoder is not None:
        try:
            return max(1, len(encoder.encode(text)))
        except Exception:
            pass
    return max(1, (len(text) + 3) // 4)


def _apply_token_budget(
    entries: list[_Entry],
    header: list[str],
    args: SmartGrepArgs,
    reserve: int = 40,
) -> tuple[list[_Entry], bool]:
    """Drop entries from the bottom until the rendering fits the budget."""
    if args.max_output_tokens is None:
        return entries, False
    header_tokens = _token_count("\n".join(header)) if header else 0
    available = args.max_output_tokens - header_tokens - reserve
    used = 0
    kept: list[_Entry] = []
    for entry in entries:
        cost = _token_count("\n".join(entry.lines))
        if used + cost > available:
            break
        kept.append(entry)
        used += cost
    return kept, len(kept) < len(entries)


def _query_repr(terms: list[str]) -> str:
    return repr(terms[0]) if len(terms) == 1 else repr(terms)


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
