"""Which findings still stand after commits were pushed to the PR while it was being reviewed.

A finding points at lines of the head that was reviewed. Those lines are untouched, and the finding
still stands, when the commits pushed since do not change them; when they do, the finding is stale
and the next pass reviews the new code there instead. This is a position check, not a re-review:
a push that changes a caller elsewhere does not make a finding stale, and the next pass over the
pushed commits is what catches that.
"""

from typing import Dict, List, Tuple

from diffmap import FileDiff, FileStatus
from findings import Finding


def _touches(record: FileDiff, first: int, last: int) -> bool:
    if record.binary or record.status in (FileStatus.DELETED, FileStatus.RENAMED):
        return True
    removed = any(first <= line <= last for line in record.old_removed_lines)
    # An insertion beside the finding leaves its lines as they were; one inside its span does not.
    inserted = any(first < line <= last for line in record.old_insertions)
    return removed or inserted


def split_by_drift(findings: List[Finding], pushed: List[FileDiff]) -> Tuple[List[Finding], List[Finding]]:
    """(standing, stale): `pushed` is the diff from the reviewed head to the current head."""
    by_old_path: Dict[str, FileDiff] = {(r.old_path or r.path): r for r in pushed}
    standing, stale = [], []
    for finding in findings:
        record = by_old_path.get(finding.file)
        first = finding.start_line if finding.start_line is not None else finding.line
        (stale if record and _touches(record, first, finding.line) else standing).append(finding)
    return standing, stale
