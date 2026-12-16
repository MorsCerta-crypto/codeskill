r"""Static type checks (`ty`), public API diffs (`griffe`), git hotspots and temporal coupling (`fastgit` + `ruff`), and multi-repo workspace impact (`from codeskill.skill import *`).

### Tools and seams

- `type_check`: runs `ty check` on `.py` and `.ipynb` files (using project `.venv` when present), attaches `exhash`-compatible `lnhash` addresses (`path:lnhash` or `path#cell_id:lnhash`), and filters to git diff against `HEAD` by default while keeping legacy counts in `.summary()`; widen via `baseline=` or `all_issues=True`
- `api_diff`: compares public signatures via `griffe` against a git ref (working tree by default); flags Fastship exports older than their owning notebook unless `allow_stale_export=True`
- `git_hotspots` / `temporal_coupling`: ranks files by `churn * max_complexity` (`ruff C901` with AST fallback) and finds co-changed file pairs while skipping bulk commits
- `workspace_graph` / `workspace_impact`: resolves cross-repo dependencies from `catalog.yaml`, `[tool.uv.sources]`, and `pyproject.toml`, combining `nbskill.impact()` (when installed) with downstream repo test commands

### Workflow

- Before editing shared libraries: `workspace_impact` + `temporal_coupling` uncover downstream repos and hidden co-change pairs
- During edits: `type_check` gives diff-scoped diagnostics with `lnhash` ready for `file_exhash` / `cell_exhash`; `api_diff` catches breaking signature changes before merge
- Refactor triage: `git_hotspots` targets high-churn, complex files first
"""

__all__ = ["type_check", "api_diff", "git_hotspots", "temporal_coupling", "workspace_graph", "workspace_impact"]

from .apidiff import api_diff
from .evolution import git_hotspots, temporal_coupling
from .typecheck import type_check
from .workspace import workspace_graph, workspace_impact
