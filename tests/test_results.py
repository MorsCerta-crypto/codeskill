from pathlib import Path
import pytest
from codeskill.typecheck import TypeIssue, TypeReport
from codeskill.apidiff import ApiChange, ApiDiffReport
from codeskill.evolution import FileHotspot, HotspotReport, CoupledPair, CouplingReport
from codeskill.lsp import LspLocation, LspLocations, LspHover, TextEdit, RenamePlan
from codeskill.refactor import RefactorPlan
from codeskill.testmap import LineTests, UncoveredLine, DiffCoverageReport
from codeskill.workspace import WorkspaceImpact


locations = [LspLocation(f'item_{i}', 1, 1, 1, 2) for i in range(30)]
edits = [TextEdit('demo', 1, 1, 1, 2, 'new')]
diff = '\n'.join(f'+item_{i}' for i in range(30))


@pytest.mark.parametrize('report', [
    TypeReport('demo', [TypeIssue(f'item_{i}', 1, 1, 'error', 'rule', 'message') for i in range(30)]),
    ApiDiffReport('demo', 'main', 'work', [ApiChange('removed', f'item_{i}', 'demo', 1) for i in range(30)]),
    HotspotReport('demo', '90 days', [FileHotspot(f'item_{i}', 1, 2) for i in range(30)]),
    CouplingReport('demo', '90 days', [CoupledPair(f'item_{i}', 'other', 3, 3, 3, 1.0) for i in range(30)]),
    LspLocations(locations), LspHover('demo', 1, 1, '\n'.join(f'item_{i}' for i in range(30))),
    RenamePlan(Path('.'), 'new', edits=edits, diff=diff),
    RefactorPlan(Path('.'), 'old', 'new', code_edits=edits, diff=diff),
    LineTests('demo', 1, 2, [f'item_{i}' for i in range(30)]),
    DiffCoverageReport('demo', 'main', 0, 30, [UncoveredLine(f'item_{i}', 1) for i in range(30)]),
    WorkspaceImpact('demo', 'demo', local_refs=locations)])
def test_large_results_remain_inspectable(report):
    preview = repr(report)
    assert 'item_29' not in preview and '.render(limit=None)' in preview
    assert 'item_29' in report.render(limit=None)
    assert len(preview.splitlines()) <= 12
    assert len(report.render(limit=2).splitlines()) <= 4
    assert repr(report) == str(report)
    with pytest.raises(ValueError): report.render(limit=-1)


def test_long_nested_diagnostic_is_only_shortened_for_display():
    issue = TypeIssue('demo', 1, 1, 'error', 'rule', 'x' * 300 + 'END')
    report = TypeReport('demo', [issue])
    assert 'END' not in repr(report) and 'shortened' in repr(report)
    assert 'END' in report.render(limit=None)
    assert issue.message.endswith('END')
