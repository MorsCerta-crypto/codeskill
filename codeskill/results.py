r"""Compact result displays with complete, inspectable data.

`str`, `repr`, and notebook display show a heading and at most ten detail lines, each limited to 240 characters. Truncation is explicit. Call `.render(limit=None)` for the full text, or inspect the result's fields and collections directly."""

__all__ = ['CodeResult']


class CodeResult:
    "Shared bounded display for code-analysis results."
    _tail = False

    def _text(self) -> str: raise NotImplementedError

    def render(
        self,
        limit: int | None = 10, # Maximum detail lines; None returns unabridged text
    ) -> str:
        text = self._text()
        if limit is None: return text
        if limit < 0: raise ValueError('limit must be nonnegative or None')
        lines = text.splitlines()
        head, details = lines[:1], lines[1:]
        shown = details[-limit:] if self._tail and limit else details[:limit]
        visible = head + shown
        shortened = any(len(line) > 240 for line in visible)
        result = '\n'.join(line if len(line) <= 240 else line[:237] + '...' for line in visible)
        hidden = len(details) - len(shown)
        if hidden or shortened:
            notice = f'{hidden} more line(s)' if hidden else 'long line(s) shortened'
            result += f'\n... {notice}; .render(limit=None) for full output'
        return result

    def summary(self): return self._text().splitlines()[0]
    def __str__(self): return self.render()
    def __repr__(self): return self.render()
    def _repr_markdown_(self): return f'```text\n{self}\n```'
