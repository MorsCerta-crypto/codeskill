'Fast `.py` and `.ipynb` type diagnostics via `ty check` with `lnhash` addresses and diff/baseline filtering.'

from .results import CodeResult

import ast, json, os, re, subprocess
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, urlparse
from ._util import changed_files_and_lines, generated_owner_path, git_root, line_addr, project_root, read_pyproject, rel_path, resolve_python, resolve_tool
from .lsp import _SKIP_DIRS

__all__ = ["TypeIssue", "TypeReport", "type_check"]

_NB_LINE_RE = re.compile(
    r"^(?P<path>.+?\.ipynb):cell (?P<cell>\d+):(?P<line>\d+):(?P<col>\d+): (?P<sev>error|warning|info)\[(?P<rule>[^\]]+)\] (?P<msg>.*)$")
_PY_LINE_RE = re.compile(r"^(?P<path>.+?):(?P<line>\d+):(?P<col>\d+): (?P<sev>error|warning|info)\[(?P<rule>[^\]]+)\] (?P<msg>.*)$")
_TY_MISSING_ATTR_RE = re.compile(r"(?:Object of type|Class) `(?P<cls>[A-Za-z_]\w*)` has no attribute `(?P<attr>[A-Za-z_]\w*)`")
_TY_UNION_ATTR_RE = re.compile(r"Attribute `(?P<attr>[A-Za-z_]\w*)` is not defined on `(?P<cls>[A-Za-z_]\w*)`")
_TY_ARG_FN_RE = re.compile(r"Argument to function `(?P<fn>[A-Za-z_]\w*)` is incorrect:")
_TY_UNRESOLVED_IMP_RE = re.compile(r"Cannot resolve imported module `(?P<mod>\.+[A-Za-z0-9_.]*)`")
_NB_DEFAULT_EXP_RE = re.compile(r"^\s*#\|\s*default_exp\s+([A-Za-z0-9_.]+)", re.M)
_NB_EXPORT_RE = re.compile(r"^\s*#\|\s*export[isd]?\b", re.M)
_NB_EVAL_FALSE_RE = re.compile(r"^\s*#\|\s*(?:eval\s*:\s*false|skip-execution(?:\s*:\s*true)?)\b", re.M | re.I)
_IMP_TOP_RE = re.compile(r"^\s*(?:from|import)\s+([A-Za-z_]\w*)", re.M)
_FASTHTML_TAGS = frozenset("""A Abbr Address Area Article Aside Audio B Base Bdi Bdo Blockquote Body Br Button Canvas Caption Cite Code Col
Colgroup Data Datalist Dd Del Details Dfn Dialog Div Dl Dt Em Embed Fieldset Figcaption Figure Footer Form
H1 H2 H3 H4 H5 H6 Head Header Hgroup Hr Html I Iframe Img Input Ins Kbd Label Legend Li Link Main Map Mark
Menu Meta Meter Nav Noscript Object Ol Optgroup Option Output P Picture Pre Progress Q Rp Rt Ruby S Samp
Script Search Section Select Slot Small Source Span Strong Style Sub Summary Sup Svg Table Tbody Td Template
Textarea Tfoot Th Thead Time Title Tr Track U Ul Var Video Wbr Path G Circle Rect Line Polygon Polyline Use
Symbol Defs Text Tspan ClipPath LinearGradient RadialGradient Stop Filter Mask Pattern ForeignObject""".split())


@dataclass(repr=False)
class TypeIssue(CodeResult):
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

    def _text(self) -> str: return f"{self.addr} [{self.severity}:{self.rule}] {self.message}"


@dataclass(repr=False)
class TypeReport(CodeResult):
    "Result of `type_check`, separating active (in-diff/baseline) diagnostics from legacy counts."
    scope: str
    issues: list[TypeIssue] = field(default_factory=list)
    total_issues: int = 0
    filtered_out: int = 0
    noise_filtered: int = 0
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
        if self.noise_filtered: head += f" [{self.noise_filtered} framework/duplicate noise hidden]"
        lines = [head]
        if include_legacy and self.filtered_out:
            active_set = {id(i) for i in self.issues}
            legacy = [i for i in self.all_issues if id(i) not in active_set]
            by_rule = Counter(i.rule for i in legacy).most_common(8)
            lines.append("  legacy rules: " + ", ".join(f"{r} ({n})" for r, n in by_rule))
        return "\n".join(lines)

    def _text(self) -> str:
        head = self.summary(include_legacy=False)
        if not self.issues: return head
        return head + "\n" + "\n".join(f"  {i.render(limit=None)}" for i in self.issues)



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


def _ann_names(node: ast.AST | None) -> list[str]:
    if isinstance(node, ast.Name): return [node.id]
    if isinstance(node, ast.Attribute): return [node.attr]
    if isinstance(node, ast.Tuple): return [n for el in node.elts for n in _ann_names(el)]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr): return _ann_names(node.left) + _ann_names(node.right)
    return []


def _patch_targets(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    targets = []
    for dec in node.decorator_list:
        dname = dec.id if isinstance(dec, ast.Name) else (dec.func.id if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Name) else "")
        if dname == "patch" and node.args.args: targets.extend(_ann_names(node.args.args[0].annotation))
        elif dname == "patch_to" and isinstance(dec, ast.Call) and dec.args: targets.extend(_ann_names(dec.args[0]))
    return targets


def _editable_info(py: Path | None) -> tuple[list, list]:
    if py is None: return [], []
    venv = py.parent.parent
    sp_dirs = [d for d in (*sorted(venv.glob("lib/python*/site-packages")), venv / "Lib" / "site-packages") if d.is_dir()]
    extra, roots = [], list(sp_dirs)
    for sp in sp_dirs:
        pth = {Path(s).resolve() for p in sp.glob("*.pth") for ln in p.read_text(encoding="utf-8", errors="replace").splitlines()
            if (s := ln.strip()) and not s.startswith(("#", "import "))}
        roots.extend(d for d in sorted(pth) if d.is_dir())
        for du in sorted(sp.glob("*.dist-info/direct_url.json")):
            try: info = json.loads(du.read_text(encoding="utf-8"))
            except (OSError, ValueError): continue
            if not (info.get("dir_info") or {}).get("editable") or not str(info.get("url", "")).startswith("file://"): continue
            base = Path(unquote(urlparse(info["url"]).path)).resolve()
            src, tl = base / "src", du.parent / "top_level.txt"
            tops = [t.strip() for t in tl.read_text(encoding="utf-8").splitlines() if t.strip()] if tl.is_file() else []
            sroot = src if src.is_dir() and any((src / t).exists() or (src / f"{t}.py").is_file() for t in tops) else base
            if sroot.is_dir():
                roots.append(sroot)
                if sroot not in pth and sroot not in extra: extra.append(sroot)
    return extra, list(dict.fromkeys(roots))


def _scan_patch_src(src: str, out: set, bases: dict):
    if "@patch" not in src and "class " not in src: return
    try: tree = ast.parse(src)
    except SyntaxError: return
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for cls in _patch_targets(node): out.add((cls, node.name))
        elif isinstance(node, ast.ClassDef) and node.bases:
            bases.setdefault(node.name, set()).update(b for el in node.bases for b in _ann_names(el))


@lru_cache(maxsize=256)
def _cached_pkg_patches(pkg_path: Path) -> tuple[frozenset, tuple]:
    out, bases = set(), {}
    for p in ([pkg_path] if pkg_path.is_file() else pkg_path.rglob("*.py")):
        try: _scan_patch_src(p.read_text(encoding="utf-8", errors="replace"), out, bases)
        except OSError: continue
    return frozenset(out), tuple((k, frozenset(v)) for k, v in bases.items())


def _collect_patched_attrs(root: Path, cfg: dict, issues: list[TypeIssue], search_roots: list[Path]) -> set:
    out, bases, owner_cache = set(), {}, {}
    for cur, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
        for f in files:
            p = Path(cur) / f
            try:
                if f.endswith(".ipynb"):
                    for c in json.loads(p.read_text(encoding="utf-8")).get("cells", []):
                        if c.get("cell_type") == "code": _scan_patch_src("".join(c.get("source", "")), out, bases)
                elif f.endswith(".py") and generated_owner_path(p, cache=owner_cache) is None:
                    _scan_patch_src(p.read_text(encoding="utf-8", errors="replace"), out, bases)
            except (OSError, ValueError): continue
    if search_roots:
        pkgs = {re.split(r"[<>=!~;\[\s]", d, maxsplit=1)[0].strip().replace("-", "_") for d in cfg.get("project", {}).get("dependencies", [])}
        for rel in {i.path for i in issues if i.rule in ("missing-attribute", "missing-union-attribute")}:
            try:
                raw = (root / rel).read_text(encoding="utf-8", errors="replace")
                txt = "\n".join("".join(c.get("source", "")) for c in json.loads(raw).get("cells", []) if c.get("cell_type") == "code") if rel.endswith(".ipynb") else raw
                pkgs.update(_IMP_TOP_RE.findall(txt))
            except (OSError, ValueError): continue
        root_res = root.resolve()
        for nm in sorted(pkgs - {""}):
            for sr in search_roots:
                if sr.resolve() == root_res: continue
                cand = sr / nm if (sr / nm).is_dir() else (sr / f"{nm}.py" if (sr / f"{nm}.py").is_file() else None)
                if cand is None: continue
                p_out, p_bases = _cached_pkg_patches(cand.resolve())
                out.update(p_out)
                for k, v in p_bases: bases.setdefault(k, set()).update(v)
                break
    by_cls = {}
    for cls, attr in out: by_cls.setdefault(cls, set()).add(attr)
    for cls in list(bases):
        seen, stack = set(), list(bases[cls])
        while stack:
            if (b := stack.pop()) in seen: continue
            seen.add(b)
            for attr in by_cls.get(b, ()): out.add((cls, attr))
            stack.extend(bases.get(b, ()))
    return out


def _nb_cell_info(nb_path: Path, cache: dict) -> tuple[str, list]:
    if nb_path in cache: return cache[nb_path]
    try: nb = json.loads(nb_path.read_text(encoding="utf-8"))
    except (OSError, ValueError): nb = {}
    default_exp, cells = "", []
    nb_eval_f = str(((nb.get("metadata") or {}).get("nbdev") or {}).get("eval", "")).lower() == "false"
    for c in nb.get("cells", []):
        if c.get("cell_type") != "code": cells.append((False, False))
        else:
            src, cm = "".join(c.get("source", "")), (c.get("metadata") or {}).get("nbdev") or {}
            if not default_exp and (m := _NB_DEFAULT_EXP_RE.search(src)): default_exp = m.group(1)
            is_exp = bool(_NB_EXPORT_RE.search(src)) or str(cm.get("export", "")).lower() not in ("", "false", "0", "none")
            eval_f = (nb_eval_f or bool(_NB_EVAL_FALSE_RE.search(src)) or str(cm.get("eval", "")).lower() == "false"
                or bool(cm.get("skip-execution")) or "skip-execution" in (c.get("metadata") or {}).get("tags", ()))
            cells.append((is_exp, eval_f))
    cache[nb_path] = (default_exp, cells)
    return default_exp, cells


def _is_nb_noise(iss: TypeIssue, root: Path, lib_root: Path, nb_cache: dict) -> bool:
    if not iss.path.endswith(".ipynb") or iss.cell_idx is None: return False
    default_exp, cells = _nb_cell_info(root / iss.path, nb_cache)
    if not (1 <= iss.cell_idx <= len(cells)): return False
    is_exp, eval_f = cells[iss.cell_idx - 1]
    if not is_exp and (eval_f or (iss.rule == "invalid-syntax" and "`await` outside of an asynchronous function" in iss.message)): return True
    if default_exp and iss.rule == "import-not-found" and (m := _TY_UNRESOLVED_IMP_RE.search(iss.message)):
        raw_mod, pkg_parts = m.group("mod"), default_exp.split(".")[:-1]
        level = len(raw_mod) - len(raw_mod.lstrip("."))
        if level - 1 > len(pkg_parts): return False
        cand = lib_root.joinpath(*(pkg_parts[:len(pkg_parts) - (level - 1)] + [p for p in raw_mod[level:].split(".") if p]))
        return cand.with_suffix(".py").is_file() or (cand / "__init__.py").is_file()
    return False


def _uses_fasthtml(cfg: dict, issues: list[TypeIssue]) -> bool:
    proj = cfg.get("project") or {}
    deps = " ".join([str(proj.get("name", "")), *proj.get("dependencies", [])]).lower()
    if any(k in deps for k in ("fasthtml", "answerui", "monsterui", "ease-ui")): return True
    return any(tok in i.message for i in issues for tok in ("`FastHTML`", "`NotStr`", "`FT`"))


def _is_framework_noise(iss: TypeIssue, patched: set, has_fasthtml: bool) -> bool:
    if iss.rule in ("missing-attribute", "missing-union-attribute"):
        if m := (_TY_MISSING_ATTR_RE.search(iss.message) or _TY_UNION_ATTR_RE.search(iss.message)):
            cls, attr = m.group("cls"), m.group("attr")
            if (cls, attr) in patched or (has_fasthtml and cls == "FastHTML"): return True
    if has_fasthtml and iss.rule == "invalid-argument-type":
        if (m := _TY_ARG_FN_RE.match(iss.message)) and m.group("fn") in _FASTHTML_TAGS: return True
    return False


def _filter_noise(issues: list[TypeIssue], target: Path, root: Path, search_roots: list[Path] = ()) -> tuple[list, int]:
    if not issues: return issues, 0
    cfg = read_pyproject(root)
    fs = cfg.get("tool", {}).get("fastship", {})
    lp = fs.get("lib-path") or fs.get("lib_path") or str(cfg.get("project", {}).get("name", "")).replace("-", "_")
    owner_cache, nb_cache, lib_root = {}, {}, ((root / lp).resolve() if lp else root)
    deduped = [i for i in issues if not (target.is_dir() and i.path.endswith(".py") and generated_owner_path(root / i.path, cache=owner_cache) is not None)]
    has_attr_err = any(i.rule in ("missing-attribute", "missing-union-attribute") for i in deduped)
    patched = _collect_patched_attrs(root, cfg, deduped, search_roots) if has_attr_err else set()
    has_fasthtml = _uses_fasthtml(cfg, deduped)
    kept = [i for i in deduped if not _is_framework_noise(i, patched, has_fasthtml) and not _is_nb_noise(i, root, lib_root, nb_cache)]
    return kept, len(issues) - len(kept)


def type_check(
    path: str | Path = ".", # File, notebook, or directory to check
    *,
    since: str | None = "HEAD", # Git ref for diff filtering (None checks all)
    baseline: str | Path | None = None, # Path to `ty` JSON baseline file
    all_issues: bool = False, # Report all diagnostics without diff filtering
    raw: bool = False, # Disable Fastship duplicate and `@patch`/FastHTML noise filtering
    python: str | Path | None = None, # Explicit project Python interpreter for `ty`
    update_baseline: bool = False, # Update `baseline` file via `ty --update-baseline`
) -> TypeReport:
    "Run `ty check` on `.py` and `.ipynb` files, returning `lnhash`-enriched diagnostics filtered by git diff or baseline by default."
    target = Path(path).resolve()
    root = project_root(target)
    ty_bin = resolve_tool("ty", root)
    if not ty_bin: raise RuntimeError("`ty` executable not found; install with `uv tool install ty` or add `ty` to the environment.")
    py = Path(os.path.abspath(Path(python).expanduser())) if python else resolve_python(root)
    extra_search, search_roots = _editable_info(py)
    cmd = [ty_bin, "check", "--output-format", "concise", "--project", str(root)]
    if py: cmd += ["--python", str(py)]
    for ep in extra_search: cmd += ["--extra-search-path", str(ep)]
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
    noise_filtered = 0
    if not raw: parsed, noise_filtered = _filter_noise(parsed, target, root, search_roots)
    eff_since = None if (all_issues or baseline is not None) else since
    active = parsed
    if eff_since:
        groot = git_root(target)
        if groot is not None: active, eff_since = _filter_by_diff(parsed, root, groot, eff_since)
        else: eff_since = None
    return TypeReport(scope=rel_path(target, root) if target != root else root.name, issues=active, total_issues=len(parsed),
        filtered_out=len(parsed) - len(active), noise_filtered=noise_filtered, since=eff_since,
        baseline=str(baseline) if baseline else None, all_issues=parsed)
