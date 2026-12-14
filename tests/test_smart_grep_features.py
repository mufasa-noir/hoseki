"""Acceptance tests for the smart_grep enhancements.

Fixtures are built per the brief: byte-identical files, a 50-match file beside
a 2-match file whose name contains the query, `.log` files at depth 2, and a
canary file for the literal-vs-regex invariant. Everything else (multi-term,
broad, word, within, recursion) is added as small isolated cases.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hoseki.approval import ApprovalGate
from hoseki.audit import AuditLog
from hoseki.config import (
    CommandsConfig,
    IgnoreConfig,
    LimitsConfig,
    SandboxConfig,
    SecretsConfig,
)
from hoseki.context import ToolContext
from hoseki.jail import PathJail
from hoseki.tools.smart_grep import SmartGrepArgs, WithinRange, smart_grep


@pytest.fixture
def sgroot(tmp_path: Path) -> Path:
    root = tmp_path / "sg"
    root.mkdir()

    def write(rel: str, text: str) -> None:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    # (a) two byte-identical JSON files in different directories.
    duplicate = '{"kind": "dup-marker", "value": 7}\n'
    write("dup/a/probe.json", duplicate)
    write("dup/b/probe.json", duplicate)

    # (b) 50 matches vs. 2 matches whose filename contains the query.
    write("many/many.txt", "probe here\n" * 50)
    write("named/probe_report.txt", "probe\nprobe\n")

    # (c) three .log files at depth 2 (distinct so they do not collapse).
    for leaf in ("one", "two", "three"):
        write(f"logs/{leaf}/run.log", f"probe log {leaf}\n")

    # (d) canary fixture. The word appears, but not the bracketed literal, so
    # the literal query "[canary]" must find nothing while the regex (a
    # character class of c/a/n/r/y) matches widely.
    write("canary/canary.txt", "the canary sings\n")

    # Multi-term AND.
    write("conf/fpm-static1.conf", "pm=static\npm.max_children = 1\n")
    write("conf/other.conf", "pm=static\n")

    # Recursion boundary.
    write("nested/top.txt", "probe top\n")
    write("nested/deep/inner.txt", "probe inner\n")

    # Word boundary: plural "workers" must not match "worker".
    write("words/app.txt", "the worker runs\n")
    write("words/workers.json", '{"workers": 2}\n')

    # Absolute line numbers for the `within` case.
    lines = ["filler\n"] * 800
    lines[49] = "probe at 50\n"
    lines[704] = "probe at 705\n"
    write("ranged.txt", "".join(lines))

    return root


@pytest.fixture
def sgctx(sgroot: Path, tmp_path: Path) -> ToolContext:
    audit = AuditLog(tmp_path / "audit.jsonl")
    gate = ApprovalGate(audit=audit)
    gate.set_auto_for_tests(True)
    return ToolContext(
        jail=PathJail(sgroot),
        limits=LimitsConfig(),
        secrets=SecretsConfig(),
        audit=audit,
        approval=gate,
        commands=CommandsConfig(),
        sandbox=SandboxConfig(mode="refuse"),
        ignore=IgnoreConfig(),
    )


def run(ctx: ToolContext, **kwargs):
    return smart_grep(SmartGrepArgs(**kwargs), ctx)


# ------------------------------------------------------------------ P0: sort


def test_sort_count_puts_densest_file_first(sgctx):
    r = run(sgctx, query="probe", path=".", sort="count")
    assert r.output.index("many/many.txt") < r.output.index("probe_report.txt")


def test_sort_relevance_keeps_filename_first(sgctx):
    r = run(sgctx, query="probe", path=".", sort="relevance")
    assert r.output.index("probe_report.txt") < r.output.index("many/many.txt")


def test_sort_path_is_lexical(sgctx):
    r = run(sgctx, query="probe", path="logs", mode="count", sort="path")
    paths = [
        line.split(":")[0]
        for line in r.output.splitlines()
        if "  [density]" in line
    ]
    assert len(paths) == 3
    assert paths == sorted(paths)


def test_files_mode_ignores_sort(sgctx):
    a = run(sgctx, query="probe", path=".", mode="files", sort="path")
    b = run(sgctx, query="probe", path=".", mode="files",
            sort="relevance")
    assert a.output == b.output


# ------------------------------------------------------- P0: identical files


def test_identical_files_collapse(sgctx):
    r = run(sgctx, query="dup-marker", path="dup")
    assert r.output.count("identical copy") == 1
    assert "(+ 1 identical copy)" in r.output
    # One entry only, reported at the lexically first path.
    assert "dup/a/probe.json" in r.output


def test_identical_files_collapse_in_count_mode(sgctx):
    r = run(sgctx, query="dup-marker", path="dup", mode="count")
    lines = [line for line in r.output.splitlines() if "probe.json" in line]
    assert len(lines) == 1
    assert "(+1)" in lines[0]


# -------------------------------------------------------------- P0: omission


def test_omission_footer_when_clipped(sgctx):
    r = run(sgctx, query="probe", path=".", max_files=1)
    assert r.truncated
    assert "# omitted:" in r.output
    assert "files," in r.output and "matches" in r.output


def test_no_footer_when_nothing_clipped(sgctx):
    r = run(sgctx, query="dup-marker", path="dup/a/probe.json")
    assert "# omitted:" not in r.output
    assert not r.truncated


def test_files_mode_reports_omission(sgctx):
    r = run(sgctx, query="probe", path=".", mode="files", max_files=1)
    assert r.truncated
    assert "# omitted:" in r.output


# ----------------------------------------------------------- P0: broad query


def test_broad_query_warning(sgctx, sgroot):
    (sgroot / "bulk").mkdir()
    (sgroot / "bulk" / "big.txt").write_text(
        "probe\n" * 250, encoding="utf-8"
    )
    r = run(sgctx, query="probe", path=".")
    assert "# warning:" in r.output
    assert "very broad" in r.output
    assert "bulk/big.txt (250)" in r.output
    # Results are still present.
    assert "many/many.txt" in r.output


def test_broad_warning_threshold_is_configurable(sgctx):
    r = run(sgctx, query="probe", path=".", broad_warn_at=10)
    assert "# warning:" in r.output


# ------------------------------------------------------------ P1: multi-term


def test_multi_term_is_and(sgctx):
    r = run(sgctx, query=["pm=static", "max_children"], path=".")
    assert "fpm-static1.conf" in r.output
    assert "other.conf" not in r.output
    assert "# pm=static" in r.output
    assert "max_children" in r.output


# --------------------------------------------------------------- P1: exclude


def test_exclude_wins_over_glob(sgctx):
    r = run(sgctx, query="probe", path=".", glob="*", exclude=["*.log"])
    assert ".log" not in r.output


def test_exclude_directory_subtree(sgctx):
    r = run(sgctx, query="probe", path=".", exclude=["logs/**"])
    assert ".log" not in r.output


# -------------------------------------------------------- P1: ranking reason


def test_ranking_reason_tokens(sgctx):
    r = run(sgctx, query="probe", path=".")
    assert "[name]" in r.output      # named/probe_report.txt
    assert "[density]" in r.output   # many/many.txt


def test_count_mode_reason_is_density(sgctx):
    r = run(sgctx, query="probe", path=".", mode="count")
    rows = [
        line for line in r.output.splitlines()
        if "  [density]" in line
    ]
    assert rows
    assert all(line.endswith("[density]") for line in rows)


# -------------------------------------------------------- P1: output budget


def test_output_budget_trims_and_reports(sgctx):
    r = run(sgctx, query="probe", path=".", max_output_tokens=100)
    assert r.truncated
    assert "# output trimmed to fit 100-token budget" in r.output
    assert "dropped" in r.output


# ------------------------------------------------------------- P2: json mode


def test_json_mode_one_entry_per_match(sgctx):
    r = run(
        sgctx,
        query="probe",
        path="named/probe_report.txt",
        mode="json",
        context=0,
    )
    data = json.loads(r.output)
    assert isinstance(data, list)
    assert len(data) == 2
    for entry in data:
        assert entry["path"] == "named/probe_report.txt"
        assert entry["line"] in (1, 2)
        assert entry["count"] == 2
        assert entry["identical_copies"] == 0
        assert entry["why_ranked"] in ("name", "path", "density")
        assert "context" not in entry


def test_json_mode_includes_context_when_requested(sgctx):
    r = run(
        sgctx,
        query="probe",
        path="named/probe_report.txt",
        mode="json",
        context=1,
    )
    data = json.loads(r.output)
    assert all("context" in entry for entry in data)


# ---------------------------------------------------------- P2: within range


def test_within_line_range_uses_absolute_lines(sgctx):
    r = run(
        sgctx,
        query="probe",
        within=WithinRange(path="ranged.txt", start_line=700, end_line=760),
    )
    assert "705:" in r.output
    assert "probe at 705" in r.output
    assert "50:" not in r.output
    assert "probe at 50" not in r.output


# ------------------------------------------------------ P2: newer_than filter


def test_newer_than_skips_old_files(sgctx, sgroot):
    import os

    old = sgroot / "ranged.txt"
    ancient = 946_684_800  # 2000-01-01T00:00:00Z
    os.utime(old, (ancient, ancient))
    r = run(
        sgctx,
        query="probe",
        path="ranged.txt",
        newer_than="2026-01-01T00:00:00Z",
    )
    assert r.output == "(no matches)"


# ---------------------------------------------------------- P2: word boundary


def test_word_requires_token_boundaries(sgctx):
    r = run(sgctx, query="worker", path="words", mode="files", word=True)
    assert "app.txt" in r.output
    assert "workers.json" not in r.output


# ------------------------------------------------------ P2: explicit recursion


def test_recursive_false_stays_top_level(sgctx):
    r = run(sgctx, query="probe", path="nested", recursive=False)
    assert "top.txt" in r.output
    assert "inner.txt" not in r.output


# ------------------------------------------------------------- regressions


def test_literal_canary_has_no_matches(sgctx):
    r = run(sgctx, query="[canary]", path=".", regex=False)
    assert r.output == "(no matches)"


def test_regex_canary_matches(sgctx):
    r = run(sgctx, query="[canary]", path=".", regex=True)
    assert r.output != "(no matches)"
    assert "canary/canary.txt" in r.output


def test_regex_and_literal_agree_on_plain_query(sgctx):
    literal = run(sgctx, query="dup-marker", path=".", mode="files")
    regex = run(sgctx, query="dup-marker", path=".", mode="files",
                regex=True)
    assert literal.output.splitlines() == regex.output.splitlines()
