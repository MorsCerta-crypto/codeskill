'Multi-repository dependency graphs and downstream impact tracing via `catalog.yaml` and `[tool.uv.sources]`.'

from .results import CodeResult

import importlib, json, re
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
import yaml
from ._util import read_pyproject
from .lsp import LspLocation, lsp_references

__all__ = ["RepoNode", "WorkspaceEdge", "WorkspaceGraph", "DownstreamHit", "WorkspaceImpact", "workspace_graph", "workspace_impact"]

_DEP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*")


@dataclass(repr=False)
class RepoNode(CodeResult):
    "Metadata for one repository in a multi-repo workspace."
    name: str
    path: Path
    kind: str = "unknown"
    ci_kind: str = "python"
    packages: list[str] = field(default_factory=list)
    imports: list[str] = field(default_factory=list)
    test_cmd: str = "pytest -q"
    rollout_wave: int | None = None
    public: bool = False

    def _text(self): return f'{self.name} ({self.kind}): {self.path}'


@dataclass(repr=False)
class WorkspaceEdge(CodeResult):
    "Directed dependency `src` depends on `dst`."
    src: str
    dst: str
    kind: str # `gh_app`, `uv_source`, `pyproject`, or `downstream_smoke`

    def _text(self): return f'{self.src} depends on {self.dst} ({self.kind})'


@dataclass(repr=False)
class WorkspaceGraph(CodeResult):
    "Multi-repository dependency graph built from `catalog.yaml` and local `pyproject.toml` files."
    ws_root: Path
    repos: dict[str, RepoNode] = field(default_factory=dict)
    edges: list[WorkspaceEdge] = field(default_factory=list)

    def dependencies(self, repo: str) -> list[str]: return sorted({e.dst for e in self.edges if e.src == repo})

    def dependents(self, repo: str, depth: int = 3) -> list["DownstreamHit"]:
        rev = {}
        for e in self.edges: rev.setdefault(e.dst, []).append(e)
        seen, q, hits = {repo}, deque([(repo, 0, [])]), []
        while q:
            cur, hop, chain = q.popleft()
            if hop >= depth: continue
            for e in sorted(rev.get(cur, []), key=lambda x: (x.src, x.kind)):
                if e.src in seen: continue
                seen.add(e.src)
                node = self.repos.get(e.src)
                new_chain = [*chain, cur]
                hits.append(DownstreamHit(e.src, hop + 1, " -> ".join(new_chain), e.kind, node.test_cmd if node else "pytest -q"))
                q.append((e.src, hop + 1, new_chain))
        return hits

    def to_mermaid(self) -> str:
        lines = ["flowchart LR"]
        for e in sorted({(e.src, e.dst) for e in self.edges}):
            s, d = e[0].replace("-", "_"), e[1].replace("-", "_")
            lines.append(f'    {s}["{e[0]}"] --> {d}["{e[1]}"]')
        return "\n".join(lines)

    def summary(self) -> str:
        rev_counts = {}
        for e in self.edges: rev_counts[e.dst] = rev_counts.get(e.dst, 0) + 1
        hubs = sorted(rev_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
        lines = [f"Workspace {self.ws_root.name}: {len(self.repos)} repos, {len(self.edges)} dependency edges"]
        if hubs: lines.append("  top hubs: " + ", ".join(f"{r} ({n} dependents)" for r, n in hubs))
        return "\n".join(lines)

    def _text(self) -> str: return self.summary()


@dataclass(repr=False)
class DownstreamHit(CodeResult):
    "Affected downstream repository in a workspace impact trace."
    repo: str
    hop: int
    via: str
    kind: str
    test_cmd: str

    def _text(self) -> str: return f"  [{self.hop}] {self.repo} ({self.kind} via {self.via}) -> {self.test_cmd}"


@dataclass(repr=False)
class WorkspaceImpact(CodeResult):
    "Combined local (`nbskill.impact` + optional LSP references) and cross-repo blast radius."
    target: str
    seed_repo: str
    downstream: list[DownstreamHit] = field(default_factory=list)
    local_impact: object | None = None
    local_refs: list[LspLocation] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)

    def _text(self) -> str:
        lines = [f"Workspace impact for `{self.target}` (seed: {self.seed_repo}, {len(self.downstream)} downstream repo(s)):"]
        if self.local_refs:
            lines.append(f"Local LSP references ({len(self.local_refs)}):")
            lines.extend(f"  {r.render(limit=None)}" for r in self.local_refs)
        elif self.local_impact is not None:
            lines.append("Local impact:")
            lines.extend(f"  {ln}" for ln in str(self.local_impact).splitlines())
        if self.downstream:
            lines.append("Downstream repos:")
            lines.extend(h.render(limit=None) for h in self.downstream)
        if self.commands:
            lines.append("Suggested commands:")
            lines.extend(f"  {c}" for c in self.commands)
        return "\n".join(lines)



def _find_workspace_root(ws_root: str | Path) -> Path:
    p = Path(ws_root).resolve()
    start = p if p.is_dir() else p.parent
    for cand in (start, *start.parents):
        if (cand / "catalog.yaml").is_file(): return cand
    return start


def _repo_test_cmd(repo_dir: Path, ci: dict) -> str:
    if ci.get("test_cmd"): return str(ci["test_cmd"])
    if (repo_dir / "tools" / "local_tests.py").is_file(): return "uv run --no-project python tools/local_tests.py"
    ci_kind = ci.get("kind", "")
    if ci_kind == "rust" or ((repo_dir / "Cargo.toml").is_file() and not (repo_dir / "ship").is_dir()): return "cargo test"
    if ci_kind == "fastship" and ci.get("run_ship_test", True): return "ship-test"
    if (repo_dir / "ship").is_dir() and ci.get("run_ship_test", True): return "ship-test"
    extra = (ci.get("pytest_args") or "").strip()
    if extra: return f"pytest {extra}" if "-q" in extra.split() else f"pytest -q {extra}"
    return "pytest -q"


def _norm_pkg(name: str) -> str: return re.sub(r"[-_.]+", "-", name).lower()


def _parse_dep_names(cfg: dict) -> set[str]:
    raw = list(cfg.get("project", {}).get("dependencies", []))
    for vals in cfg.get("project", {}).get("optional-dependencies", {}).values(): raw.extend(vals)
    for vals in cfg.get("dependency-groups", {}).values(): raw.extend(v for v in vals if isinstance(v, str))
    out = set()
    for item in raw:
        if m := _DEP_NAME_RE.match(item.strip()): out.add(_norm_pkg(m.group(0)))
    return out


def _catalog_nodes(root: Path, raw_repos: dict) -> tuple[dict, dict]:
    repos, pkg_to_repo = {}, {}
    for name, info in raw_repos.items():
        rdir, ci = root / name, info.get("ci") or {}
        pkgs = [p["name"] for p in (info.get("packages") or []) if p.get("name")]
        imps = [i for p in (info.get("packages") or []) for i in (p.get("imports") or [])]
        if info.get("package"): pkgs.append(info["package"])
        node = RepoNode(name=name, path=rdir, kind=info.get("kind", "unknown"), ci_kind=ci.get("kind", "python"),
            packages=sorted(set(pkgs)), imports=sorted(set(imps)), test_cmd=_repo_test_cmd(rdir, ci),
            rollout_wave=info.get("rollout_wave"), public=bool(info.get("public")))
        repos[name] = node
        pkg_to_repo[_norm_pkg(name)] = name
        for p in node.packages: pkg_to_repo[_norm_pkg(p)] = name
    return repos, pkg_to_repo


def _add_local_nodes(root: Path, repos: dict, pkg_to_repo: dict):
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith(".") or child.name in repos or not (child / "pyproject.toml").is_file(): continue
        pname = read_pyproject(child).get("project", {}).get("name", child.name)
        cmd = _repo_test_cmd(child, {})
        repos[child.name] = RepoNode(name=child.name, path=child, packages=[pname], imports=[pname.replace("-", "_")], test_cmd=cmd)
        pkg_to_repo[_norm_pkg(child.name)] = pkg_to_repo[_norm_pkg(pname)] = child.name


def _catalog_edges(raw_repos: dict, repos: dict) -> list[WorkspaceEdge]:
    out = []
    for name, info in raw_repos.items():
        ci = info.get("ci") or {}
        for dep in (ci.get("gh_app_repositories") or "").split(","):
            if dep.strip() in repos and dep.strip() != name: out.append(WorkspaceEdge(name, dep.strip(), "gh_app"))
        for smk in (ci.get("downstream_smoke_repos") or "").split(","):
            if smk.strip() in repos and smk.strip() != name: out.append(WorkspaceEdge(smk.strip(), name, "downstream_smoke"))
    return out


def _pyproject_edges(root: Path, repos: dict, pkg_to_repo: dict) -> list[WorkspaceEdge]:
    out = []
    for name, node in repos.items():
        if not node.path.is_dir(): continue
        cfg = read_pyproject(node.path)
        for src_cfg in cfg.get("tool", {}).get("uv", {}).get("sources", {}).values():
            if not isinstance(src_cfg, dict) or not src_cfg.get("path"): continue
            target_dir = (node.path / src_cfg["path"]).resolve()
            if target_dir.parent == root and target_dir.name in repos and target_dir.name != name:
                out.append(WorkspaceEdge(name, target_dir.name, "uv_source"))
        for dep_pkg in _parse_dep_names(cfg):
            dst = pkg_to_repo.get(dep_pkg)
            if dst and dst != name: out.append(WorkspaceEdge(name, dst, "pyproject"))
    return out


def _collect_edges(root: Path, raw_repos: dict, repos: dict, pkg_to_repo: dict) -> list[WorkspaceEdge]:
    seen, out = set(), []
    for e in _catalog_edges(raw_repos, repos) + _pyproject_edges(root, repos, pkg_to_repo):
        key = (e.src, e.dst, e.kind)
        if key not in seen:
            seen.add(key)
            out.append(e)
    return out


def workspace_graph(
    ws_root: str | Path = ".", # Workspace root containing `catalog.yaml` (or a subdirectory inside it)
) -> WorkspaceGraph:
    "Build multi-repo dependency graph from `catalog.yaml`, `[tool.uv.sources]`, and `pyproject.toml` dependencies."
    root = _find_workspace_root(ws_root)
    cat_path = root / "catalog.yaml"
    cat = yaml.safe_load(cat_path.read_text(encoding="utf-8")) if cat_path.is_file() else {}
    raw_repos = cat.get("repositories", {}) or {}
    repos, pkg_to_repo = _catalog_nodes(root, raw_repos)
    _add_local_nodes(root, repos, pkg_to_repo)
    return WorkspaceGraph(ws_root=root, repos=repos, edges=_collect_edges(root, raw_repos, repos, pkg_to_repo))


def _resolve_target(g: WorkspaceGraph, target: str | Path) -> tuple[str, str | None]:
    raw = str(target).strip()
    if ":" in raw and not Path(raw).exists():
        repo_part, sym = raw.split(":", 1)
        if repo_part in g.repos: return repo_part, sym
    if raw in g.repos: return raw, None
    norm = _norm_pkg(raw)
    for name, node in g.repos.items():
        if norm in {_norm_pkg(p) for p in node.packages} or raw in node.imports: return name, None
        if any(raw.startswith(imp + ".") for imp in node.imports): return name, raw
    p = Path(raw)
    full = p.resolve() if p.is_absolute() else (g.ws_root / p).resolve()
    if full.exists():
        try:
            rel = full.relative_to(g.ws_root)
            if rel.parts and rel.parts[0] in g.repos:
                sub = Path(*rel.parts[1:]).as_posix() if len(rel.parts) > 1 else None
                return rel.parts[0], sub
        except ValueError: pass
    raise KeyError(f"Could not match target `{target}` to any repository in {g.ws_root}.")


def _symbol_col(file_path: Path, cell_id: str, lineno: int, name: str) -> int:
    try:
        if cell_id and file_path.suffix == ".ipynb":
            cells = json.loads(file_path.read_text(encoding="utf-8")).get("cells", [])
            src = next(("".join(c.get("source", "")) for i, c in enumerate(cells) if str(c.get("id") or f"cell-{i}") == cell_id), "")
        else: src = file_path.read_text(encoding="utf-8", errors="replace")
        lines = src.splitlines()
        if 1 <= lineno <= len(lines) and (m := re.search(rf"\b{re.escape(name)}\b", lines[lineno - 1])): return m.start() + 1
    except (OSError, ValueError): pass
    return 1


def _exported_symbol_loc(seed_path: Path, mod: str, name: str) -> tuple[Path, int, int] | None:
    if not mod: return None
    parts = mod.split(".")
    cands = [seed_path.joinpath(*parts).with_suffix(".py"), seed_path.joinpath(*parts, "__init__.py")]
    rx = re.compile(rf"^\s*(?:async\s+def|def|class)\s+({re.escape(name)})\b")
    for fp in cands:
        if not fp.is_file(): continue
        for ln_no, ln in enumerate(fp.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if m := rx.match(ln): return fp, ln_no, m.start(1) + 1
    return None


def _collect_seed_refs(seed_path: Path, syms: list) -> list[LspLocation]:
    refs, seen = [], set()
    for s in syms[:3]:
        queries = []
        if exp := _exported_symbol_loc(seed_path, getattr(s, "module", ""), s.name): queries.append((*exp, None))
        if (fp := seed_path / s.node_id).is_file(): queries.append((fp, s.lineno, _symbol_col(fp, s.cell_id, s.lineno, s.name), s.cell_id or None))
        for qpath, qln, qcol, qcid in queries:
            try: found = lsp_references(qpath, qln, qcol, cell_id=qcid, include_declaration=True)
            except Exception: continue
            for r in found:
                if (key := (r.path, r.cell_id, r.lineno, r.col)) not in seen:
                    seen.add(key)
                    refs.append(r)
    return refs


def _refine_symbol_impact(seed_path: Path, local_target: str, local_imp) -> tuple[list, list]:
    if local_imp is None or (seed_path / local_target).exists(): return [], []
    seeds = getattr(local_imp, "seeds", None) or []
    if not seeds: return [], []
    try: g = importlib.import_module("nbskill.graph").nb_graph(seed_path)
    except Exception: return [], []
    syms = [g.symbols[s] for s in seeds if s in g.symbols and g.symbols[s].lineno > 0]
    if not syms: return [], []
    refs = _collect_seed_refs(seed_path, syms)
    if not refs: return [], []
    seed_nbs = {s.node_id for s in syms if s.node_id.endswith(".ipynb")}
    nbs = sorted(seed_nbs | {r.path for r in refs if r.path.endswith(".ipynb")})
    tests = sorted({r.path for r in refs if r.path.endswith(".py") and (Path(r.path).name.startswith("test_") or r.path.startswith("tests/"))})
    cmds = ([f"ship-test --file-re '({'|'.join(re.escape(Path(n).name) for n in nbs)})'"] if nbs else []) + (["pytest -q " + " ".join(tests[:10])] if tests else [])
    return refs, cmds


def workspace_impact(
    target: str | Path, # Repo name, package/import name, path inside repo, or `repo:symbol`
    *,
    ws_root: str | Path = ".", # Workspace root containing `catalog.yaml`
    depth: int = 3, # Maximum transitive downstream hops
    precise: bool = True, # Refine symbol targets with `lsp_references` when available
) -> WorkspaceImpact:
    "Trace local (`nbskill.impact` + optional LSP references) and downstream cross-repo impact with per-repo test commands."
    g = workspace_graph(ws_root)
    seed_repo, local_target = _resolve_target(g, target)
    local_imp, local_refs, precise_cmds = None, [], []
    if local_target and g.repos[seed_repo].path.is_dir():
        try:
            nb_impact = importlib.import_module("nbskill.graph").impact
            local_imp = nb_impact(local_target, scope=g.repos[seed_repo].path)
        except Exception: local_imp = None
        if precise: local_refs, precise_cmds = _refine_symbol_impact(g.repos[seed_repo].path, local_target, local_imp)
    downstream = g.dependents(seed_repo, depth=depth)
    seed_node = g.repos[seed_repo]
    cmds = [f"(cd {seed_repo} && {seed_node.test_cmd})"]
    if precise_cmds: cmds = [f"(cd {seed_repo} && {c})" for c in precise_cmds]
    elif local_imp is not None and (local_cmds := getattr(local_imp, "suggested_commands", None)):
        cmds = [f"(cd {seed_repo} && {c})" for c in local_cmds]
    cmds += [f"(cd {h.repo} && {h.test_cmd})" for h in downstream]
    return WorkspaceImpact(target=str(target), seed_repo=seed_repo, downstream=downstream, local_impact=local_imp,
        local_refs=local_refs, commands=cmds)
