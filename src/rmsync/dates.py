"""Page dates for notebooks.

The transcript lists every date mentioned on a page. Most are meeting dates, but some are not: a misread
year, a deadline, an anniversary. And many are written without a year ("Di, 16.05."). Notebooks are
written front to back, so we use the order of the pages:

1. A page's own date is the earliest full date on it.
2. Dates that break the chronological order of the notebook are outliers (longest non-decreasing run).
3. Dates without a year get the year that fits between the neighbouring dated pages.
4. Pages without a usable date inherit the previous page's date (approximate); pages before the first
   date get the next one.

Notebooks that are not chronological at all (fewer than half of the dated pages fit one ordered run)
keep the plain per-page dates.
"""

import re
from bisect import bisect_right
from datetime import date

FULL = re.compile(r"((?:19|20)\d\d)-(\d\d)-(\d\d)")
PARTIAL = re.compile(r"(?:--)?(\d\d)-(\d\d)")  # MM-DD or --MM-DD (ISO 8601 without year)
ISOLATED_DAYS = 90      # a date this far from both neighbouring dates (which are in order) is an outlier
MAX_GAP_DAYS = 200      # with no dated page after it, a year-less date may be at most this far after the last one


def _parse(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def candidates(dates: list[str]) -> tuple[list[date], list[tuple[int, int]]]:
    """Full dates and (month, day) pairs without year from a transcript's date list."""
    full, partial = [], []
    for s in dates:
        s = s.strip()
        if m := FULL.fullmatch(s):
            if d := _parse(*map(int, m.groups())):
                full.append(d)
        elif m := PARTIAL.fullmatch(s):
            mo, dd = map(int, m.groups())
            if 1 <= mo <= 12 and 1 <= dd <= 31:
                partial.append((mo, dd))
    return sorted(full), partial


def _longest_ordered(values: list[date]) -> set[int]:
    """Indices of a longest non-decreasing subsequence (patience sorting, O(n log n))."""
    tails, tails_idx, prev = [], [], [-1] * len(values)
    for i, v in enumerate(values):
        k = bisect_right(tails, v)
        if k == len(tails):
            tails.append(v)
            tails_idx.append(i)
        else:
            tails[k], tails_idx[k] = v, i
        prev[i] = tails_idx[k - 1] if k else -1
    out, i = set(), tails_idx[-1] if tails_idx else -1
    while i >= 0:
        out.add(i)
        i = prev[i]
    return out


def _isolated(prev: date, d: date, nxt: date) -> bool:
    """A date far outside its two (mutually ordered) neighbours, e.g. a misread year."""
    return prev <= nxt and min(abs((d - prev).days), abs((d - nxt).days)) > ISOLATED_DAYS \
        and not prev <= d <= nxt


def _with_year(mo: int, dd: int, after: date | None, before: date | None) -> date | None:
    """The date (mo, dd) in the year that fits after `after` (and not after `before`)."""
    years = [after.year, after.year + 1] if after else ([before.year, before.year - 1] if before else [])
    for y in years:
        d = _parse(y, mo, dd)
        if not d:
            continue
        if after and (d < after or (not before and (d - after).days > MAX_GAP_DAYS)):
            continue
        if before and d > before:
            continue
        return d
    return None


def notebook_dates(page_dates: list[list[str]], last_modified: date | None = None,
                   fixed: dict[int, str] | None = None) -> list[tuple[str | None, bool]]:
    """For the pages of one notebook in order (each: the transcript's date strings), return
    (ISO date or None, approximate?) per page. `last_modified` (the notebook's last change) bounds
    year-less dates when no dated page follows. `fixed` maps page positions to dates set by hand:
    exceptions that only affect their own page (e.g. a page written later, or a year slip)."""
    n = len(page_dates)
    fixed = {i: date.fromisoformat(d) for i, d in (fixed or {}).items()}
    parsed = [candidates(ds) if i not in fixed else ([], []) for i, ds in enumerate(page_dates)]
    own = [(i, full[0]) for i, (full, _) in enumerate(parsed) if full]
    result: list[tuple[date | None, bool]] = [(None, True)] * n

    values = [d for _, d in own]
    isolated = {k for k in range(1, len(values) - 1) if _isolated(values[k - 1], values[k], values[k + 1])}
    rest = [k for k in range(len(values)) if k not in isolated]
    keep = {rest[j] for j in _longest_ordered([values[k] for k in rest])}
    if own and len(keep) * 2 < len(own):  # not a chronological notebook: trust each page's own date
        for i, d in own:
            result[i] = (d, False)
    else:
        for k, (i, d) in enumerate(own):
            if k in keep:
                result[i] = (d, False)
        # year-less dates (and outlier pages' other dates), checked against the dated neighbours;
        # resolved pages become the lower bound for the following ones
        anchor_pos = [i for i, (d, _) in enumerate(result) if d]
        after = None
        for i, (full, partial) in enumerate(parsed):
            if result[i][0]:
                after = result[i][0]
                continue
            j = bisect_right(anchor_pos, i)
            before = result[anchor_pos[j]][0] if j < len(anchor_pos) else last_modified
            fits = [d for d in full if (not after or d >= after) and (not before or d <= before)]
            fits += [d for mo, dd in partial if (d := _with_year(mo, dd, after, before))]
            if fits:
                # without a dated page before or after it, the year is a guess
                guessed = not after and not (j < len(anchor_pos))
                result[i] = (min(fits), guessed)
                if not guessed:
                    after = result[i][0]

    # fill the gaps: inherit the previous date, or the next one before the first date
    last = None
    for i in range(n):
        if result[i][0]:
            last = result[i][0]
        elif last:
            result[i] = (last, True)
    nxt = None
    for i in reversed(range(n)):
        if result[i][0]:
            nxt = result[i][0]
        elif nxt:
            result[i] = (nxt, True)
    for i, d in fixed.items():  # last, so neighbours don't inherit or anchor on them
        result[i] = (d, False)
    return [(d.isoformat() if d else None, approx) for d, approx in result]
