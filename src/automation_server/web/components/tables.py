"""Semantic data tables for admin pages (``<table>`` with ``<th scope="col">``, visible focus styles).

A column is a plain label or a :class:`Column` (right-aligned tabular numbers, monospace cells, an
extra class). Cells are any FT content; the table scrolls horizontally inside its wrapper on narrow
screens instead of squeezing.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from fasthtml.common import Caption, Div, Table, Tbody, Td, Th, Thead, Tr

from automation_server.web.components.primitives import EmptyState

__all__ = ["Column", "DataTable"]


@dataclass(frozen=True, slots=True)
class Column:
    """A table column: ``numeric`` right-aligns tabular numbers, ``mono`` uses the code font."""

    label: str
    numeric: bool = False
    mono: bool = False
    cls: str = ""

    def cell_class(self) -> str | None:
        classes = " ".join(
            c for c in ("num" if self.numeric else "", "mono" if self.mono else "", self.cls) if c
        )
        return classes or None


def _column(column: str | Column) -> Column:
    return column if isinstance(column, Column) else Column(column)


def DataTable(
    columns: Sequence[str | Column],
    rows: Iterable[Sequence[Any]],
    *,
    caption: str | None = None,
    empty: str = "Nothing here yet.",
    empty_text: str | None = None,
    caption_hidden: bool = False,
    compact: bool = False,
    id: str | None = None,
    cls: str = "",
) -> Any:
    """A table, or an empty state (class ``empty``) when there are no rows.

    ``caption_hidden`` keeps the caption for screen readers only (use it when a card header
    already titles the table).
    """
    cols = [_column(c) for c in columns]
    body = [
        Tr(*(Td(cell, cls=cols[i].cell_class() if i < len(cols) else None) for i, cell in enumerate(row)))
        for row in rows
    ]
    if not body:
        return EmptyState(empty, text=empty_text)
    table = Table(
        Caption(caption, cls="sr-only" if caption_hidden else None) if caption else "",
        Thead(Tr(*(Th(c.label, scope="col", cls="num" if c.numeric else None) for c in cols))),
        Tbody(*body),
        cls=" ".join(c for c in ("table", "table-compact" if compact else "", cls) if c),
        id=id,
    )
    return Div(table, cls="table-wrap")
