'Architectural boundary enforcement via `tach check` and diff-targeted mutation testing via `mutmut`.'

import json, re, shutil, subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from ._util import changed_files_and_lines, git_root, line_addr, project_root, read_pyproject, rel_path, resolve_tool

__all__ = ["BoundaryIssue", "BoundaryReport", "boundary_check", "MutantHit", "MutationReport", "mutate_diff"]

_MUTANT_LINE_RE = re.compile(r"^\s*(?P<name>[\w.]+__mutmut_\d+):\s*(?P<status>.+?)\s*$")
_DIFF_FILE_RE = re.compile(r"^\+\+\+\s+(.+?)\s*$", re.M)
_DIFF_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", re.M)


@dataclass
class BoundaryIssue:
    "Single architectural boundary or interface violation reported by `tach check`."
    path: str
    lineno: int
    kind: str
    message: str
    severity: str = "Error"
    lnhash: str = ""

    @property
    def addr(self) -> str: return f"{self.path}:{self.lnhash}" if self.lnhash else f"{self.path}:{self.lineno}"

    def __str__(self) -> str: return f"{self.addr} [{self.severity}:{self.kind}] {self.message}"


@dataclass
class BoundaryReport:
    "Result of `boundary_check` via `tach check`."
    root: str
    issues: list[BoundaryIssue] = field(default_factory=list)
    config_found: bool = True
    message: str = ""

    @property
    def ok(self) -> bool: return self.config_found and not self.issues

    def summary(self) -> str:
        if not self.config_found: return f"{self.root} boundaries: {self.message}"
        head = f"{self.root} boundaries: {len(self.issues)} violation(s)"
        if not self.issues: return head
        by_kind = Counter(i.kind for i in self.issues).most_common(8)
        return head + "\n  kinds: " + ", ".join(f"{k} ({n})" for k, n in by_kind)

    def __str__(self) -> str:
        if not self.issues: return self.summary()
        return self.summary() + "\n" + "\n".join(f"  {i}" for i in self.issues)

    def _repr_markdown_(self) -> str: return f"```text\n{self}\n```"


@dataclass
class MutantHit:
    "Single non-killed mutant reported by `mutmut`."
    name: str
    status: str
    path: str = ""
    lineno: int = 0
    lnhash: str = ""
    diff: str = ""

    @property
    def addr(self) -> str:
        if not self.path: return self.name
        return f"{self.path}:{self.lnhash}" if self.lnhash else f"{self.path}:{self.lineno}"

    def __str__(self) -> str: return f"{self.addr} [{self.status}] {self.name}"


@dataclass
class MutationReport:
    "Diff-targeted mutation testing report via `mutmut`."
    root: str
    base: str
    target_files: list[str] = field(default_factory=list)
    total: int = 0
    killed: int = 0
    survived: list[MutantHit] = field(default_factory=list)
    other: list[MutantHit] = field(default_factory=list)
    dry_run: bool = False

    @property
    def ok(self) -> bool: return not self.survived

    @property
    def score(self) -> float: return 100.0 if not self.total else (100.0 * self.killed / self.total)

    def summary(self) -> str:
        if self.dry_run: return f"{self.root} mutate_diff (dry_run, vs {self.base}): {len(self.target_files)} target file(s): {', '.join(self.target_files)}"
        if not self.target_files: return f"{self.root} mutate_diff (vs {self.base}): no changed `.py` target files"
        return f"{self.root} mutate_diff (vs {self.base}): score={self.score:.1f}% ({self.killed}/{self.total} killed, {len(self.survived)} survived, {len(self.other)} other)"

    def __str__(self) -> str:
        lines = [self.summary()]
        for m in self.survived:
            lines.append(f"  {m}")
            if m.diff: lines.extend(f"    {ln}" for ln in m.diff.splitlines()[:8])
        for m in self.other[:10]: lines.append(f"  {m}")
        return "\n".join(lines)

    def _repr_markdown_(self) -> str: return f"```text\n{self}\n```"


def _format_tach_detail(details: dict) -> tuple[str, str]:
    inner = details.get("Code") or details.get("Configuration") or details
    if not isinstance(inner, dict) or not inner: return "BoundaryViolation", str(details)
    kind, body = next(iter(inner.items()))
    if isinstance(body, dict):
        if "dependency" in body and "usage_module" in body:
            return kind, f"`{body['usage_module']}` imports undeclared `{body['dependency']}` (from `{body.get('definition_module', '?')}`)"
        return kind, ", ".join(f"{k}={v}" for k, v in body.items())
    return kind, str(body)


def boundary_check(
    root: str | Path = ".", # Project directory containing `tach.toml`
    *,
    exact: bool = False, # Also flag unused declared dependencies (`--exact`)
    exclude: tuple[str, ...] | list[str] = (), # Comma-separated paths to exclude
) -> BoundaryReport:
    "Check architectural module boundaries and interfaces via `tach check --output json`, enriched with `lnhash`."
    proj = project_root(root)
    if not (proj / "tach.toml").is_file():
        return BoundaryReport(proj.name, [], config_found=False, message="No `tach.toml` found; initialize with `tach mod` or create `tach.toml`.")
    tach_bin = resolve_tool("tach", proj)
    if not tach_bin: raise RuntimeError("`tach` executable not found; install `codeskill[quality]` or `tach`.")
    cmd = [tach_bin, "check", "--output", "json"]
    if exact: cmd.append("--exact")
    if exclude: cmd += ["-e", ",".join(exclude)]
    proc = subprocess.run(cmd, cwd=proj, capture_output=True, text=True)
    if proc.returncode not in (0, 1): raise RuntimeError(f"tach check failed ({proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
    raw = json.loads(proc.stdout) if proc.stdout.strip() else []
    cache, issues = {}, []
    for item in raw:
        loc = item.get("Located") or item
        fpath, ln = str(loc.get("file_path", "")), int(loc.get("line_number") or 0)
        kind, msg = _format_tach_detail(loc.get("details") or {})
        full = proj / fpath if fpath else proj
        _, lh = line_addr(full, ln, cache=cache) if (fpath and ln > 0) else ("", "")
        issues.append(BoundaryIssue(rel_path(full, proj) if fpath else "", ln, kind, msg, str(loc.get("severity", "Error")), lh))
    return BoundaryReport(proj.name, issues, True)


def _py_rel_to_module(rel: str) -> str:
    p = Path(rel)
    parts = list(p.with_suffix("").parts)
    if parts and parts[-1] == "__init__": parts = parts[:-1]
    return ".".join(parts)


def _parse_mutmut_show(show_out: str, root: Path, cache: dict) -> tuple[str, int, str, str]:
    mf, mh = _DIFF_FILE_RE.search(show_out), _DIFF_HUNK_RE.search(show_out)
    fpath = mf.group(1).strip() if mf else ""
    ln = int(mh.group(1)) if mh else 0
    full = root / fpath if fpath else root
    _, lh = line_addr(full, ln, cache=cache) if (fpath and ln > 0 and full.is_file()) else ("", "")
    diff_lines = [l for l in show_out.splitlines() if not l.startswith("# ")]
    return (rel_path(full, root) if fpath else ""), ln, lh, "\n".join(diff_lines).strip()


def _select_mutation_targets(proj: Path, base: str, paths) -> list[str]:
    if paths is not None:
        raw = [paths] if isinstance(paths, (str, Path)) else list(paths)
        return sorted({rel_path((proj / p) if not Path(p).is_absolute() else Path(p), proj) for p in raw})
    groot = git_root(proj)
    if groot is None: return []
    changed, _, _ = changed_files_and_lines(groot, base)
    if not changed: return []
    out = []
    for grel in sorted(changed):
        full = groot / grel
        if not full.is_file() or full.suffix != ".py" or full.name == "_modidx.py": continue
        rel = rel_path(full, proj)
        if rel.startswith(("tests/", "test_", "..")): continue
        out.append(rel)
    return out


def mutate_diff(
    root: str | Path = ".", # Project directory
    *,
    base: str = "HEAD", # Git ref for selecting changed `.py` files
    paths: str | Path | list[str | Path] | None = None, # Explicit `.py` file(s) to mutate instead of git diff
    max_mutants: int = 30, # Cap inspected/reported non-killed mutants for concise output
    dry_run: bool = False, # Only report which files would be mutated without running `mutmut`
    keep_cache: bool = False, # Keep generated `mutants/` directory after the run
) -> MutationReport:
    "Run `mutmut` strictly on `.py` files changed since `base` (or explicit `paths`), returning surviving mutants with `lnhash`."
    proj = project_root(root)
    targets = _select_mutation_targets(proj, base, paths)
    if dry_run or not targets: return MutationReport(proj.name, base, targets, dry_run=dry_run)
    mut_bin = resolve_tool("mutmut", proj)
    if not mut_bin: raise RuntimeError("`mutmut` executable not found; install `codeskill[quality]` or `mutmut`.")
    selectors = [f"{m}.*" for t in targets if (m := _py_rel_to_module(t))]
    pp = proj / "pyproject.toml"
    orig_pp = pp.read_text(encoding="utf-8") if pp.is_file() else None
    had_mutmut_cfg = "mutmut" in (read_pyproject(proj).get("tool") or {})
    had_mutants_dir = (proj / "mutants").exists()
    try:
        if not had_mutmut_cfg:
            src_arr = json.dumps(targets)
            extra = f"\n[tool.mutmut]\nsource_paths = {src_arr}\n"
            pp.write_text((orig_pp or "") + extra, encoding="utf-8")
        proc = subprocess.run([mut_bin, "run", *selectors], cwd=proj, capture_output=True, text=True)
        if proc.returncode not in (0, 1, 2):
            raise RuntimeError(f"mutmut run failed ({proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
        res_proc = subprocess.run([mut_bin, "results", "--all", "true"], cwd=proj, capture_output=True, text=True)
        cache, survived, other, total, killed = {}, [], [], 0, 0
        for ln in res_proc.stdout.splitlines():
            m = _MUTANT_LINE_RE.match(ln)
            if not m: continue
            name, status = m.group("name"), m.group("status").strip().lower()
            total += 1
            if status == "killed": killed += 1
            elif status == "survived":
                if len(survived) < max_mutants:
                    sp = subprocess.run([mut_bin, "show", name], cwd=proj, capture_output=True, text=True)
                    fpath, lno, lh, diff = _parse_mutmut_show(sp.stdout, proj, cache)
                    survived.append(MutantHit(name, status, fpath, lno, lh, diff))
            elif len(other) < max_mutants: other.append(MutantHit(name, status))
        return MutationReport(proj.name, base, targets, total, killed, survived, other)
    finally:
        if not had_mutmut_cfg:
            if orig_pp is None: pp.unlink(missing_ok=True)
            else: pp.write_text(orig_pp, encoding="utf-8")
        if not keep_cache and not had_mutants_dir: shutil.rmtree(proj / "mutants", ignore_errors=True)
