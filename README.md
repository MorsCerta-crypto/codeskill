# codeskill

Cross-repository static analysis, LSP navigation and atomic renames, public API diffing, git evolution metrics, workspace impact tracing, and coverage line-to-test mapping for AI coding agents.

## Capabilities

- `type_check`: Fast Python and Jupyter notebook type diagnostics via `ty check`, enriched with `exhash`-compatible `lnhash` addresses, diff/baseline filtering, and Fastship/`@patch`/FastHTML noise filtering.
- `lsp_definition`, `lsp_references`, `lsp_hover`, `lsp_rename_preview`, `rename_symbol`: Thin JSON-RPC LSP client (`ty server` with `.ipynb` sync, `rust-analyzer`, TypeScript) and atomic cross-file/doc renames.
- `api_diff`: Public API breaking-change detection between Git revisions via `griffe`, with git-based Fastship stale-export checks.
- `git_hotspots` and `temporal_coupling`: Churn-by-complexity hotspots and co-change coupling analysis built on `fastgit` and `ruff` / Python AST, mapping Fastship exports to owning notebooks.
- `workspace_graph` and `workspace_impact`: Multi-repository dependency and downstream test-command resolution from `catalog.yaml` and `[tool.uv.sources]`, with LSP symbol refinement.
- `run_coverage`, `tests_for_lines`, `diff_coverage` (`codeskill[cov]`): Line-to-test lookup via `coverage.py` dynamic contexts and diff coverage via `diff-cover`.

## Usage

```python
from codeskill.skill import *
```

Results display a short status and up to ten detail lines. `str`, `repr`, and notebook display use the same bounded view and mark truncation. Use `result.render(limit=3)` for a smaller view or `result.render(limit=None)` for the full text. Fields such as `.issues`, `.changes`, `.edits`, and `.local_refs` retain all records. Symbol-location results remain list-compatible, including indexing and iteration. Failed coverage runs show the end of the captured log; `.output` retains the full log.
