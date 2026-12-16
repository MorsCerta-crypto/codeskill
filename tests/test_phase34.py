import json, os, subprocess
from pathlib import Path
import codeskill.lsp as lsp_mod, codeskill.quality as qual_mod, codeskill.refactor as ref_mod, codeskill.testmap as tm_mod


def _git(repo: Path, *args: str):
    env = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@example.com"}
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True, env=env)


def _init_repo(tmp_path: Path, name: str) -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    return repo


def test_lsp_py_and_ipynb_and_atomic_rename(tmp_path):
    repo = _init_repo(tmp_path, "lspdemo")
    (repo / "pyproject.toml").write_text('[project]\nname = "lspdemo"\nversion = "0.1.0"\n')
    (repo / "a.py").write_text("def greet(name: str) -> str:\n    return f'hi {name}'\n")
    (repo / "b.py").write_text("from a import greet\nmsg = greet('world')\n")
    (repo / "README.md").write_text("Use `greet(name)` to say hello.\n")
    nb = dict(nbformat=4, nbformat_minor=5, metadata={}, cells=[
        dict(cell_type="markdown", id="m1", metadata={}, source=["Call `greet` below.\n"]),
        dict(cell_type="code", id="c1", metadata={}, outputs=[], execution_count=None,
            source=["from a import greet\n", "res = greet('nb')\n"])])
    nb_path = repo / "demo.ipynb"
    nb_path.write_text(json.dumps(nb))

    try:
        defs = lsp_mod.lsp_definition(repo / "b.py", 2, 7)
        assert defs and defs[0].path == "a.py" and defs[0].lineno == 1 and defs[0].lnhash.startswith("1|")

        nb_defs = lsp_mod.lsp_definition(nb_path, 2, 7, cell_id="c1")
        assert nb_defs and nb_defs[0].path == "a.py" and nb_defs[0].lineno == 1

        hov = lsp_mod.lsp_hover(nb_path, 2, 7, cell_id="c1")
        assert hov is not None and "greet" in hov.contents and "str" in hov.contents and hov.cell_id == "c1"

        refs = lsp_mod.lsp_references(repo / "a.py", 1, 5, include_declaration=True)
        ref_paths = {r.path for r in refs}
        assert {"a.py", "b.py", "demo.ipynb"} <= ref_paths
        assert any(r.path == "demo.ipynb" and r.cell_id == "c1" and r.lnhash.startswith("2|") for r in refs)

        dry = ref_mod.rename_symbol(repo / "a.py", 1, 5, "salute", dry_run=True)
        assert dry.ok and not dry.applied and dry.old_name == "greet"
        assert {"a.py", "b.py", "demo.ipynb", "README.md"} <= set(dry.files)
        assert len(dry.doc_edits) == 2
        assert "def greet(" in (repo / "a.py").read_text()

        applied = ref_mod.rename_symbol(repo / "a.py", 1, 5, "salute", dry_run=False)
        assert applied.applied
        assert "def salute(" in (repo / "a.py").read_text()
        assert "salute('world')" in (repo / "b.py").read_text()
        assert "`salute(name)`" in (repo / "README.md").read_text()
        nb_after = json.loads(nb_path.read_text())
        assert "`salute`" in "".join(nb_after["cells"][0]["source"])
        assert "salute('nb')" in "".join(nb_after["cells"][1]["source"])
    finally: assert lsp_mod.lsp_close(repo) >= 1


def test_coverage_line_map_and_diff_coverage(tmp_path):
    repo = _init_repo(tmp_path, "covdemo")
    (repo / "pyproject.toml").write_text('[project]\nname = "covdemo"\nversion = "0.1.0"\n')
    pkg = repo / "covdemo"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "mathops.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n")
    tests = repo / "tests"
    tests.mkdir()
    (tests / "test_math.py").write_text("from covdemo.mathops import add\ndef test_add(): assert add(2, 3) == 5\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    # Add an uncovered function in working tree
    (pkg / "mathops.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n\ndef sub(a: int, b: int) -> int:\n    return a - b\n")

    run = tm_mod.run_coverage(repo)
    assert run.ok and run.cov_db.is_file() and run.cov_xml and run.cov_xml.is_file()

    lt = tm_mod.tests_for_lines(pkg / "mathops.py", 2, 2)
    assert any("test_math.py::test_add" in t for t in lt.tests)

    dc = tm_mod.diff_coverage(repo, base="HEAD")
    assert not dc.ok and dc.total_lines >= 1
    assert any(u.path == "covdemo/mathops.py" and u.lineno == 5 and u.lnhash.startswith("5|") for u in dc.uncovered)


def test_boundary_check_tach_and_mutate_diff(tmp_path):
    repo = _init_repo(tmp_path, "qualdemo")
    (repo / "pyproject.toml").write_text('[project]\nname = "qualdemo"\nversion = "0.1.0"\n')
    pkg = repo / "qualdemo"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "core.py").write_text("from qualdemo.app import helper\n\ndef calc(x: int) -> int:\n    return x + helper()\n")
    (pkg / "app.py").write_text("def helper() -> int:\n    return 2\n")
    tests = repo / "tests"
    tests.mkdir()
    (tests / "test_app.py").write_text("from qualdemo.app import helper\ndef test_helper(): assert helper() == 2\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    # Without tach.toml -> graceful config_found=False
    no_cfg = qual_mod.boundary_check(repo)
    assert not no_cfg.config_found and not no_cfg.ok

    (repo / "tach.toml").write_text('source_roots = ["."]\n[[modules]]\npath = "qualdemo.core"\ndepends_on = []\n\n[[modules]]\npath = "qualdemo.app"\ndepends_on = ["qualdemo.core"]\n')
    rep = qual_mod.boundary_check(repo)
    assert rep.config_found and not rep.ok and len(rep.issues) == 1
    assert rep.issues[0].path == "qualdemo/core.py" and rep.issues[0].lineno == 1 and rep.issues[0].lnhash.startswith("1|")

    # Modify app.py with an untested branch so mutate_diff scopes to it and finds a surviving mutant
    (pkg / "app.py").write_text("def helper() -> int:\n    return 2\n\ndef bonus(x: int) -> int:\n    return x + 10\n")
    dry_m = qual_mod.mutate_diff(repo, base="HEAD", dry_run=True)
    assert dry_m.dry_run and dry_m.target_files == ["qualdemo/app.py"]

    mut = qual_mod.mutate_diff(repo, base="HEAD")
    assert mut.target_files == ["qualdemo/app.py"] and mut.total >= 1
    assert not (repo / "mutants").exists()
    assert "[tool.mutmut]" not in (repo / "pyproject.toml").read_text()
