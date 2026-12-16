# codeskill

Cross-repository static analysis, public API diffing, git evolution metrics, and workspace impact tracing for AI coding agents.

## Capabilities

- `type_check`: Fast Python and Jupyter notebook type diagnostics via `ty check`, enriched with `exhash`-compatible `lnhash` line addresses and diff/baseline filtering.
- `api_diff`: Public API breaking-change detection between Git revisions via `griffe`, with Fastship stale-export checks.
- `git_hotspots` and `temporal_coupling`: Churn-by-complexity hotspots and co-change coupling analysis built on `fastgit` and `ruff` / Python AST.
- `workspace_graph` and `workspace_impact`: Multi-repository dependency and downstream test-command resolution from `catalog.yaml` and `[tool.uv.sources]`.

## Usage

```python
from codeskill.skill import *
```
