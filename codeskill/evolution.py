'Git churn-by-complexity hotspots and temporal co-change coupling via `fastgit` and `ruff` / Python AST.'

import ast, itertools, json, re, subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from fastgit import Git
from ._util import generated_owner_path, git_root, rel_path, resolve_tool

__all__ = ["FileHotspot", "HotspotReport", "CoupledPair", "CouplingReport", "git_hotspots", "temporal_coupling"]

_SRC_EXTS = {".py", ".rs", ".ts", ".tsx", ".js", ".mjs"}
_SKIP_NAMES = {"_modidx.py", "manifest.json", "uv.lock", "Cargo.lock", "package-lock.json", "pnpm-lock.yaml"}
_SKIP_SUFFIXES = (".min.css", ".min.js", ".map")
_RUFF_CC_RE = re.compile(r"^`(?P<sym>[^`]+)` is too complex \((?P<cc>\d+) > \d+\)$")
_BRANCH_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.With, ast.AsyncWith, ast.IfExp)


@dataclass
class FileHotspot:
    "Single file ranked by commit churn times cyclomatic complexity."
    path: str
    churn: int
    max_complexity: int
    top_symbol: str = ""
    score: int = 0

    def __str__(self) -> str:
        sym = f" ({self.top_symbol})" if self.top_symbol else ""
        return f"{self.path}: score={self.score} churn={self.churn} cc={self.max_complexity}{sym}"


@dataclass
class HotspotReport:
    "Churn-by-complexity hotspots over a git history window."
    root: str
    since: str
    hotspots: list[FileHotspot] = field(default_factory=list)

    def summary(self) -> str:
        lines = [f"{self.root} hotspots (since {self.since}, top {len(self.hotspots)}):"]
        lines.extend(f"  {h}" for h in self.hotspots)
        return "\n".join(lines)

    def __str__(self) -> str: return self.summary()
    def _repr_markdown_(self) -> str: return f"```text\n{self}\n```"


@dataclass
class CoupledPair:
    "Two files frequently modified in the same commits."
    file_a: str
    file_b: str
    cochanges: int
    commits_a: int
    commits_b: int
    ratio: float

    def __str__(self) -> str:
        return f"{self.file_a} <-> {self.file_b}: {self.cochanges} co-changes (ratio={self.ratio:.2f}, {self.commits_a}/{self.commits_b})"


@dataclass
class CouplingReport:
    "Temporal coupling pairs over a git history window."
    root: str
    since: str
    pairs: list[CoupledPair] = field(default_factory=list)
    commits_analyzed: int = 0
    commits_skipped: int = 0

    def summary(self) -> str:
        head = f"{self.root} temporal coupling (since {self.since}, {self.commits_analyzed} commits, {self.commits_skipped} bulk skipped):"
        if not self.pairs: return head + "\n  (no coupled pairs above threshold)"
        return head + "\n" + "\n".join(f"  {p}" for p in self.pairs)

    def __str__(self) -> str: return self.summary()
    def _repr_markdown_(self) -> str: return f"```text\n{self}\n```"


def _fn_complexity(node: ast.AST) -> int:
    cc = 1
    for n in ast.walk(node):
        if isinstance(n, _BRANCH_NODES): cc += 1
        elif isinstance(n, ast.BoolOp): cc += max(0, len(n.values) - 1)
        elif isinstance(n, ast.comprehension): cc += len(n.ifs)
        elif isinstance(n, ast.match_case): cc += 1
    return cc


def _ast_max_complexity(source: str) -> tuple[int, str]:
    try: tree = ast.parse(source)
    except SyntaxError: return 0, ""
    best_cc, best_sym = 0, ""
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            cc = _fn_complexity(n)
            if cc > best_cc: best_cc, best_sym = cc, n.name
    return best_cc, best_sym


def _file_ast_complexity(path: Path) -> tuple[int, str]:
    try:
        if path.suffix == ".ipynb":
            cells = json.loads(path.read_text(encoding="utf-8")).get("cells", [])
            best = (0, "")
            for c in cells:
                if c.get("cell_type") != "code": continue
                src = "\n".join(ln for ln in "".join(c.get("source", "")).splitlines() if not ln.lstrip().startswith(("%", "!")))
                cand = _ast_max_complexity(src)
                if cand[0] > best[0]: best = cand
            return best
        if path.suffix == ".py": return _ast_max_complexity(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError): return 0, ""
    return 0, ""


def _ruff_complexities(root: Path, files: list[Path]) -> dict[str, tuple]:
    py_files = [f for f in files if f.suffix in (".py", ".ipynb")]
    ruff_bin = resolve_tool("ruff", root)
    if not py_files or not ruff_bin: return {}
    cmd = [ruff_bin, "check", "--select", "C901", "--config", "lint.mccabe.max-complexity=1", "--output-format", "json", "--no-cache", *[str(f) for f in py_files]]
    proc = subprocess.run(cmd, cwd=root, capture_output=True, text=True)
    if proc.returncode not in (0, 1) or not proc.stdout.strip(): return {}
    try: items = json.loads(proc.stdout)
    except ValueError: return {}
    out = {}
    for it in items:
        m = _RUFF_CC_RE.match(it.get("message", ""))
        if not m: continue
        key = rel_path(it["filename"], root)
        cc, sym = int(m.group("cc")), m.group("sym")
        if cc > out.get(key, (0, ""))[0]: out[key] = (cc, sym)
    return out


def _is_skipped_artifact(rel: str) -> bool:
    name = Path(rel).name
    return name in _SKIP_NAMES or name.endswith(_SKIP_SUFFIXES)


def _canonical_file(rel: str, groot: Path, owner_cache: dict, map_generated: bool) -> str:
    if not map_generated: return rel
    owner = generated_owner_path(groot / rel, cache=owner_cache)
    return rel_path(owner, groot) if owner is not None else rel


def git_hotspots(
    root: str | Path = ".", # Repository directory
    *,
    since: str = "90 days", # Git `--since` window
    top: int = 15, # Maximum hotspots to return
    include_notebooks: bool = True, # Map generated `.py` exports to owning `.ipynb` and include notebooks
) -> HotspotReport:
    "Rank existing source files by `churn * max_complexity` over recent git history."
    groot = git_root(root)
    if groot is None: raise ValueError(f"Not a git repository: {root}")
    exts = _SRC_EXTS | ({".ipynb"} if include_notebooks else set())
    raw = str(Git(groot).log(f"--since={since}", "--name-only", "--pretty=format:---COMMIT---"))
    counts, owner_cache = Counter(), {}
    for block in raw.split("---COMMIT---"):
        seen = set()
        for ln in block.splitlines():
            f = ln.strip()
            if not f or _is_skipped_artifact(f): continue
            mapped = _canonical_file(f, groot, owner_cache, include_notebooks)
            if Path(mapped).suffix in exts and (groot / mapped).is_file(): seen.add(mapped)
        for f in seen: counts[f] += 1
    kept = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    candidates = kept[: max(top * 4, 60)]
    ruff_map = _ruff_complexities(groot, [groot / f for f, _ in candidates])
    rows = []
    for rel, churn in candidates:
        cc, sym = ruff_map.get(rel) or _file_ast_complexity(groot / rel)
        rows.append(FileHotspot(path=rel, churn=churn, max_complexity=cc, top_symbol=sym, score=churn * max(1, cc)))
    rows.sort(key=lambda h: (h.score, h.churn, h.max_complexity), reverse=True)
    return HotspotReport(root=groot.name, since=since, hotspots=rows[:top])


def temporal_coupling(
    root: str | Path = ".", # Repository directory
    *,
    since: str = "180 days", # Git `--since` window
    min_cochanges: int = 3, # Minimum shared commits for a pair
    min_ratio: float = 0.4, # Minimum `cochanges / min(commits_a, commits_b)`
    max_commit_files: int = 30, # Ignore bulk commits touching more files than this
    top: int = 20, # Maximum pairs to return
    include_generated: bool = False, # Include raw `# AUTOGENERATED!` export files and build assets
) -> CouplingReport:
    "Find existing file pairs that repeatedly change in the same commits (mapping Fastship exports to owning notebooks by default)."
    groot = git_root(root)
    if groot is None: raise ValueError(f"Not a git repository: {root}")
    raw = str(Git(groot).log(f"--since={since}", "--name-only", "--pretty=format:---COMMIT---"))
    file_commits, pair_commits, owner_cache = Counter(), Counter(), {}
    analyzed = skipped = 0
    for block in raw.split("---COMMIT---"):
        raw_files = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not include_generated: raw_files = [f for f in raw_files if not _is_skipped_artifact(f)]
        files = sorted({_canonical_file(f, groot, owner_cache, not include_generated) for f in raw_files})
        if len(files) < 2: continue
        if len(files) > max_commit_files:
            skipped += 1
            continue
        analyzed += 1
        for f in files: file_commits[f] += 1
        for a, b in itertools.combinations(files, 2): pair_commits[(a, b)] += 1
    pairs = []
    for (a, b), co in pair_commits.items():
        if co < min_cochanges or not ((groot / a).is_file() and (groot / b).is_file()): continue
        ca, cb = file_commits[a], file_commits[b]
        ratio = co / min(ca, cb)
        if ratio >= min_ratio: pairs.append(CoupledPair(a, b, co, ca, cb, ratio))
    pairs.sort(key=lambda p: (p.cochanges, p.ratio), reverse=True)
    return CouplingReport(root=groot.name, since=since, pairs=pairs[:top], commits_analyzed=analyzed, commits_skipped=skipped)
