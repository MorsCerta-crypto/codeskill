'Public API breaking-change detection between Git revisions via `griffe` with Fastship stale-export checks.'

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
import griffe
from fastgit import Git
from ._util import generated_owner_path, git_root, line_addr, project_root, read_pyproject, rel_path, strip_ansi

__all__ = ["ApiChange", "ApiDiffReport", "api_diff"]


@dataclass
class ApiChange:
    "Single public API breaking change detected by `griffe`."
    kind: str
    object_path: str
    location: str
    lineno: int
    lnhash: str = ""
    old_value: str = ""
    new_value: str = ""
    explanation: str = ""

    @property
    def addr(self) -> str:
        if self.lnhash: return f"{self.location}:{self.lnhash}"
        return f"{self.location}:{self.lineno}" if self.lineno else self.location

    def __str__(self) -> str:
        detail = f" ({self.old_value} -> {self.new_value})" if self.old_value or self.new_value else ""
        return f"{self.addr} [{self.kind}] {self.object_path}{detail}"


@dataclass
class ApiDiffReport:
    "Public API breaking-change report comparing two revisions."
    package: str
    base: str
    head: str
    changes: list[ApiChange] = field(default_factory=list)
    stale_exports: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool: return not self.changes and not self.stale_exports

    def summary(self) -> str:
        head = f"{self.package} ({self.base}..{self.head}): {len(self.changes)} breaking change(s)"
        if self.stale_exports: head += f", {len(self.stale_exports)} stale export(s)"
        lines = [head]
        if self.stale_exports: lines.append("  stale exports: " + ", ".join(self.stale_exports))
        if self.changes:
            by_kind = Counter(c.kind for c in self.changes).most_common(10)
            lines.append("  kinds: " + ", ".join(f"{k} ({n})" for k, n in by_kind))
        return "\n".join(lines)

    def __str__(self) -> str:
        lines = [self.summary()]
        lines.extend(f"  {c}" for c in self.changes)
        return "\n".join(lines)

    def _repr_markdown_(self) -> str: return f"```text\n{self}\n```"


def _resolve_package(pkg_or_path: str | Path) -> tuple[Path, str]:
    p = Path(pkg_or_path)
    if p.exists():
        p = p.resolve()
        root = project_root(p)
        if p.is_dir() and (p / "__init__.py").is_file() and p != root: return root, p.name
        cfg = read_pyproject(root)
        fs = cfg.get("tool", {}).get("fastship", {})
        cand = fs.get("lib_path") or fs.get("lib-path") or cfg.get("project", {}).get("name", "").replace("-", "_")
        if cand and (root / cand / "__init__.py").is_file(): return root, cand
        for sub in sorted(root.iterdir()):
            if sub.is_dir() and (sub / "__init__.py").is_file() and sub.name not in ("tests", "scripts"): return root, sub.name
        raise ValueError(f"Could not resolve Python package under {root}.")
    root = project_root(Path.cwd())
    pkg = str(pkg_or_path).replace("-", "_")
    if (root / pkg / "__init__.py").is_file(): return root, pkg
    raise FileNotFoundError(f"Package `{pkg_or_path}` not found under {root}.")


def _git_dirty_paths(g: Git) -> set[str]:
    out = set()
    for ln in str(g.status("--porcelain")).splitlines():
        if len(ln) > 3: out.add(ln[3:].strip().split(" -> ")[-1])
    return out


def _find_stale_exports(repo: Path, pkg_name: str) -> list[str]:
    pkg_dir = repo / pkg_name
    if not pkg_dir.is_dir(): return []
    groot = git_root(repo)
    g = Git(groot) if groot is not None else None
    dirty = _git_dirty_paths(g) if g is not None else set()
    stale = []
    for py in sorted(pkg_dir.rglob("*.py")):
        nb = generated_owner_path(py)
        if nb is None: continue
        py_rel, nb_rel = rel_path(py, repo), rel_path(nb, repo)
        if g is not None and groot is not None:
            g_py, g_nb = rel_path(py, groot), rel_path(nb, groot)
            if g_nb in dirty and g_py not in dirty: stale.append(f"{py_rel} (uncommitted edits in {nb_rel})")
        elif nb.stat().st_mtime > py.stat().st_mtime + 1.0: stale.append(f"{py_rel} (older than {nb_rel})")
    return stale


def _breakage_location(br, repo: Path) -> tuple[str, int]:
    obj = br.obj
    target = obj.parent if (getattr(obj, "is_alias", False) and obj.parent is not None) else obj
    fp = getattr(target, "relative_filepath", None) or getattr(target, "filepath", None)
    if isinstance(fp, list): fp = fp[0] if fp else None
    loc = rel_path(fp, repo) if isinstance(fp, Path) and fp.is_absolute() else (fp.as_posix() if isinstance(fp, Path) else str(fp or obj.path))
    if br.kind is griffe.BreakageKind.OBJECT_REMOVED: return loc, 0
    ln = getattr(obj, "alias_lineno", None) if getattr(obj, "is_alias", False) else getattr(obj, "lineno", None)
    return loc, int(ln or 0)


def api_diff(
    pkg_or_path: str | Path = ".", # Package directory, repo root, or package name
    *,
    base: str = "main", # Baseline git ref
    head: str | None = None, # Target git ref (`None` inspects current working tree)
    allow_stale_export: bool = False, # Skip Fastship notebook-vs-export freshness check
) -> ApiDiffReport:
    "Detect public API breaking changes between `base` and `head` (or working tree) using `griffe`."
    repo, pkg = _resolve_package(pkg_or_path)
    stale = [] if (allow_stale_export or head is not None) else _find_stale_exports(repo, pkg)
    old_obj = griffe.load_git(pkg, ref=base, repo=repo)
    new_obj = griffe.load_git(pkg, ref=head, repo=repo) if head is not None else griffe.load(pkg, search_paths=[repo])
    changes, file_cache = [], {}
    for br in griffe.find_breaking_changes(old_obj, new_obj):
        loc, lineno = _breakage_location(br, repo)
        full = (repo / loc) if not Path(loc).is_absolute() else Path(loc)
        _, lh = line_addr(full, lineno, cache=file_cache) if (head is None and lineno > 0 and full.is_file()) else ("", "")
        changes.append(ApiChange(kind=br.kind.value, object_path=br.obj.path, location=loc, lineno=lineno, lnhash=lh,
            old_value=str(br.old_value), new_value=str(br.new_value), explanation=strip_ansi(br.explain())))
    return ApiDiffReport(package=pkg, base=base, head=head or "WORKTREE", changes=changes, stale_exports=stale)
