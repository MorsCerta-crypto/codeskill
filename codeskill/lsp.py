'Thin JSON-RPC stdio Language Server Protocol client (`ty server`, `rust-analyzer`, `typescript-language-server`) with `.ipynb` notebook sync and `lnhash` addresses.'

from .results import CodeResult

import atexit, difflib, json, os, subprocess, threading
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse
from ._util import line_addr, project_root, rel_path, resolve_tool

__all__ = ["LspLocation", "LspLocations", "LspHover", "TextEdit", "RenamePlan", "lsp_definition", "lsp_references", "lsp_hover",
    "lsp_rename_preview", "lsp_close"]

_SERVERS = dict(python=("ty", ("server",), "python", "Install `ty` (e.g. `uv tool install ty`)."),
    rust=("rust-analyzer", (), "rust", "Install with `rustup component add rust-analyzer`."),
    typescript=("typescript-language-server", ("--stdio",), "typescript", "Install `typescript-language-server`."))
_EXT_LANG = {".py": "python", ".pyi": "python", ".ipynb": "python", ".rs": "rust",
    ".ts": "typescript", ".tsx": "typescript", ".js": "typescript", ".jsx": "typescript", ".mjs": "typescript"}
_SKIP_DIRS = {".git", ".venv", "__pycache__", "node_modules", "_docs", "_proc", ".worktrees", "dist", "build"}
_SESSIONS = {}


@dataclass(repr=False)
class LspLocation(CodeResult):
    "Resolved symbol location returned by a language server, with `exhash`-compatible `lnhash`."
    path: str
    lineno: int
    col: int
    end_line: int
    end_col: int
    cell_id: str = ""
    lnhash: str = ""
    preview: str = ""

    @property
    def addr(self) -> str:
        loc = f"{self.path}#{self.cell_id}" if self.cell_id else self.path
        return f"{loc}:{self.lnhash}" if self.lnhash else f"{loc}:{self.lineno}"

    def _text(self) -> str:
        tail = f"  {self.preview}" if self.preview else ""
        return f"{self.addr} (col {self.col}){tail}"


class LspLocations(CodeResult, list):
    "List-compatible symbol locations with a bounded display."
    def _text(self): return '\n'.join([f'{len(self)} location(s)', *(loc.render(limit=None) for loc in self)])


@dataclass(repr=False)
class LspHover(CodeResult):
    "Resolved type and documentation hover returned by a language server."
    path: str
    lineno: int
    col: int
    contents: str
    cell_id: str = ""
    lnhash: str = ""

    @property
    def addr(self) -> str:
        loc = f"{self.path}#{self.cell_id}" if self.cell_id else self.path
        return f"{loc}:{self.lnhash}" if self.lnhash else f"{loc}:{self.lineno}"

    def _text(self) -> str: return f"{self.addr}\n{self.contents}"


@dataclass(repr=False)
class TextEdit(CodeResult):
    "Single 1-based text replacement from a language server `WorkspaceEdit`."
    path: str
    start_line: int
    start_col: int
    end_line: int
    end_col: int
    new_text: str
    cell_id: str = ""
    lnhash: str = ""

    @property
    def addr(self) -> str:
        loc = f"{self.path}#{self.cell_id}" if self.cell_id else self.path
        return f"{loc}:{self.lnhash}" if self.lnhash else f"{loc}:{self.start_line}"

    def _text(self) -> str: return f"{self.addr} (col {self.start_col}-{self.end_col}) -> {self.new_text!r}"


@dataclass(repr=False)
class RenamePlan(CodeResult):
    "Preview of a semantic multi-file rename computed by a language server (nothing written)."
    root: Path
    new_name: str
    old_name: str = ""
    edits: list[TextEdit] = field(default_factory=list)
    diff: str = ""

    @property
    def files(self) -> list[str]: return sorted({e.path for e in self.edits})

    @property
    def ok(self) -> bool: return bool(self.edits)

    def summary(self) -> str: return f"Rename -> `{self.new_name}`: {len(self.edits)} edit(s) across {len(self.files)} file(s)"

    def _text(self) -> str:
        if not self.edits: return f"No rename edits produced for `{self.new_name}`."
        return self.summary() + ("\n" + self.diff if self.diff else "\n" + "\n".join(f"  {e.render(limit=None)}" for e in self.edits))



def _uri_to_path_cell(uri: str) -> tuple[Path, str]:
    u = urlparse(uri)
    return Path(unquote(u.path)).resolve(), unquote(u.fragment) if u.scheme == "vscode-notebook-cell" else ""


def _nb_cell_uri(nb_path: Path, cid: str) -> str: return f"vscode-notebook-cell:{nb_path.as_posix()}#{cid}"


def _read_nb_code_cells(nb_path: Path) -> list[tuple]:
    cells = json.loads(nb_path.read_text(encoding="utf-8")).get("cells", [])
    out = []
    for i, c in enumerate(cells):
        if c.get("cell_type") != "code": continue
        cid = str(c.get("id") or f"cell-{i}")
        out.append((cid, "".join(c.get("source", ""))))
    return out


def _find_notebooks(root: Path) -> list[Path]:
    out = []
    for cur, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not d.startswith("."))
        for f in sorted(files):
            if f.endswith(".ipynb"): out.append(Path(cur) / f)
    return out


class _LspSession:
    def __init__(self, root: Path, lang: str):
        binary, args, self.lang_id, hint = _SERVERS[lang]
        exe = resolve_tool(binary, root)
        if not exe: raise RuntimeError(f"`{binary}` executable not found. {hint}")
        self.root, self.lang = root, lang
        self._proc = subprocess.Popen([exe, *args], cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self._lock, self._next_id = threading.Lock(), 1
        self._pending = {}
        self._opened = {}
        self._opened_nbs = {}
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()
        self.request("initialize", dict(processId=os.getpid(), rootUri=root.as_uri(),
            capabilities={"textDocument": {"rename": {"prepareSupport": True}}, "notebookDocument": {"synchronization": {}}},
            workspaceFolders=[{"uri": root.as_uri(), "name": root.name}]), timeout=20.0)
        self.notify("initialized", {})

    def _send(self, msg: dict):
        raw = json.dumps(msg).encode("utf-8")
        frame = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw
        with self._lock:
            if not self._proc.stdin or self._proc.poll() is not None: raise RuntimeError(f"LSP `{self.lang}` stopped.")
            self._proc.stdin.write(frame)
            self._proc.stdin.flush()

    def _reader(self):
        out = self._proc.stdout
        while out:
            headers = {}
            while True:
                line = out.readline()
                if not line: break
                if line in (b"\r\n", b"\n"): break
                k, _, v = line.decode("ascii", errors="ignore").partition(":")
                headers[k.strip().lower()] = v.strip()
            if "content-length" not in headers: break
            body = out.read(int(headers["content-length"]))
            if not body: break
            msg = json.loads(body.decode("utf-8"))
            if "id" in msg and "method" in msg:
                try: self._send(dict(jsonrpc="2.0", id=msg["id"], result=None))
                except Exception: pass
            elif "id" in msg and msg["id"] in self._pending:
                ev, box = self._pending.pop(msg["id"])
                box.append(msg)
                ev.set()
        for ev, box in list(self._pending.values()):
            box.append({"error": {"message": "LSP server closed unexpectedly"}})
            ev.set()

    def notify(self, method: str, params: dict): self._send(dict(jsonrpc="2.0", method=method, params=params))

    def request(self, method: str, params: dict, timeout: float = 15.0):
        with self._lock:
            rid, self._next_id = self._next_id, self._next_id + 1
            ev, box = threading.Event(), []
            self._pending[rid] = (ev, box)
        self._send(dict(jsonrpc="2.0", id=rid, method=method, params=params))
        if not ev.wait(timeout):
            self._pending.pop(rid, None)
            raise TimeoutError(f"LSP `{self.lang}` timed out on `{method}` after {timeout}s.")
        resp = box[0]
        if "error" in resp: raise RuntimeError(f"LSP `{method}` error: {resp['error'].get('message', resp['error'])}")
        return resp.get("result")

    def ensure_open(self, path: Path, cell_id: str | None = None) -> str:
        p = path.resolve()
        mtime = p.stat().st_mtime_ns
        if p.suffix == ".ipynb":
            prev = self._opened_nbs.get(p)
            if prev is None or prev[1] != mtime:
                ver = (prev[0] + 1) if prev else 1
                if prev is not None:
                    self.notify("notebookDocument/didClose", {"notebookDocument": {"uri": p.as_uri()},
                        "cellTextDocuments": [{"uri": _nb_cell_uri(p, cid)} for cid in prev[2]]})
                code_cells = _read_nb_code_cells(p)
                cids = [cid for cid, _ in code_cells]
                self.notify("notebookDocument/didOpen",
                    {"notebookDocument": dict(uri=p.as_uri(), notebookType="jupyter-notebook", version=ver, cells=[{"kind": 2, "document": _nb_cell_uri(p, cid)} for cid in cids]),
                        "cellTextDocuments": [dict(uri=_nb_cell_uri(p, cid), languageId="python", version=ver, text=txt) for cid, txt in code_cells]})
                self._opened_nbs[p] = (ver, mtime, cids)
            cids = self._opened_nbs[p][2]
            if not cell_id: raise ValueError(f"`cell_id` is required when querying notebook `{p.name}`.")
            hits = [c for c in cids if c == cell_id] or [c for c in cids if c.startswith(cell_id)]
            if len(hits) != 1: raise KeyError(f"Cell `{cell_id}` not uniquely found in `{p.name}` (code cells: {cids[:8]}).")
            return _nb_cell_uri(p, hits[0])
        prev = self._opened.get(p)
        uri = p.as_uri()
        if prev is None:
            self.notify("textDocument/didOpen", {"textDocument": dict(uri=uri, languageId=self.lang_id, version=1, text=p.read_text(encoding="utf-8", errors="replace"))})
            self._opened[p] = (1, mtime)
        elif prev[1] != mtime:
            ver = prev[0] + 1
            self.notify("textDocument/didChange", {"textDocument": {"uri": uri, "version": ver},
                "contentChanges": [{"text": p.read_text(encoding="utf-8", errors="replace")}]})
            self._opened[p] = (ver, mtime)
        return uri

    def ensure_workspace_notebooks(self):
        if self.lang != "python": return
        for nb in _find_notebooks(self.root):
            try:
                if cells := _read_nb_code_cells(nb): self.ensure_open(nb, cells[0][0])
            except (OSError, ValueError, KeyError): continue

    def close(self):
        if self._proc.poll() is not None: return
        try:
            self.request("shutdown", {}, timeout=2.0)
            self.notify("exit", {})
            self._proc.wait(timeout=2.0)
        except Exception: self._proc.kill()


def _get_session(path: str | Path) -> tuple[_LspSession, Path]:
    p = Path(path).resolve()
    if not p.is_file(): raise FileNotFoundError(f"File not found: {path}")
    lang = _EXT_LANG.get(p.suffix.lower())
    if not lang: raise ValueError(f"Unsupported language for `{p.name}` (supported: {', '.join(sorted(_EXT_LANG))}).")
    root = project_root(p)
    key = (root, lang)
    sess = _SESSIONS.get(key)
    if sess is None or sess._proc.poll() is not None:
        sess = _LspSession(root, lang)
        _SESSIONS[key] = sess
    return sess, p


def _line_text(path: Path, lineno: int, cell_id: str, cache: dict) -> str:
    if path.suffix == ".ipynb" and cell_id:
        cells = cache.setdefault(("nb", path), dict(_read_nb_code_cells(path)))
        lines = cells.get(cell_id, "").splitlines()
    else: lines = cache.setdefault(("py", path), path.read_text(encoding="utf-8", errors="replace").splitlines())
    return lines[lineno - 1].strip()[:120] if 1 <= lineno <= len(lines) else ""


def _parse_locations(raw, root: Path) -> LspLocations:
    if not raw: return LspLocations()
    items = raw if isinstance(raw, list) else [raw]
    cache, line_cache, out = {}, {}, LspLocations()
    for item in items:
        uri = item.get("targetUri") or item.get("uri", "")
        rng = item.get("targetSelectionRange") or item.get("targetRange") or item.get("range", {})
        if not uri or not rng: continue
        full, cid = _uri_to_path_cell(uri)
        sl, sc = rng["start"]["line"] + 1, rng["start"]["character"] + 1
        el, ec = rng["end"]["line"] + 1, rng["end"]["character"] + 1
        rcid, lh = line_addr(full, sl, cache=cache, cell_id=cid or None)
        out.append(LspLocation(rel_path(full, root), sl, sc, el, ec, rcid or cid, lh, _line_text(full, sl, rcid or cid, line_cache)))
    return out


def _hover_text(contents) -> str:
    if isinstance(contents, str): return contents.strip()
    if isinstance(contents, dict): return str(contents.get("value", "")).strip()
    if isinstance(contents, list): return "\n".join(_hover_text(c) for c in contents if c).strip()
    return ""


def _apply_edits_to_text(text: str, edits: list[TextEdit]) -> str:
    lines = text.splitlines(keepends=True)
    if not lines: lines = [""]
    offsets, pos = [0], 0
    for ln in lines:
        pos += len(ln)
        offsets.append(pos)
    def to_off(line: int, col: int) -> int:
        idx = min(max(line - 1, 0), len(lines) - 1)
        return min(offsets[idx] + max(col - 1, 0), offsets[idx + 1])
    spans = sorted(((to_off(e.start_line, e.start_col), to_off(e.end_line, e.end_col), e.new_text) for e in edits),
        key=lambda t: (t[0], t[1]), reverse=True)
    buf = text
    for a, b, repl in spans: buf = buf[:a] + repl + buf[b:]
    return buf


def _build_rename_diff(root: Path, edits: list[TextEdit]) -> str:
    grouped = {}
    for e in edits: grouped.setdefault((e.path, e.cell_id), []).append(e)
    diffs = []
    for (rel, cid), group in sorted(grouped.items()):
        full = root / rel
        if not full.is_file(): continue
        if cid and full.suffix == ".ipynb":
            cells = dict(_read_nb_code_cells(full))
            old = cells.get(cid, "")
            label = f"{rel}#{cid}"
        else:
            old = full.read_text(encoding="utf-8", errors="replace")
            label = rel
        new = _apply_edits_to_text(old, group)
        diffs.extend(difflib.unified_diff(old.splitlines(), new.splitlines(), fromfile=f"a/{label}", tofile=f"b/{label}", lineterm=""))
    return "\n".join(diffs)


def lsp_definition(
    path: str | Path, # File or `.ipynb` notebook path
    line: int, # 1-based line number (cell-local for `.ipynb`)
    col: int = 1, # 1-based column number
    *,
    cell_id: str | None = None, # Notebook cell id (required for `.ipynb`)
    timeout: float = 15.0, # LSP request timeout in seconds
) -> LspLocations:
    "Resolve semantic symbol definition(s) via the language server (`ty server`, `rust-analyzer`, `typescript-language-server`)."
    sess, p = _get_session(path)
    uri = sess.ensure_open(p, cell_id)
    res = sess.request("textDocument/definition", {"textDocument": {"uri": uri}, "position": {"line": line - 1, "character": col - 1}}, timeout)
    return _parse_locations(res, sess.root)


def lsp_references(
    path: str | Path, # File or `.ipynb` notebook path
    line: int, # 1-based line number (cell-local for `.ipynb`)
    col: int = 1, # 1-based column number
    *,
    cell_id: str | None = None, # Notebook cell id (required for `.ipynb`)
    include_declaration: bool = False, # Include the symbol's own declaration
    include_notebooks: bool = True, # Sync project `.ipynb` files into `ty server` before querying
    timeout: float = 15.0, # LSP request timeout in seconds
) -> LspLocations:
    "Find type-resolved references across the project (including `.ipynb` cells for Python) with `lnhash` addresses."
    sess, p = _get_session(path)
    if include_notebooks: sess.ensure_workspace_notebooks()
    uri = sess.ensure_open(p, cell_id)
    res = sess.request("textDocument/references", dict(textDocument={"uri": uri}, position={"line": line - 1, "character": col - 1}, context={"includeDeclaration": include_declaration}), timeout)
    return _parse_locations(res, sess.root)


def lsp_hover(
    path: str | Path, # File or `.ipynb` notebook path
    line: int, # 1-based line number (cell-local for `.ipynb`)
    col: int = 1, # 1-based column number
    *,
    cell_id: str | None = None, # Notebook cell id (required for `.ipynb`)
    timeout: float = 15.0, # LSP request timeout in seconds
) -> LspHover | None:
    "Return inferred type signature and hover docs at `(path, line, col)`."
    sess, p = _get_session(path)
    uri = sess.ensure_open(p, cell_id)
    res = sess.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": line - 1, "character": col - 1}}, timeout)
    if not res: return None
    txt = _hover_text(res.get("contents"))
    if not txt: return None
    rcid, lh = line_addr(p, line, cell_id=cell_id)
    return LspHover(rel_path(p, sess.root), line, col, txt, rcid or (cell_id or ""), lh)


def lsp_rename_preview(
    path: str | Path, # File or `.ipynb` notebook path
    line: int, # 1-based line number (cell-local for `.ipynb`)
    col: int = 1, # 1-based column number
    new_name: str = "", # Replacement identifier
    *,
    cell_id: str | None = None, # Notebook cell id (required for `.ipynb`)
    include_notebooks: bool = True, # Sync project `.ipynb` files into `ty server` before renaming
    timeout: float = 15.0, # LSP request timeout in seconds
) -> RenamePlan:
    "Compute a semantic multi-file rename `WorkspaceEdit` preview with unified diff (writes nothing)."
    if not new_name: raise ValueError("`new_name` must be non-empty.")
    sess, p = _get_session(path)
    if include_notebooks: sess.ensure_workspace_notebooks()
    uri = sess.ensure_open(p, cell_id)
    old_name = ""
    try:
        prep = sess.request("textDocument/prepareRename", {"textDocument": {"uri": uri}, "position": {"line": line - 1, "character": col - 1}}, timeout)
        if isinstance(prep, dict) and prep.get("placeholder"): old_name = str(prep["placeholder"])
    except Exception: pass
    res = sess.request("textDocument/rename", dict(textDocument={"uri": uri}, position={"line": line - 1, "character": col - 1}, newName=new_name), timeout)
    if not res: return RenamePlan(sess.root, new_name, old_name)
    raw_map = dict(res.get("changes") or {})
    for dc in res.get("documentChanges") or []:
        if "textDocument" in dc and "edits" in dc: raw_map.setdefault(dc["textDocument"]["uri"], []).extend(dc["edits"])
    cache, edits = {}, []
    for turi, raw_edits in sorted(raw_map.items()):
        full, cid = _uri_to_path_cell(turi)
        rel = rel_path(full, sess.root)
        for re_item in raw_edits:
            rng = re_item["range"]
            sl, sc = rng["start"]["line"] + 1, rng["start"]["character"] + 1
            el, ec = rng["end"]["line"] + 1, rng["end"]["character"] + 1
            rcid, lh = line_addr(full, sl, cache=cache, cell_id=cid or None)
            edits.append(TextEdit(rel, sl, sc, el, ec, re_item["newText"], rcid or cid, lh))
    if not old_name and edits:
        e0 = edits[0]
        full0 = sess.root / e0.path
        src0 = dict(_read_nb_code_cells(full0)).get(e0.cell_id, "") if e0.cell_id else full0.read_text(encoding="utf-8", errors="replace")
        lns = src0.splitlines()
        if 1 <= e0.start_line <= len(lns) and e0.start_line == e0.end_line: old_name = lns[e0.start_line - 1][e0.start_col - 1 : e0.end_col - 1]
    return RenamePlan(sess.root, new_name, old_name, edits, _build_rename_diff(sess.root, edits))


def lsp_close(
    root: str | Path | None = None, # Optional project root to close (None closes all)
    lang: str | None = None, # Optional language (`python`, `rust`, `typescript`) to close
) -> int:
    "Shut down cached language server subprocesses and return the count closed."
    target_root = project_root(root) if root is not None else None
    keys = [k for k in list(_SESSIONS) if (target_root is None or k[0] == target_root) and (lang is None or k[1] == lang)]
    for k in keys: _SESSIONS.pop(k).close()
    return len(keys)


atexit.register(lsp_close)
