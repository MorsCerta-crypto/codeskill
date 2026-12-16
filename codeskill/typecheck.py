'Fast `.py` and `.ipynb` type diagnostics via `ty check` with `lnhash` addresses and diff/baseline filtering.'

import os, re, subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from ._util import changed_files_and_lines, git_root, line_addr, project_root, rel_path, resolve_python, resolve_tool

__all__ = ["TypeIssue", "TypeReport", "type_check"]

_NB_LINE_RE = re.compile(
    r"^(?P<path>.+?\.ipynb):cell (?P<cell>\d+):(?P<line>\d+):(?P<col>\d+): (?P<sev>error|warning|info)\[(?P<rule>[^\]]+)\] (?P<msg>.*)$")
_PY_LINE_RE = re.compile(r"^(?P<path>.+?):(?P<line>\d+):(?P<col>\d+): (?P<sev>error|warning|info)\[(?P<rule>[^\]]+)\] (?P<msg>.*)$")


@dataclass
class TypeIssue:
    "Single diagnostic reported by `ty check`, enriched with `exhash`-compatible `lnhash`."
    path: str
    lineno: int
    col: int
    severity: str
    rule: str
    message: str
    cell_id: str = ""
    cell_idx: int | None = None
    lnhash: str = ""

    @property
    def addr(self) -> str:
        loc = f"{self.path}#{self.cell_id}" if self.cell_id else self.path
        return f"{loc}:{self.lnhash}" if self.lnhash else f"{loc}:{self.lineno}"

    def __str__(self) -> str: return f"{self.addr} [{self.severity}:{self.rule}] {self.message}"


@dataclass
class TypeReport:
    "Result of `type_check`, separating active (in-diff/baseline) diagnostics from legacy counts."
    scope: str
    issues: list[TypeIssue] = field(default_factory=list)
    total_issues: int = 0
    filtered_out: int = 0
    since: str | None = None
    baseline: str | None = None
    all_issues: list[TypeIssue] = field(default_factory=list, repr=False)

    @property
    def ok(self) -> bool: return not self.issues

    def summary(
        self,
        include_legacy: bool = True, # Include breakdown of filtered legacy diagnostics
    ) -> str:
        mode = f"baseline={self.baseline}" if self.baseline else (f"since={self.since}" if self.since else "all")
        head = f"{self.scope} ({mode}): {len(self.issues)} active"
        if self.filtered_out: head += f", {self.filtered_out} legacy filtered ({self.total_issues} total)"
        lines = [head]
        if self.issues:
            by_rule = Counter(i.rule for i in self.issues).most_common(10)
            by_file = Counter(i.path for i in self.issues).most_common(10)
            lines.append("  active rules: " + ", ".join(f"{r} ({n})" for r, n in by_rule))
            lines.append("  active files: " + ", ".join(f"{f} ({n})" for f, n in by_file))
        if include_legacy and self.filtered_out:
            active_set = {id(i) for i in self.issues}
            legacy = [i for i in self.all_issues if id(i) not in active_set]
            by_rule = Counter(i.rule for i in legacy).most_common(8)
            lines.append("  legacy rules: " + ", ".join(f"{r} ({n})" for r, n in by_rule))
        return "\n".join(lines)

    def __str__(self) -> str:
        head = self.summary(include_legacy=False)
        if not self.issues: return head
        return head + "\n" + "\n".join(f"  {i}" for i in self.issues)

    def _repr_markdown_(self) -> str: return f"```text\n{self}\n```"


def _parse_ty_line(line: str, cwd: Path, root: Path, cache: dict | None = None) -> TypeIssue | None:
    m, is_nb = _NB_LINE_RE.match(line), True
    if not m: m, is_nb = _PY_LINE_RE.match(line), False
    if not m: return None
    raw_path = Path(m.group("path"))
    full = raw_path if raw_path.is_absolute() else (cwd / raw_path).resolve()
    lineno, col = int(m.group("line")), int(m.group("col"))
    cell_no = int(m.group("cell")) if is_nb else None
    cid, lh = line_addr(full, lineno, cell_no=cell_no, cache=cache)
    return TypeIssue(path=rel_path(full, root), lineno=lineno, col=col, severity=m.group("sev"), rule=m.group("rule"),
        message=m.group("msg"), cell_id=cid, cell_idx=cell_no, lnhash=lh)


def _filter_by_diff(issues: list[TypeIssue], root: Path, groot: Path, since: str) -> tuple[list, str | None]:
    changed, lines_map, untracked = changed_files_and_lines(groot, since)
    if changed is None: return issues, None
    kept = []
    for iss in issues:
        grel = rel_path(root / iss.path, groot)
        if grel not in changed: continue
        if grel in untracked or grel.endswith(".ipynb") or iss.lineno in lines_map.get(grel, ()): kept.append(iss)
    return kept, since


def type_check(
    path: str | Path = ".", # File, notebook, or directory to check
    *,
    since: str | None = "HEAD", # Git ref for diff filtering (None checks all)
    baseline: str | Path | None = None, # Path to `ty` JSON baseline file
    all_issues: bool = False, # Report all diagnostics without diff filtering
    python: str | Path | None = None, # Explicit project Python interpreter for `ty`
    update_baseline: bool = False, # Update `baseline` file via `ty --update-baseline`
) -> TypeReport:
    "Run `ty check` on `.py` and `.ipynb` files, returning `lnhash`-enriched diagnostics filtered by git diff or baseline by default."
    target = Path(path).resolve()
    root = project_root(target)
    ty_bin = resolve_tool("ty", root)
    if not ty_bin: raise RuntimeError("`ty` executable not found; install with `uv tool install ty` or add `ty` to the environment.")
    py = Path(os.path.abspath(Path(python).expanduser())) if python else resolve_python(root)
    cmd = [ty_bin, "check", "--output-format", "concise", "--project", str(root)]
    if py: cmd += ["--python", str(py)]
    if baseline: cmd += ["--baseline", str(Path(baseline).resolve())]
    if update_baseline:
        if not baseline: raise ValueError("`update_baseline=True` requires `baseline` path.")
        cmd.append("--update-baseline")
    else: cmd.append("--exit-zero")
    cmd.append(str(target))
    proc = subprocess.run(cmd, cwd=root, capture_output=True, text=True)
    if proc.returncode not in (0, 1): raise RuntimeError(f"ty check failed ({proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
    file_cache = {}
    parsed = [iss for ln in proc.stdout.splitlines() if (iss := _parse_ty_line(ln, root, root, file_cache)) is not None]
    eff_since = None if (all_issues or baseline is not None) else since
    active = parsed
    if eff_since:
        groot = git_root(target)
        if groot is not None: active, eff_since = _filter_by_diff(parsed, root, groot, eff_since)
        else: eff_since = None
    return TypeReport(scope=rel_path(target, root) if target != root else root.name, issues=active, total_issues=len(parsed),
        filtered_out=len(parsed) - len(active), since=eff_since, baseline=str(baseline) if baseline else None, all_issues=parsed)
