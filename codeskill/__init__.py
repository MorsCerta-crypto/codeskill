"""Cross-repo code analysis, type checking, API diffing, git evolution, and workspace impact for AI coding agents

`codeskill` provides fast Python and notebook type checking (`ty`), stdio LSP navigation and atomic cross-file renames, public API breaking-change detection (`griffe`), git churn/complexity hotspots, multi-repository workspace impact tracing, and coverage line-to-test mapping.

Browse the [live documentation](https://MorsCerta-crypto.github.io/codeskill/) for rendered Fastship notebook guides and API reference."""

__version__ = "0.0.4"

from .apidiff import *
from .evolution import *
from .lsp import *
from .refactor import *
from .testmap import *
from .typecheck import *
from .workspace import *
