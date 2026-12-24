"""Path mapping and folder confinement. No Ollama or Docker needed."""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import logic  # noqa: E402

posix_only = pytest.mark.skipif(os.name != "posix", reason="container paths are POSIX")


@pytest.fixture
def roots(tmp_path, monkeypatch):
    rw, outside = tmp_path / "projects", tmp_path / "outside"
    rw.mkdir()
    outside.mkdir()
    (rw / "a.txt").write_text("inside")
    (outside / "secret.txt").write_text("secret")
    pm = logic.parse_path_map(f"C:/Users/me/projects={rw}")
    monkeypatch.setattr(logic, "PATH_MAP", pm)
    monkeypatch.setattr(logic, "ROOTS", [str(rw)])
    monkeypatch.setattr(logic, "RESULTS_DIR", str(rw / "results"))
    return rw, outside


def test_parse_path_map_orders_and_normalizes():
    pm = logic.parse_path_map("C:/data=/w/data/;C:\\data\\sub\\=/w/sub;/home/me=/w/me;bad;x=relative")
    assert pm == [("C:\\data\\sub", "/w/sub"), ("/home/me", "/w/me"), ("C:\\data", "/w/data")]


@posix_only
def test_windows_and_posix_mapping(monkeypatch):
    monkeypatch.setattr(logic, "PATH_MAP", logic.parse_path_map(
        "C:\\data=/w/data;C:\\data\\sub=/w/sub;/home/me/p=/w/p"))
    assert logic.to_container_path('"c:/DATA/x/y.txt"') == "/w/data/x/y.txt"
    assert logic.to_container_path("C:\\data\\sub\\z") == "/w/sub/z"
    assert logic.to_container_path("C:\\database\\z") == "C:/database/z"
    assert logic.to_display_path("/w/data/x/y.txt") == "C:\\data\\x\\y.txt"
    assert logic.to_container_path("/home/me/p/f") == "/w/p/f"
    assert logic.to_display_path("/w/p/f") == "/home/me/p/f"


@posix_only
@pytest.mark.parametrize("path", [
    "C:\\Users\\me\\projects\\..\\outside\\secret.txt",
    "C:/Users/me/projects/../../etc/passwd",
    "/etc/passwd",
    "a.txt",
])
def test_outside_paths_are_refused(roots, path):
    with pytest.raises(ValueError):
        logic.read_text(path)


@posix_only
def test_sibling_with_same_prefix_is_refused(roots):
    rw, _ = roots
    sib = rw.parent / "projects-private"
    sib.mkdir()
    (sib / "f").write_text("x")
    with pytest.raises(ValueError):
        logic.read_text(str(sib / "f"))


@posix_only
def test_links_cannot_escape(roots):
    rw, outside = roots
    os.symlink(outside / "secret.txt", rw / "link.txt")
    os.symlink(outside, rw / "dirlink")
    for p in (rw / "link.txt", rw / "dirlink" / "secret.txt"):
        with pytest.raises(ValueError):
            logic.read_text(str(p))
    with pytest.raises(ValueError):
        logic.expand(None, str(rw / "**" / "*.txt"))
    with pytest.raises(ValueError):
        logic.writable_target(str(rw / "dirlink" / "new.txt"), "x")


@posix_only
def test_dangling_link_is_not_a_free_file_name(roots):
    rw, outside = roots
    os.symlink(outside / "not-yet", rw / "new.md")
    with pytest.raises(FileExistsError):
        logic.writable_target(str(rw / "new.md"), "new.md")


@posix_only
@pytest.mark.parametrize("pattern", ["/**", "/etc/*", "{rw}/../*", "{rw}/*/../../*"])
def test_patterns_stay_inside(roots, pattern):
    rw, _ = roots
    with pytest.raises(ValueError):
        logic.expand(None, pattern.format(rw=rw))


@posix_only
def test_pattern_inside(roots):
    rw, _ = roots
    assert logic.expand(None, "C:\\Users\\me\\projects\\*.txt") == [str(rw / "a.txt")]


def test_job_id_cannot_be_a_path(roots):
    rw, outside = roots
    (outside / "n.md").write_text("private")
    reply = json.loads(asyncio.run(logic.get_result(str(outside / "n"))))
    assert reply["status"] == "unknown" and "private" not in json.dumps(reply)


def run_write(monkeypatch, path, reply="hello", **kw):
    async def chat(*a, **k):
        if callable(reply):
            return reply()
        return reply

    async def model(*a, **k):
        return "stub"
    monkeypatch.setattr(logic, "chat", chat)
    monkeypatch.setattr(logic, "resolve_model", model)
    return json.loads(asyncio.run(logic.write_file_from_model(path, "write", **kw)))


@posix_only
def test_write_never_overwrites(roots, monkeypatch):
    rw, _ = roots
    assert run_write(monkeypatch, str(rw / "a.txt"))["status"] == "error"

    def appears_meanwhile():
        (rw / "late.txt").write_text("mine")
        return "model text"
    assert run_write(monkeypatch, str(rw / "late.txt"), appears_meanwhile)["status"] == "error"
    assert (rw / "late.txt").read_text() == "mine"


@posix_only
def test_write_needs_readable_sources_and_output(roots, monkeypatch):
    rw, _ = roots
    r = run_write(monkeypatch, str(rw / "o.txt"), source_glob=str(rw / "*.nothing"))
    assert r["status"] == "error"
    assert run_write(monkeypatch, str(rw / "o.txt"), reply="  ")["status"] == "error"
    assert not (rw / "o.txt").exists()
    assert run_write(monkeypatch, str(rw / "o.txt"), source_paths=[str(rw / "a.txt")])["status"] == "done"
    assert (rw / "o.txt").read_text() == "hello"


@posix_only
@pytest.mark.skipif(getattr(os, "geteuid", lambda: 0)() == 0, reason="root ignores permissions")
def test_read_only_folder_is_reported_first(roots):
    rw, _ = roots
    ro = rw / "ro"
    ro.mkdir(mode=0o500)
    with pytest.raises(PermissionError):
        logic.writable_target(str(ro / "f.txt"), "f")


def test_long_lines_are_split():
    parts = logic.chunk_lines("x" * 1000 + "\nshort", 100)
    assert max(len(body) for _, _, body in parts) <= 100
    assert sum(body.count("x") for _, _, body in parts) == 1000
    assert parts[0][:2] == (1, 1) and parts[-1][1] == 2


@pytest.mark.parametrize("target,reply,expected", [
    ("README.md", "```bash\npip install x\n```\n\nInstalls it.\n", None),
    ("README.md", "```bash\na\n```\ntext\n```bash\nb\n```\n", None),
    ("README.md", "```markdown\n# T\n```sh\na\n```\n```", "# T\n```sh\na\n```\n"),
    ("README.md", "```\n# T\n```", "# T\n"),
    ("run.py", "```python\nprint(1)\n```\nThis prints 1.", "print(1)\n"),
    ("run.py", "print(1)\n", None),
])
def test_only_an_outer_fence_is_removed(target, reply, expected):
    assert logic.strip_outer_fence(reply, target) == (reply if expected is None else expected)
