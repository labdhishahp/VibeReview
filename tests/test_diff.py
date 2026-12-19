from pathlib import Path

from vibereview.diff import parse

SAMPLE = (Path(__file__).parent / "data" / "sample.diff").read_text()


def by_path():
    return {f.path: f for f in parse(SAMPLE)}


def test_added_lines_get_new_file_numbers():
    f = by_path()["app/users.py"]
    assert f.added == {11: "    user.email = email.lower()", 12: '    password = "hunter2"', 14: "++ new comment"}
    assert f.removed == {11: "    user.email = email", 13: "-- old comment"}
    assert f.hunk_context == ["def create_user(name, email):"]


def test_numbered_patch_marks_added_and_context_lines():
    numbered = by_path()["app/users.py"].numbered
    assert "L11 +     user.email = email.lower()" in numbered
    assert "L13       db.add(user)" in numbered
    assert "L15       return user" in numbered


def test_deleted_binary_and_renamed_files():
    files = by_path()
    assert files["old.py"].deleted and not files["old.py"].added
    assert files["logo.png"].binary
    assert files["src/b.py"].added == {1: 'print("b")'}  # renamed: new path, no-newline marker ignored



def test_quoted_non_ascii_and_spaced_paths():
    diff = (
        'diff --git "a/docs/caf\\303\\251.py" "b/docs/caf\\303\\251.py"\n'
        '--- "a/docs/caf\\303\\251.py"\n+++ "b/docs/caf\\303\\251.py"\n@@ -0,0 +1 @@\n+x = 1\n'
        "diff --git a/my file.py b/my file.py\n--- a/my file.py\n+++ b/my file.py\n@@ -0,0 +1 @@\n+y = 2\n"
        'diff --git "a/img\\303\\251.png" "b/img\\303\\251.png"\nBinary files differ\n'
    )
    assert [f.path for f in parse(diff)] == ["docs/café.py", "my file.py", "imgé.png"]
