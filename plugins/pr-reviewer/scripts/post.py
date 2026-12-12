#!/usr/bin/env python3
"""Post the findings the user selected as one GitHub review and close the pass in the ledger.

    post.py owner/name N --select all|none|1,3,5 [--approve] [--dry-run]

The review event follows the selection: REQUEST_CHANGES when a selected finding is blocking,
APPROVE otherwise. A review is never a bare comment, so on your own PR, on a draft, when the PR is
no longer open, or when files were not reviewed, nothing is posted and the outcome is skipped, with a
`reason`. With nothing selected nothing is posted unless --approve asks for a plain approval.

When commits were pushed while the PR was being reviewed, the findings whose lines those commits left
untouched are posted at the reviewed head under the rules above, the rest are dropped as stale, and the
result carries `"head_moved": true`: the caller reviews again, which covers only the pushed commits.
A plain approval is not posted for a head that is already out of date; the next pass approves the new head.

Prints one JSON object whose `outcome` is posted, skipped, no-op or failed.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional, Set, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from clients import CommandError, CommandTimeout, Gh  # noqa: E402
import diffmap  # noqa: E402
from drift import split_by_drift  # noqa: E402
from findings import Anchor, Event, Finding, FindingsError, decide_verdict, label, read_json  # noqa: E402
from ledger import Dirs, Disposition, Ledger, LedgerError, state_root  # noqa: E402


class SelectionError(Exception):
    """The --select value is not all, none, or a list of finding numbers that exist."""


def parse_selection(text: str, findings: List[Finding]) -> Set[int]:
    """Raises SelectionError on anything but all, none, or known finding numbers."""
    known = {f.number for f in findings}
    word = text.strip().lower()
    if word == "all":
        return known
    if word == "none":
        return set()
    try:
        chosen = {int(part) for part in word.replace(" ", "").split(",") if part}
    except ValueError:
        raise SelectionError(f"'{text}' is not all, none, or a comma-separated list of numbers") from None
    unknown = sorted(chosen - known)
    if unknown or not chosen:
        raise SelectionError(f"no finding numbered {', '.join(map(str, unknown)) or text}; there are {len(known)}")
    return chosen


def comment_body(finding: Finding, with_suggestion: bool) -> str:
    parts = [f"**{label(finding)}** · {finding.category.value}", "", f"**{finding.title}**", "", finding.body]
    if with_suggestion and finding.suggestion:
        parts += ["", "```suggestion", finding.suggestion.rstrip("\n"), "```"]
    return "\n".join(parts)


def inline_comment(finding: Finding) -> dict:
    comment = {"path": finding.file, "line": finding.line, "side": "RIGHT", "body": comment_body(finding, True)}
    if finding.start_line is not None:
        comment.update(start_line=finding.start_line, start_side="RIGHT")
    return comment


def review_body(plan: dict, summary: str, selected: List[Finding], in_body: List[Finding], event: Event,
                notes: List[str]) -> str:
    lines = [summary, ""] if summary else []
    if not selected:
        lines.append("No issues found.")
    else:
        blocking = sum(f.blocking for f in selected)
        lines.append(f"**{len(selected)} comment(s)**, {blocking} blocking.")
    for finding in in_body:
        lines += ["", f"### `{finding.file}:{finding.line}`", "", comment_body(finding, False)]
    lines += ["", f"<sub>Reviewed at {plan['head'][:9]} ({plan['mode']} review)."
              + "".join(f" {note}" for note in notes) + "</sub>"]
    return "\n".join(lines)


def build_payload(plan: dict, summary: str, selected: List[Finding], event: Event, notes: List[str],
                  inline: bool = True) -> dict:
    inline_findings = [f for f in selected if inline and f.anchor is Anchor.INLINE]
    in_body = [f for f in selected if f not in inline_findings]
    payload = {"commit_id": plan["head"], "event": event.value,
               "body": review_body(plan, summary, selected, in_body, event, notes)}
    if inline_findings:
        payload["comments"] = [inline_comment(f) for f in inline_findings]
    return payload


def send(gh: Gh, plan: dict, payload_path: Path, summary: str, selected: List[Finding], event: Event,
         notes: List[str]) -> str:
    """The review URL. Retries once with every comment in the review body when GitHub refuses the inline anchors.

    A timeout is never retried: GitHub may already have accepted the review, and a retry would post it twice.
    """
    payload = build_payload(plan, summary, selected, event, notes)
    payload_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    try:
        return gh.post_review(plan["repo"], plan["pr"], str(payload_path))
    except CommandError as first:
        if "comments" not in payload or isinstance(first, CommandTimeout):
            raise
        notes.append("Inline anchors were refused, so every comment is in this body.")
        fallback = build_payload(plan, summary, selected, event, notes, inline=False)
        payload_path.write_text(json.dumps(fallback, indent=2), encoding="utf-8")
        try:
            return gh.post_review(plan["repo"], plan["pr"], str(payload_path))
        except CommandError as second:
            raise CommandError(f"{first}; retry without inline comments also failed: {second}") from None


def note_head_after_post(gh: Gh, plan: dict, event: Event, notes: List[str]) -> bool:
    """Whether a push landed during the POST. The review is already on GitHub, so this never raises."""
    try:
        moved = gh.pr_head(plan["repo"], plan["pr"]) != plan["head"]
    except CommandError:
        notes.append("Could not re-read the PR head after posting, so a push during the POST cannot be ruled out.")
        return False
    if moved:
        notes.append(f"The PR head moved while the review was being posted; the {event.value} applies to "
                     f"{plan['head'][:9]}, not to the new commits.")
    return moved


def split_selected_by_drift(gh: Gh, plan: dict, selected: List[Finding]) -> Optional[Tuple[List[Finding], List[Finding]]]:
    """(standing, stale) for the commits pushed since the review, or None when they cannot be diffed.

    None is a force push (the reviewed head is no longer an ancestor) or a diff GitHub will not serve.
    """
    head = plan["head"]
    try:
        current = gh.pr_head(plan["repo"], plan["pr"])
        if gh.compare_status(plan["repo"], head, current) != "ahead":
            return None
        pushed = diffmap.parse_diff(gh.compare_diff(plan["repo"], head, current))
    except CommandError:
        return None
    return split_by_drift(selected, pushed)


def close_ledger(ledger: Ledger, plan: dict, findings: List[Finding], chosen: Set[int], event: Optional[Event],
                 url: Optional[str], stale: Set[int] = frozenset()) -> None:
    for finding in findings:
        if finding.number in chosen:
            ledger.set_disposition(finding.ledger_key, Disposition.POSTED, f"posted in {url}")
        elif finding.number in stale:
            ledger.set_disposition(finding.ledger_key, Disposition.DROPPED,
                                   "commits pushed during the review changed the code it points at")
        else:
            ledger.set_disposition(finding.ledger_key, Disposition.DECLINED, "the reviewer chose not to post it")
    ledger.close_pass(plan["head"], posted=len(chosen), verdict=event.value if event else None, review_url=url)
    ledger.save()


def post(repo: str, pr: int, selection: str, *, gh: Gh, root: Path, approve: bool = False,
         dry_run: bool = False) -> dict:
    """Raises FindingsError, SelectionError, LedgerError or CommandError; nothing is recorded when posting fails."""
    dirs = Dirs(root, repo, pr)
    plan = read_json(dirs.run / "plan.json")
    stored = read_json(dirs.run / "findings.json")
    findings = [Finding.from_json(item) for item in stored.get("findings") or []]
    chosen = parse_selection(selection, findings)
    selected = [f for f in findings if f.number in chosen]
    ledger = Ledger.load(dirs.ledger)

    state, head = gh.pr_status(repo, pr)
    if state != "OPEN":
        return {"status": "ok", "outcome": "skipped", "posted": 0, "event": None, "url": None,
                "reason": f"the PR is {state.lower()}"}
    head_moved = head != plan["head"]
    notes: List[str] = []
    stale: List[Finding] = []
    if head_moved:
        drift = split_selected_by_drift(gh, plan, selected)
        if drift is None:
            # Nothing is recorded: the pass stays open, so the next review covers the same range at the new head.
            return {"status": "ok", "outcome": "no-op", "posted": 0, "event": None, "url": None, "head_moved": True,
                    "reason": "the PR head was rewritten during the review; it needs a review of the new head"}
        selected, stale = drift
        notes.append(f"The PR head moved during the review. {len(selected)} finding(s) still apply to "
                     f"{plan['head'][:9]}; {len(stale)} point at code the new commits changed and are left to the "
                     "next pass.")
    posting = {f.number for f in selected}
    dropped = {f.number for f in stale}

    if not selected and (not approve or head_moved):
        if not dry_run:
            close_ledger(ledger, plan, findings, posting, None, None, dropped)
        return {"status": "ok", "outcome": "skipped" if findings else "no-op", "posted": 0, "event": None,
                "url": None, "head_moved": head_moved}

    unreviewed = list(plan.get("unreviewed") or [])
    verdict = decide_verdict(any(f.blocking for f in selected), own_pr=plan.get("own_pr", False),
                             draft=plan.get("draft", False), unreviewed=bool(unreviewed))
    event = verdict.event
    if event is None:
        # Nothing is recorded: the pass stays open, so the next review covers the same range again.
        return {"status": "ok", "outcome": "skipped", "posted": 0, "event": None, "url": None,
                "reason": verdict.withheld}
    if unreviewed:
        notes.append(f"Not reviewed: {', '.join(unreviewed)}.")
    summary = str(stored.get("summary") or "")
    if dry_run:
        return {"status": "ok", "outcome": "skipped", "dry_run": True, "event": event.value,
                "head_moved": head_moved, "payload": build_payload(plan, summary, selected, event, notes)}
    url = send(gh, plan, dirs.run / "review.json", summary, selected, event, notes)
    # GitHub has no conditional review create, so a push during the POST can only be detected afterwards.
    moved_during_post = False if head_moved else note_head_after_post(gh, plan, event, notes)
    close_ledger(ledger, plan, findings, posting, event, url, dropped)
    return {"status": "ok", "outcome": "posted", "posted": len(selected), "event": event.value, "url": url,
            "head_moved": head_moved or moved_during_post, "notes": notes}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("repo")
    parser.add_argument("pr", type=int)
    parser.add_argument("--select", required=True, help="all, none, or finding numbers such as 1,3,5")
    parser.add_argument("--approve", action="store_true", help="with nothing selected, post a plain approval")
    parser.add_argument("--dry-run", action="store_true", help="print the payload and post nothing")
    args = parser.parse_args(argv)
    try:
        result = post(args.repo, args.pr, args.select, gh=Gh(), root=state_root(), approve=args.approve,
                      dry_run=args.dry_run)
    except (FindingsError, SelectionError, LedgerError, CommandError) as exc:
        print(json.dumps({"status": "error", "outcome": "failed", "error": str(exc)}))
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
