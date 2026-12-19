'Line-to-test mapping via `coverage.py` dynamic contexts (`CoverageData.contexts_by_lineno`) and diff coverage via `diff-cover` with `lnhash` addresses.'

from .results import CodeResult

import json, os, subprocess, sys, tempfile
from dataclasses import dataclass, field
from pathlib import Path
from fastgit import Git
from ._util import git_root, line_addr, project_root, read_pyproject, rel_path, resolve_python, resolve_tool

__all__ = ["CoverageRun", "LineTests", "UncoveredLine", "DiffCoverageReport", "run_coverage", "tests_for_lines", "diff_coverage"]


@dataclass(repr=False)
class CoverageRun(CodeResult):
    "Result of running `pytest` with per-test coverage contexts."
    _tail = True
    root: str
    ok: bool
    cov_db: Path
    cov_xml: Path | None = None
    output: str = ""

    def summary(self) -> str:
        st = "OK" if self.ok else "FAILED"
        xml = f", xml={self.cov_xml.name}" if self.cov_xml and self.cov_xml.is_file() else ""
        return f"Coverage {self.root} [{st}]: db={self.cov_db.name}{xml}"

    def _text(self): return self.summary() + ('\n' + self.output if not self.ok else '')



@dataclass(repr=False)
class LineTests(CodeResult):
    "Tests that executed a target line range according to `.coverage` dynamic contexts."
    path: str
    start_line: int
    end_line: int
    tests: list[str] = field(default_factory=list)
    by_line: dict[int, list[str]] = field(default_factory=dict)

    def _text(self) -> str:
        span = f"{self.start_line}" if self.start_line == self.end_line else f"{self.start_line}-{self.end_line}"
        head = f"{self.path}:{span} -> {len(self.tests)} test(s)"
        return head if not self.tests else head + "\n" + "\n".join(f"  {t}" for t in self.tests)



@dataclass(repr=False)
class UncoveredLine(CodeResult):
    "Single changed line without test coverage, enriched with `lnhash`."
    path: str
    lineno: int
    lnhash: str = ""
    preview: str = ""

    @property
    def addr(self) -> str: return f"{self.path}:{self.lnhash}" if self.lnhash else f"{self.path}:{self.lineno}"

    def _text(self) -> str: return f"{self.addr}  {self.preview}" if self.preview else self.addr


@dataclass(repr=False)
class DiffCoverageReport(CodeResult):
    "Diff-scoped test coverage report from `diff-cover`."
    root: str
    base: str
    percent_covered: float
    total_lines: int
    uncovered: list[UncoveredLine] = field(default_factory=list)
    fail_under: float | None = None

    @property
    def ok(self) -> bool:
        if self.fail_under is not None: return self.percent_covered >= self.fail_under
        return not self.uncovered

    def summary(self) -> str:
        gate = f", fail_under={self.fail_under}%" if self.fail_under is not None else ""
        return f"{self.root} diff coverage (vs {self.base}): {self.percent_covered:.1f}% ({self.total_lines - len(self.uncovered)}/{self.total_lines} lines{gate})"

    def _text(self) -> str:
        if not self.uncovered: return self.summary()
        return self.summary() + "\n" + "\n".join(f"  {u.render(limit=None)}" for u in self.uncovered)



def _infer_package(root: Path) -> str:
    cfg = read_pyproject(root)
    fs = cfg.get("tool", {}).get("fastship", {})
    cand = fs.get("lib_path") or fs.get("lib-path") or cfg.get("project", {}).get("name", "").replace("-", "_")
    if cand and (root / cand).is_dir(): return cand
    for sub in sorted(root.iterdir()):
        if sub.is_dir() and (sub / "__init__.py").is_file() and sub.name not in ("tests", "scripts"): return sub.name
    return "."


def run_coverage(
    root: str | Path = ".", # Project directory
    *,
    package: str | None = None, # Package or path passed to `--cov` (auto-inferred if None)
    pytest_args: tuple[str, ...] | list[str] = (), # Extra arguments forwarded to pytest
    xml: bool = True, # Also write `coverage.xml` for `diff_coverage`
    python: str | Path | None = None, # Explicit Python interpreter (defaults to project `.venv` or current)
) -> CoverageRun:
    "Run `pytest --cov --cov-context=test` to record line-to-test contexts in `.coverage` (and optional `coverage.xml`)."
    proj = project_root(root)
    pkg = package or _infer_package(proj)
    py = Path(os.path.abspath(Path(python).expanduser())) if python else (resolve_python(proj) or Path(sys.executable))
    cmd = [str(py), "-m", "pytest", "-q", "-p", "pytest_cov", f"--cov={pkg}", "--cov-context=test"]
    if xml: cmd.append("--cov-report=xml")
    cmd.extend(pytest_args)
    env = {**os.environ, "PYTHONPATH": f"{proj}{os.pathsep}{os.environ['PYTHONPATH']}" if os.environ.get("PYTHONPATH") else str(proj)}
    proc = subprocess.run(cmd, cwd=proj, capture_output=True, text=True, env=env)
    if proc.returncode == 4 and ("unrecognized arguments: --cov" in proc.stderr or "No module named 'pytest_cov'" in proc.stderr):
        raise RuntimeError("`pytest-cov` is not installed in the target environment; install `codeskill[cov]` or `pytest-cov`.")
    out = (proc.stdout + "\n" + proc.stderr).strip()
    return CoverageRun(proj.name, proc.returncode == 0, proj / ".coverage", (proj / "coverage.xml") if xml else None, out)


def _clean_context(ctx: str) -> str:
    c = ctx.strip()
    if not c: return ""
    for suffix in ("|run", "|setup", "|teardown"):
        if c.endswith(suffix): return c[: -len(suffix)]
    return c


def tests_for_lines(
    path: str | Path, # Python source file to query
    start_line: int, # 1-based start line (inclusive)
    end_line: int | None = None, # 1-based end line (inclusive; defaults to `start_line`)
    *,
    cov_db: str | Path = ".coverage", # Path to `.coverage` SQLite file (relative to project root if not absolute)
) -> LineTests:
    "Return the exact `pytest` test node IDs that executed `path` lines `start_line..end_line`."
    try: from coverage import CoverageData
    except ModuleNotFoundError as e: raise RuntimeError("`coverage` is required; install `codeskill[cov]`.") from e
    target = Path(path).resolve()
    root = project_root(target)
    db = Path(cov_db)
    if not db.is_absolute(): db = (root / db) if (root / db).is_file() else db.resolve()
    if not db.is_file(): raise FileNotFoundError(f"Coverage database not found: {db}. Run `run_coverage()` first.")
    end = start_line if end_line is None else end_line
    cd = CoverageData(basename=str(db))
    cd.read()
    matched_file = next((f for f in cd.measured_files() if Path(f).resolve() == target), None)
    if matched_file is None: return LineTests(rel_path(target, root), start_line, end)
    ctx_map = cd.contexts_by_lineno(matched_file)
    by_line, all_tests = {}, set()
    for ln in range(start_line, end + 1):
        ts = sorted({c for raw in ctx_map.get(ln, ()) if (c := _clean_context(raw))})
        if ts:
            by_line[ln] = ts
            all_tests.update(ts)
    return LineTests(rel_path(target, root), start_line, end, sorted(all_tests), by_line)


def _resolve_compare_ref(groot: Path, base: str) -> str:
    g = Git(groot)
    if base != "origin/main": return base
    for cand in ("origin/main", "main", "HEAD"):
        rev = str(g.rev_parse("--verify", cand)).strip()
        if rev and not rev.startswith("fatal:"): return cand
    return base


def diff_coverage(
    root: str | Path = ".", # Project directory
    *,
    base: str = "origin/main", # Git branch or ref to compare against (falls back to `main`/`HEAD` if `origin/main` absent)
    cov_xml: str | Path = "coverage.xml", # Coverage XML path (relative to project root if not absolute)
    fail_under: float | None = None, # Optional minimum diff coverage percentage
    include_untracked: bool = False, # Include untracked files in diff coverage
) -> DiffCoverageReport:
    "Check test coverage strictly on lines changed since `base` using `diff-cover`, returning `lnhash`-addressed gaps."
    proj = project_root(root)
    groot = git_root(proj) or proj
    dc_bin = resolve_tool("diff-cover", proj)
    if not dc_bin: raise RuntimeError("`diff-cover` executable not found; install `codeskill[cov]` or `diff-cover`.")
    xml_p = Path(cov_xml) if Path(cov_xml).is_absolute() else (proj / cov_xml)
    if not xml_p.is_file(): raise FileNotFoundError(f"Coverage XML not found: {xml_p}. Run `run_coverage(xml=True)` first.")
    ref = _resolve_compare_ref(groot, base)
    with tempfile.TemporaryDirectory() as td:
        json_out = Path(td) / "diff_cover.json"
        cmd = [dc_bin, str(xml_p), f"--compare-branch={ref}", f"--format=json:{json_out}"]
        if include_untracked: cmd.append("--include-untracked")
        proc = subprocess.run(cmd, cwd=groot, capture_output=True, text=True)
        if not json_out.is_file(): raise RuntimeError(f"diff-cover failed ({proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
        data = json.loads(json_out.read_text(encoding="utf-8"))
    cache, uncovered = {}, []
    for rel, stats in sorted((data.get("src_stats") or {}).items()):
        full = (groot / rel) if (groot / rel).is_file() else (proj / rel)
        lines = full.read_text(encoding="utf-8", errors="replace").splitlines() if full.is_file() else []
        for ln in stats.get("violation_lines") or []:
            _, lh = line_addr(full, ln, cache=cache)
            prev = lines[ln - 1].strip()[:120] if 1 <= ln <= len(lines) else ""
            uncovered.append(UncoveredLine(rel_path(full, proj), int(ln), lh, prev))
    total = int(data.get("total_num_lines") or 0)
    pct = float(data.get("total_percent_covered") if total else 100.0)
    return DiffCoverageReport(proj.name, ref, pct, total, uncovered, fail_under)
