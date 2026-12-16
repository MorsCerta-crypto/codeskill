'Atomic semantic symbol refactoring combining LSP `WorkspaceEdit` plans with notebook Markdown and doc backtick updates.'

import difflib, json, os, re, subprocess
from dataclasses import dataclass, field
from pathlib import Path
from fastcore.nbio import read_nb, write_nb
from ._util import generated_owner_path, line_addr, project_root, rel_path, resolve_tool
from .lsp import TextEdit, _SKIP_DIRS, _apply_edits_to_text, lsp_rename_preview

__all__ = ["DocEdit", "RefactorPlan", "rename_symbol"]

_SKIP_DOC_FILES = {"changelog.md", "history.md"}
_SKIP_DOC_DIRS = {"archive"}


@dataclass
class DocEdit:
    "Single backticked symbol reference replacement in a Markdown doc or notebook Markdown cell."
    path: str
    lineno: int
    old_text: str
    new_text: str
    cell_id: str = ""
    lnhash: str = ""

    @property
    def addr(self) -> str:
        loc = f"{self.path}#{self.cell_id}" if self.cell_id else self.path
        return f"{loc}:{self.lnhash}" if self.lnhash else f"{loc}:{self.lineno}"

    def __str__(self) -> str: return f"{self.addr} `{self.old_text}` -> `{self.new_text}`"


@dataclass
class RefactorPlan:
    "Combined code (LSP) and documentation backtick rename plan, applied only when `dry_run=False`."
    root: Path
    old_name: str
    new_name: str
    code_edits: list[TextEdit] = field(default_factory=list)
    doc_edits: list[DocEdit] = field(default_factory=list)
    diff: str = ""
    applied: bool = False
    exported: bool = False

    @property
    def files(self) -> list[str]: return sorted({e.path for e in self.code_edits} | {d.path for d in self.doc_edits})

    @property
    def ok(self) -> bool: return bool(self.code_edits or self.doc_edits)

    def summary(self) -> str:
        state = "APPLIED" if self.applied else "DRY RUN"
        exp = ", ship-export run" if self.exported else ""
        return f"[{state}] Rename `{self.old_name}` -> `{self.new_name}`: {len(self.code_edits)} code + {len(self.doc_edits)} doc edit(s) across {len(self.files)} file(s){exp}"

    def __str__(self) -> str: return self.summary() + ("\n" + self.diff if self.diff else "")
    def _repr_markdown_(self) -> str: return f"```diff\n{self}\n```" if self.diff else f"```text\n{self}\n```"


def _doc_backtick_re(old_name: str) -> re.Pattern:
    return re.compile(rf"`(?P<pre>(?:[A-Za-z_]\w*\.)*){re.escape(old_name)}(?P<post>(?:\([^`]*\))?)`")


def _find_doc_files(root: Path) -> list[Path]:
    out = []
    for cur, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and d.lower() not in _SKIP_DOC_DIRS and not d.startswith("."))
        for f in sorted(files):
            if f.endswith((".ipynb", ".md")) and f.lower() not in _SKIP_DOC_FILES: out.append(Path(cur) / f)
    return out


def _scan_doc_text(p: Path, rel: str, cid: str, src: str, rx, repl, old_name: str, new_name: str, cache: dict):
    new_src = rx.sub(repl, src)
    if new_src == src: return [], None
    edits = []
    for ln_no, ln in enumerate(src.splitlines(), 1):
        if rx.search(ln):
            _, lh = line_addr(p, ln_no, cache=cache, cell_id=cid or None)
            edits.append(DocEdit(rel, ln_no, old_name, new_name, cid, lh))
    return edits, (src, new_src)


def _doc_sources(p: Path) -> list:
    try:
        if p.suffix == ".ipynb":
            cells = json.loads(p.read_text(encoding="utf-8")).get("cells", [])
            return [(str(c.get("id") or f"cell-{i}"), "".join(c.get("source", "")))
                for i, c in enumerate(cells) if c.get("cell_type") == "markdown"]
        return [("", p.read_text(encoding="utf-8", errors="replace"))]
    except (OSError, ValueError): return []


def _collect_doc_edits(root: Path, old_name: str, new_name: str) -> tuple[list, dict]:
    if not old_name or old_name == new_name: return [], {}
    rx, edits, updates, cache = _doc_backtick_re(old_name), [], {}, {}
    def repl(m: re.Match) -> str: return f"`{m.group('pre')}{new_name}{m.group('post')}`"
    for p in _find_doc_files(root):
        rel = rel_path(p, root)
        for cid, src in _doc_sources(p):
            found, upd = _scan_doc_text(p, rel, cid, src, rx, repl, old_name, new_name, cache)
            if upd is not None:
                edits.extend(found)
                updates[(rel, cid)] = upd
    return edits, updates


def _nb_cell_text(nb_path: Path, cid: str) -> str:
    for i, c in enumerate(json.loads(nb_path.read_text(encoding="utf-8")).get("cells", [])):
        if str(c.get("id") or f"cell-{i}") == cid: return "".join(c.get("source", ""))
    return ""


def _stage_changes(root: Path, code_edits: list[TextEdit], doc_updates: dict) -> tuple[dict, dict]:
    nb_changes, file_changes, grouped = {}, {}, {}
    for e in code_edits: grouped.setdefault((e.path, e.cell_id), []).append(e)
    for (rel, cid), group in grouped.items():
        full = root / rel
        if cid and full.suffix == ".ipynb": nb_changes.setdefault(full, {})[cid] = _apply_edits_to_text(_nb_cell_text(full, cid), group)
        else: file_changes[full] = _apply_edits_to_text(full.read_text(encoding="utf-8", errors="replace"), group)
    for (rel, cid), (_, new_src) in doc_updates.items():
        full = root / rel
        if cid and full.suffix == ".ipynb": nb_changes.setdefault(full, {})[cid] = new_src
        else: file_changes[full] = new_src
    return file_changes, nb_changes


def _apply_atomic(root: Path, code_edits: list[TextEdit], doc_updates: dict):
    file_changes, nb_changes = _stage_changes(root, code_edits, doc_updates)
    targets = sorted(set(file_changes) | set(nb_changes))
    backups = {p: p.read_bytes() for p in targets}
    try:
        for p, new_txt in file_changes.items(): p.write_text(new_txt, encoding="utf-8")
        for p, cmap in nb_changes.items():
            nb = read_nb(p)
            for i, c in enumerate(nb.cells):
                if (cid := str(c.get("id") or f"cell-{i}")) in cmap: c["source"] = cmap[cid]
            write_nb(nb, p)
    except Exception:
        for p, raw in backups.items():
            try: p.write_bytes(raw)
            except OSError: pass
        raise


def rename_symbol(
    path: str | Path, # File or `.ipynb` notebook path containing the symbol
    line: int, # 1-based line number (cell-local for `.ipynb`)
    col: int = 1, # 1-based column number
    new_name: str = "", # Replacement identifier
    *,
    cell_id: str | None = None, # Notebook cell id (required for `.ipynb`)
    update_docs: bool = True, # Also update backticked references in Markdown cells and `.md` files
    dry_run: bool = True, # Preview unified diff without modifying files (False applies atomically)
    run_export: bool = False, # Run `ship-export` after applying when `ship/` exists
) -> RefactorPlan:
    "Atomically rename a symbol across `.py`, `.ipynb` code cells, and optional Markdown backticks using LSP."
    p = Path(path).resolve()
    if owner := generated_owner_path(p):
        root = project_root(p)
        raise ValueError(f"Refusing to rename generated export `{rel_path(p, root)}`; rename in owning notebook `{rel_path(owner, root)}` with `cell_id=...` instead.")
    plan = lsp_rename_preview(path, line, col, new_name, cell_id=cell_id)
    doc_edits, doc_updates = _collect_doc_edits(plan.root, plan.old_name, new_name) if update_docs else ([], {})
    diff_parts = [plan.diff] if plan.diff else []
    for (rel, cid), (old_src, new_src) in sorted(doc_updates.items()):
        lbl = f"{rel}#{cid}" if cid else rel
        diff_parts.append("\n".join(difflib.unified_diff(old_src.splitlines(), new_src.splitlines(),
            fromfile=f"a/{lbl}", tofile=f"b/{lbl}", lineterm="")))
    combined_diff = "\n".join(p for p in diff_parts if p)
    applied = exported = False
    if not dry_run and (plan.edits or doc_updates):
        _apply_atomic(plan.root, plan.edits, doc_updates)
        applied = True
        if run_export and (plan.root / "ship").is_dir():
            if ship_exp := resolve_tool("ship-export", plan.root):
                proc = subprocess.run([ship_exp], cwd=plan.root, capture_output=True, text=True)
                if proc.returncode != 0: raise RuntimeError(f"ship-export failed: {proc.stderr.strip() or proc.stdout.strip()}")
                exported = True
    return RefactorPlan(plan.root, plan.old_name, new_name, plan.edits, doc_edits, combined_diff, applied, exported)
