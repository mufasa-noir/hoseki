from __future__ import annotations

import pytest

from hoseki.errors import JailError, SecretDenied, ToolError
from hoseki.tools.find_files import FindFilesArgs, find_files
from hoseki.tools.grep import GrepArgs, grep
from hoseki.tools.list_dir import ListDirArgs, list_dir
from hoseki.tools.read_file import ReadFileArgs, read_file
from hoseki.tools.smart_grep import SmartGrepArgs, smart_grep


# ---------------------------------------------------------------- list_dir

def test_list_dir_root(ctx):
    r = list_dir(ListDirArgs(path=".", depth=1), ctx)
    assert r.ok
    assert "src/" in r.output
    assert "README.md" in r.output


def test_list_dir_missing(ctx):
    with pytest.raises(ToolError):
        list_dir(ListDirArgs(path="nope"), ctx)


def test_list_dir_skip_secrets(ctx):
    r = list_dir(ListDirArgs(path="."), ctx)
    # .env and id_rsa are hidden by the secrets policy
    assert "hidden by secrets policy" in r.output


def test_list_dir_shows_symlink_target(ctx, workspace):
    (workspace / "alias.py").symlink_to(workspace / "src" / "app.py")
    r = list_dir(ListDirArgs(path="."), ctx)
    assert "alias.py@ -> src/app.py" in r.output


# --------------------------------------------------------------- read_file

def test_read_file_range(ctx):
    r = read_file(ReadFileArgs(path="src/app.py", start_line=1, end_line=3), ctx)
    assert r.ok
    assert "1  import os" in r.output
    assert "3  def main():" in r.output


def test_read_file_missing(ctx):
    with pytest.raises(ToolError):
        read_file(ReadFileArgs(path="nope.py"), ctx)


def test_read_file_binary_refused(ctx, workspace):
    (workspace / "bin.dat").write_bytes(b"\x00\x01\x02")
    with pytest.raises(ToolError):
        read_file(ReadFileArgs(path="bin.dat"), ctx)


def test_read_file_secret_denied(ctx):
    with pytest.raises(SecretDenied):
        read_file(ReadFileArgs(path=".env"), ctx)


def test_read_file_escape_denied(ctx):
    with pytest.raises(JailError):
        read_file(ReadFileArgs(path="../etc/passwd"), ctx)


# --------------------------------------------------------------------- grep

def test_grep_finds_todo(ctx):
    r = grep(GrepArgs(pattern="TODO", path="."), ctx)
    assert r.ok
    assert "src/app.py" in r.output


def test_grep_skips_ignored(ctx):
    (ctx.jail.root / "node_modules" / "lib.js").write_text("// TODO\n")
    r = grep(GrepArgs(pattern="TODO", path="."), ctx)
    assert "node_modules" not in r.output


def test_grep_bad_regex(ctx):
    with pytest.raises(ToolError):
        grep(GrepArgs(pattern="(", path="."), ctx)


# -------------------------------------------------------------- smart_grep

def test_smart_grep_is_registered():
    from hoseki.tools import TOOLS

    assert "smart_grep" in TOOLS


def test_smart_grep_literal_case_insensitive(ctx):
    r = smart_grep(SmartGrepArgs(query="todo", path="."), ctx)
    assert r.ok
    assert "src/app.py" in r.output
    assert "# TODO: add args" in r.output


def test_smart_grep_is_literal_by_default(ctx, workspace):
    (workspace / "literal.txt").write_text("a.b\naxb\n")
    r = smart_grep(
        SmartGrepArgs(query="a.b", path=".", glob="*.txt", context=0), ctx
    )
    assert "a.b" in r.output
    assert "axb" not in r.output


def test_smart_grep_case_sensitive(ctx):
    r = smart_grep(
        SmartGrepArgs(query="todo", path=".", case_sensitive=True), ctx
    )
    assert r.output == "(no matches)"


def test_smart_grep_regex_mode(ctx):
    r = smart_grep(
        SmartGrepArgs(query=r"def \w+", path="src", regex=True), ctx
    )
    assert "def main" in r.output
    assert "def add" in r.output


def test_smart_grep_whole_word(ctx, workspace):
    (workspace / "words.txt").write_text("foo\nfoo_bar\n")
    r = smart_grep(
        SmartGrepArgs(
            query="foo", path="words.txt", whole_word=True, context=0
        ),
        ctx,
    )
    assert "1: foo" in r.output
    assert "foo_bar" not in r.output


def test_smart_grep_includes_context(ctx):
    r = smart_grep(
        SmartGrepArgs(query="TODO", path="src/app.py", context=1), ctx
    )
    assert "4-     print('hello')" in r.output
    assert "5:     # TODO: add args" in r.output


def test_smart_grep_files_mode_returns_paths_only(ctx):
    r = smart_grep(SmartGrepArgs(query="TODO", path=".", mode="files"), ctx)
    assert r.output.strip() == "src/app.py"


def test_smart_grep_count_mode(ctx):
    r = smart_grep(SmartGrepArgs(query="TODO", path=".", mode="count"), ctx)
    assert "src/app.py:1" in r.output


def test_smart_grep_ranks_filename_hits_first(ctx, workspace):
    (workspace / "auth.py").write_text("auth\n")
    (workspace / "other.py").write_text("auth\n" * 5)
    r = smart_grep(
        SmartGrepArgs(query="auth", path=".", glob="*.py", context=0), ctx
    )
    assert r.output.index("auth.py") < r.output.index("other.py")


def test_smart_grep_ranks_definition_hits_first(ctx, workspace):
    (workspace / "defs.py").write_text("def widget():\n    pass\n")
    (workspace / "uses.py").write_text("widget\n" * 10)
    r = smart_grep(
        SmartGrepArgs(query="widget", path=".", glob="*.py", context=0), ctx
    )
    assert r.output.index("defs.py") < r.output.index("uses.py")


def test_smart_grep_skips_ignored_and_secret_paths(ctx, workspace):
    (workspace / "node_modules" / "lib.js").write_text("needle\n")
    (workspace / ".env").write_text("SUPER_SECRET=needle\n")
    r = smart_grep(SmartGrepArgs(query="needle", path="."), ctx)
    assert r.output == "(no matches)"


def test_smart_grep_respect_ignore_false(ctx, workspace):
    (workspace / "node_modules" / "lib.js").write_text("needle\n")
    r = smart_grep(
        SmartGrepArgs(query="needle", path=".", respect_ignore=False), ctx
    )
    assert "node_modules/lib.js" in r.output


def test_smart_grep_glob_filter(ctx, workspace):
    (workspace / "notes.md").write_text("needle\n")
    (workspace / "code.py").write_text("needle\n")
    r = smart_grep(
        SmartGrepArgs(query="needle", path=".", glob="*.md"), ctx
    )
    assert "notes.md" in r.output
    assert "code.py" not in r.output


def test_smart_grep_truncates_at_max_files(ctx, workspace):
    for i in range(3):
        # Distinct contents: byte-identical files now collapse into one
        # entry, which would defeat the point of this truncation test.
        (workspace / f"hit{i}.py").write_text(f"needle {i}\n")
    r = smart_grep(
        SmartGrepArgs(
            query="needle", path=".", glob="hit*.py", max_files=1
        ),
        ctx,
    )
    assert r.truncated
    assert "showing 1 match in 1 file" in r.output
    assert "hit0.py" in r.output
    assert "hit1.py" not in r.output


def test_smart_grep_truncates_per_file(ctx, workspace):
    (workspace / "many.py").write_text("needle\n" * 5)
    r = smart_grep(
        SmartGrepArgs(
            query="needle",
            path="many.py",
            context=0,
            max_matches_per_file=2,
        ),
        ctx,
    )
    assert r.truncated
    assert "showing first 2" in r.output


def test_smart_grep_python_fallback(ctx, monkeypatch):
    import importlib

    sg = importlib.import_module("hoseki.tools.smart_grep")
    monkeypatch.setattr(sg.shutil, "which", lambda _name: None)
    r = smart_grep(SmartGrepArgs(query="TODO", path="."), ctx)
    assert "src/app.py" in r.output


def test_smart_grep_missing_path(ctx):
    with pytest.raises(ToolError):
        smart_grep(SmartGrepArgs(query="x", path="nope"), ctx)


def test_smart_grep_bad_regex(ctx):
    with pytest.raises(ToolError):
        smart_grep(SmartGrepArgs(query="(", regex=True), ctx)


def test_smart_grep_rejects_blank_query(ctx):
    with pytest.raises(ToolError):
        smart_grep(SmartGrepArgs(query="   "), ctx)


def test_smart_grep_rejects_multiline_query(ctx):
    with pytest.raises(ToolError):
        smart_grep(SmartGrepArgs(query="a\nb"), ctx)


# -------------------------------------------------------------- find_files

def test_find_files_py(ctx):
    r = find_files(FindFilesArgs(glob="**/*.py", path="."), ctx)
    assert r.ok
    assert "src/app.py" in r.output
    assert "src/util.py" in r.output


def test_find_files_skips_node_modules(ctx):
    r = find_files(FindFilesArgs(glob="**/*.js", path="."), ctx)
    assert "node_modules" not in r.output