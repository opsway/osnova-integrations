"""A completed workflow run, in the light of the runs before it.

A webhook says how one run ended, never how the one before it did. The connector
needs both: a success is news only when it ends a red stretch, and every failure in
one red stretch is one episode in Mind, named by the last green run before it.

Only a verdict counts as "before": a run cancelled by a newer push, or skipped, says
nothing about whether the code was red, so it is looked through. A re-run keeps its
run number, so for a second attempt the first attempt is the run before it.
"""

from __future__ import annotations

from .github import RUNS_WINDOW

# Conclusions that say nothing about the code (GitHub's names).
NO_VERDICT = ("cancelled", "skipped", "neutral", "stale", "action_required", None)


def context(run: dict, earlier: list[dict], previous_attempt: str | None = None) -> dict:
    """`{previous_conclusion, last_success_id, window_exhausted}` for `run`, from the
    workflow's completed runs on its branch (`GitHubApp.completed_runs`) and, for a
    re-run, how its previous attempt ended."""
    number = run.get("run_number") or 0
    before = sorted((r for r in earlier if (r.get("run_number") or 0) < number),
                    key=lambda r: r["run_number"], reverse=True)
    verdicts = [r for r in before if r.get("conclusion") not in NO_VERDICT]
    green = next((r for r in verdicts if r.get("conclusion") == "success"), None)
    previous = (previous_attempt if previous_attempt not in NO_VERDICT
                else verdicts[0].get("conclusion") if verdicts else None)
    return {
        "previous_conclusion": previous,
        "last_success_id": green["id"] if green else None,
        # No green run in the window read: the red stretch began earlier, or never ended.
        "window_exhausted": green is None and len(earlier) >= RUNS_WINDOW,
    }
