import json, re, shutil, sys, tomllib
from pathlib import Path
from fastcore.tools import lnhash
from fastgit import Git

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_HEX_RE = re.compile(r"^[0-9a-f]{40}$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def strip_ansi(text: str) -> str: return _ANSI_RE.sub("", text)


def project_root(path: str | Path = ".") -> Path:
    "Nearest ancestor containing `pyproject.toml`, `ty.toml`, or `.git`."
    p = Path(path).resolve()
    start = p if p.is_dir() else p.parent
    for cand in (start, *start.parents):
        if any((cand / m).exists() for m in ("pyproject.toml", "ty.toml")): return cand
    for cand in (start, *start.parents):
        if (cand / ".git").exists(): return cand
    return start


def git_root(path: str | Path = ".") -> Path | None:
    "Nearest ancestor containing `.git`, or `None` outside a git repo."
    p = Path(path).resolve()
    start = p if p.is_dir() else p.parent
    for cand in (start, *start.parents):
        if (cand / ".git").exists(): return cand
    return None


def resolve_tool(name: str, root: Path | None = None) -> str | None:
    "Find CLI executable `name` in active venv, project venv, workspace venv, or PATH."
    cands = [Path(sys.executable).parent / name]
    if root is not None: cands += [root / ".venv" / "bin" / name, root.parent / ".venv" / "bin" / name]
    for c in cands:
        if c.is_file(): return str(c)
    return shutil.which(name)


def resolve_python(root: Path) -> Path | None:
    "Find nearest `.venv/bin/python` for `root` or its parent workspace."
    for base in (root, root.parent):
        py = base / ".venv" / "bin" / "python"
        if py.is_file(): return py
    return None


def rel_path(path: str | Path, root: Path) -> str:
    try: return Path(path).resolve().relative_to(root.resolve()).as_posix()
    except ValueError: return str(path)


def read_pyproject(root: Path) -> dict:
    p = root / "pyproject.toml"
    return tomllib.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}


def _cached_nb_cells(p: Path, cache: dict | None) -> list:
    if cache is not None and p in cache: return cache[p]
    raw_cells = json.loads(p.read_text(encoding="utf-8")).get("cells", [])
    parsed = [(str(c.get("id", "")), "".join(c.get("source", "")).splitlines()) for c in raw_cells]
    if cache is not None: cache[p] = parsed
    return parsed


def _cached_lines(p: Path, cache: dict | None) -> list:
    if cache is not None and p in cache: return cache[p]
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    if cache is not None: cache[p] = lines
    return lines


def line_addr(
    path: str | Path, # File or notebook path
    lineno: int, # 1-based line number (cell-local for `.ipynb`)
    cell_no: int | None = None, # 1-based notebook cell index across all cells
    cache: dict | None = None, # Optional call-scoped cache mapping `Path` to parsed lines/cells
    cell_id: str | None = None, # Optional notebook cell id (exact or unique prefix)
) -> tuple[str, str]:
    "Return `(cell_id, lnhash)` for `path` at `lineno`."
    p = Path(path)
    if lineno < 1 or not p.is_file(): return "", ""
    try:
        if p.suffix == ".ipynb" and (cell_no is not None or cell_id is not None):
            cells = _cached_nb_cells(p, cache)
            if cell_no is not None:
                if not (1 <= cell_no <= len(cells)): return "", ""
                cid, lines = cells[cell_no - 1]
            else:
                hits = [(c, lns) for c, lns in cells if c == cell_id] or [(c, lns) for c, lns in cells if c.startswith(cell_id)]
                if len(hits) != 1: return "", ""
                cid, lines = hits[0]
            return cid, lnhash(lineno, lines[lineno - 1]) if lineno <= len(lines) else ""
        lines = _cached_lines(p, cache)
        return "", lnhash(lineno, lines[lineno - 1]) if lineno <= len(lines) else ""
    except (OSError, ValueError, KeyError): return "", ""


def changed_files_and_lines(
    root: Path, # Git repository root
    ref: str = "HEAD", # Git ref to diff against
) -> tuple[set | None, dict, set]:
    "Return `(changed_files, changed_lines, untracked)` against `ref`, or `(None, {}, set())` if `ref` is invalid."
    g = Git(root)
    rev = str(g.rev_parse("--verify", ref)).strip().splitlines()
    if not rev or not _HEX_RE.match(rev[-1]): return None, {}, set()
    diff_out = str(g.diff(ref, unified=0, no_ext_diff=True))
    changed_files, changed_lines = set(), {}
    cur = None
    for line in diff_out.splitlines():
        if line.startswith("+++ b/"):
            cur = line[6:]
            changed_files.add(cur)
            changed_lines.setdefault(cur, set())
        elif line.startswith("+++ /dev/null"): cur = None
        elif cur and (m := _HUNK_RE.match(line)):
            start, count = int(m.group(1)), int(m.group(2) or "1")
            if count > 0: changed_lines[cur].update(range(start, start + count))
    untracked_raw = str(g.ls_files(others=True, exclude_standard=True)).strip()
    untracked = {ln.strip() for ln in untracked_raw.splitlines() if ln.strip()}
    changed_files.update(untracked)
    return changed_files, changed_lines, untracked
