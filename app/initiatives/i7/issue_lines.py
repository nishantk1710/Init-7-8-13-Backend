"""Single issues from MSEG movement lines: the one place a reversal is matched to the issue it cancels.

Shared by the credibility blend (``recommendations.blend_path``) and by the staging of issue lines
(``adapters.extract``), so there is one definition of "a single issue".

PURE: no database, no clock.
"""

from __future__ import annotations

from datetime import date
from typing import NamedTuple, Sequence


class IssueLine(NamedTuple):
    """One movement line for a material-plant: an issue (201 / 261) or its reversal (202 / 262)."""

    movement_type: str
    quantity: float
    reservation: str | None
    posted: date


def net_issues(
    lines: Sequence[IssueLine], issue_types: frozenset[str], reversal_types: frozenset[str]
) -> list[IssueLine]:
    """The SINGLE issues that were not cancelled, oldest first, each with its quantity and posting date.

    A reversal cancels the earliest not-yet-cancelled issue of the same quantity on the same reservation (a blank
    reservation matches a blank one). That matching rule is an assumption -- the line data carries no direct link
    between an issue and its reversal. A reversal with nothing to cancel (its issue predates the window) is ignored.
    An issue with a quantity of zero or less is not an issue.
    """
    issues = sorted((ln for ln in lines if ln.movement_type in issue_types), key=lambda ln: ln.posted)
    cancelled = [False] * len(issues)
    for rev in sorted((ln for ln in lines if ln.movement_type in reversal_types), key=lambda ln: ln.posted):
        for i, issue in enumerate(issues):
            if not cancelled[i] and issue.quantity == rev.quantity and (issue.reservation or "") == (rev.reservation or ""):
                cancelled[i] = True
                break
    return [issue for i, issue in enumerate(issues) if not cancelled[i] and issue.quantity > 0]


def net_issue_sizes(
    lines: Sequence[IssueLine], issue_types: frozenset[str], reversal_types: frozenset[str]
) -> list[float]:
    """The size of each SINGLE issue, with cancelled ones removed (see :func:`net_issues`)."""
    return [issue.quantity for issue in net_issues(lines, issue_types, reversal_types)]
