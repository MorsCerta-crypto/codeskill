r"""Type checks (`ty`), LSP navigation and atomic renames (`ty server`, `rust-analyzer`, TypeScript), API diffs (`griffe`), git hotspots/coupling, workspace impact, coverage line-to-test mapping (`coverage` + `diff-cover`), and quality gates (`tach`, `mutmut`) (`from codeskill.skill import *`).

### Tools and seams

- `type_check`: `ty check` on `.py`/`.ipynb` with `exhash`-compatible `lnhash`; diff-filtered against `HEAD` by default with legacy counts in `.summary()` (`baseline=` or `all_issues=True` widens)
- `lsp_definition`, `lsp_references`, `lsp_hover`, `lsp_rename_preview`, `lsp_close`: stdio JSON-RPC client (`ty server` for `.py`/`.ipynb` via LSP 3.17 notebook sync, `rust-analyzer` for `.rs`, `typescript-language-server` for JS/TS); returns `lnhash`, previews renames without writing; call `lsp_close()` when done (also runs at exit)
- `rename_symbol`: combines `lsp_rename_preview` with backticked Markdown/notebook doc updates; `dry_run=True` default, atomic write + rollback when `dry_run=False` (`run_export=True` runs `ship-export`)
- `api_diff`: `griffe` breaking-change check against a git ref (working tree default); flags Fastship exports older than their notebook unless `allow_stale_export=True`
- `git_hotspots` / `temporal_coupling`: `churn * max_complexity` (`ruff C901` with AST fallback) and co-changed pairs skipping bulk commits
- `workspace_graph` / `workspace_impact`: cross-repo edges from `catalog.yaml`, `[tool.uv.sources]`, and `pyproject.toml`, combining `nbskill.impact()` with downstream test commands
- `run_coverage` / `tests_for_lines` / `diff_coverage` (`codeskill[quality]`): `pytest --cov --cov-context=test`, line-to-test lookup via `CoverageData.contexts_by_lineno`, and uncovered diff lines with `lnhash` via `diff-cover`
- `boundary_check` / `mutate_diff` (`codeskill[quality]`): `tach check --output json` module boundaries and `mutmut` scoped to changed `.py` files with surviving mutant diffs and `lnhash`

### Workflow

- Scope before editing: `workspace_impact` + `lsp_references` + `temporal_coupling`
- Rename across code and docs: `rename_symbol(..., dry_run=True)` then `dry_run=False`
- Check edits: `type_check`, `api_diff`, `run_coverage` -> `tests_for_lines` / `diff_coverage`, `boundary_check`, and opt-in `mutate_diff` on critical logic
- Triage tech debt: `git_hotspots`
"""

__all__ = [
    "type_check", "api_diff", "git_hotspots", "temporal_coupling", "workspace_graph", "workspace_impact",
    "lsp_definition", "lsp_references", "lsp_hover", "lsp_rename_preview", "lsp_close", "rename_symbol",
    "run_coverage", "tests_for_lines", "diff_coverage", "boundary_check", "mutate_diff",
]

from .apidiff import api_diff
from .evolution import git_hotspots, temporal_coupling
from .lsp import lsp_close, lsp_definition, lsp_hover, lsp_references, lsp_rename_preview
from .quality import boundary_check, mutate_diff
from .refactor import rename_symbol
from .testmap import diff_coverage, run_coverage, tests_for_lines
from .typecheck import type_check
from .workspace import workspace_graph, workspace_impact
