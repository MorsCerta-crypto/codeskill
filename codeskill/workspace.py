'Multi-repository dependency graphs and downstream impact tracing via `catalog.yaml` and `[tool.uv.sources]`.'

import importlib, re
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
import yaml
from ._util import read_pyproject

__all__ = ["RepoNode", "WorkspaceEdge", "WorkspaceGraph", "DownstreamHit", "WorkspaceImpact", "workspace_graph", "workspace_impact"]

_DEP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*")


@dataclass
class RepoNode:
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


@dataclass
class WorkspaceEdge:
    "Directed dependency `src` depends on `dst`."
    src: str
    dst: str
    kind: str # `gh_app`, `uv_source`, `pyproject`, or `downstream_smoke`


@dataclass
class WorkspaceGraph:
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

    def __str__(self) -> str: return self.summary()
    def _repr_markdown_(self) -> str: return f"```text\n{self}\n```"


@dataclass
class DownstreamHit:
    "Affected downstream repository in a workspace impact trace."
    repo: str
    hop: int
    via: str
    kind: str
    test_cmd: str

    def __str__(self) -> str: return f"  [{self.hop}] {self.repo} ({self.kind} via {self.via}) -> {self.test_cmd}"


@dataclass
class WorkspaceImpact:
    "Combined local (`nbskill.impact`, when available) and cross-repo blast radius."
    target: str
    seed_repo: str
    downstream: list[DownstreamHit] = field(default_factory=list)
    local_impact: object | None = None
    commands: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        lines = [f"Workspace impact for `{self.target}` (seed: {self.seed_repo}, {len(self.downstream)} downstream repo(s)):"]
        if self.local_impact is not None:
            lines.append("Local impact:")
            lines.extend(f"  {ln}" for ln in str(self.local_impact).splitlines()[:15])
        if self.downstream:
            lines.append("Downstream repos:")
            lines.extend(str(h) for h in self.downstream)
        if self.commands:
            lines.append("Suggested commands:")
            lines.extend(f"  {c}" for c in self.commands)
        return "\n".join(lines)

    def _repr_markdown_(self) -> str: return f"```text\n{self}\n```"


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


def workspace_impact(
    target: str | Path, # Repo name, package/import name, path inside repo, or `repo:symbol`
    *,
    ws_root: str | Path = ".", # Workspace root containing `catalog.yaml`
    depth: int = 3, # Maximum transitive downstream hops
) -> WorkspaceImpact:
    "Trace local (`nbskill.impact`, if available) and downstream cross-repo impact with per-repo test commands."
    g = workspace_graph(ws_root)
    seed_repo, local_target = _resolve_target(g, target)
    local_imp = None
    if local_target and g.repos[seed_repo].path.is_dir():
        try:
            nb_impact = importlib.import_module("nbskill.graph").impact
            local_imp = nb_impact(local_target, scope=g.repos[seed_repo].path)
        except Exception: local_imp = None
    downstream = g.dependents(seed_repo, depth=depth)
    seed_node = g.repos[seed_repo]
    cmds = [f"(cd {seed_repo} && {seed_node.test_cmd})"]
    if local_imp is not None and (local_cmds := getattr(local_imp, "suggested_commands", None)):
        cmds = [f"(cd {seed_repo} && {c})" for c in local_cmds]
    cmds += [f"(cd {h.repo} && {h.test_cmd})" for h in downstream]
    return WorkspaceImpact(target=str(target), seed_repo=seed_repo, downstream=downstream, local_impact=local_imp, commands=cmds)
