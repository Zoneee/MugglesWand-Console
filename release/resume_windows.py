"""Recheck deferred Windows publications after a trusted main workflow completes."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.parse import urlencode

from build_windows import git
from merged_main import MAIN, REPOSITORY, SHA, merged_pull_request
from publish_windows import API, pending_predecessor, poll_release, release_records, release_request, report
from release_version import FAILED_RELEASE_RUNS, published_tags

WORKFLOW = ".github/workflows/windows-offline.yml"
EVENT = "console-release-resume"
DEFERRED_STEP = "Record predecessor wait"
ACTIONS = f"{API}/repos/{REPOSITORY}/actions"
RUNS = f"{ACTIONS}/workflows/windows-offline.yml/runs"


@dataclass(frozen=True)
class Source:
    commit: str
    run_id: int
    attempt: int

    def __post_init__(self):
        if (not isinstance(self.commit, str) or not SHA.fullmatch(self.commit)
                or self.commit == "0" * 40
                or any(type(value) is not int or value < 1 for value in (self.run_id, self.attempt))):
            raise ValueError("Invalid release recovery source")

    @property
    def title(self):
        return f"Resume Windows release {self.commit}/{self.run_id}/{self.attempt}"


def action_read(url):
    # This public repository already uses these anonymous, read-only Actions endpoints.
    return release_request("Read upstream Windows workflow evidence", url, authenticated=False)


def action_rows(url, key):
    result = action_read(url)
    if (not isinstance(result, dict) or not isinstance(rows := result.get(key), list)
            or type(result.get("total_count")) is not int or result["total_count"] != len(rows)
            or not all(isinstance(row, dict) for row in rows)):
        raise ValueError("Incomplete GitHub Actions evidence")
    return rows


def trusted_run(run, event):
    return (run.get("event") == event and run.get("path") == WORKFLOW
            and run.get("head_branch") == "main"
            and all(isinstance(run.get(key), dict) and run[key].get("full_name") == REPOSITORY
                    for key in ("repository", "head_repository")))


def source_run(commit):
    query = urlencode(dict(head_sha=commit, branch="main", event="push", per_page=100))
    runs = action_rows(f"{RUNS}?{query}", "workflow_runs")
    if not runs:
        return None
    if len(runs) != 1 or not trusted_run(runs[0], "push") or runs[0].get("head_sha") != commit:
        raise ValueError(f"Unconfirmed upstream main workflow for {commit}")
    return runs[0]


def matches_source(run, source):
    return (run is not None and run.get("id") == source.run_id and run.get("run_attempt") == source.attempt
            and run.get("status") == "completed" and run.get("conclusion") == "success")


def completed_jobs(run_id, head_sha):
    jobs = action_rows(f"{ACTIONS}/runs/{run_id}/jobs?filter=latest&per_page=100", "jobs")
    by_name = {}
    for job in jobs:
        name = job.get("name")
        if (not isinstance(name, str) or name in by_name or job.get("run_id") != run_id
                or job.get("head_sha") != head_sha or job.get("status") != "completed"):
            raise ValueError(f"Unconfirmed jobs for run {run_id}")
        by_name[name] = job
    return by_name


def job_conclusions(jobs, expected):
    return all(jobs.get(name, {}).get("conclusion") == outcome for name, outcome in expected.items())


def passed_step(job, step):
    return any(entry.get("name") == step and entry.get("conclusion") == "success"
               for entry in job.get("steps", []) if isinstance(entry, dict))


def deferred_source(source, run):
    if not matches_source(run, source):
        return False
    jobs = completed_jobs(source.run_id, source.commit)
    expected = {"merged-main": "success", "release-version": "success",
                "tests (ubuntu-latest)": "success", "tests (windows-2025)": "success",
                "windows-zip": "skipped", "publish": "skipped"}
    return (job_conclusions(jobs, expected)
            and passed_step(jobs["release-version"], DEFERRED_STEP)
            and passed_step(jobs["tests (ubuntu-latest)"],
                            "Run xvfb-run -a python -m unittest -v tests.gui.alpha_regression")
            and passed_step(jobs["tests (windows-2025)"], "Run python -m unittest -v tests.gui.alpha_regression")
            and matches_source(source_run(source.commit), source))


def main_event(kind):
    if (os.environ.get("GITHUB_EVENT_NAME") != kind or os.environ.get("GITHUB_REF") != MAIN
            or os.environ.get("GITHUB_REPOSITORY") != REPOSITORY):
        raise ValueError("Release recovery requires an upstream main event")
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    if event.get("repository", {}).get("full_name") != REPOSITORY:
        raise ValueError("Unexpected release recovery repository")
    return event


def require_resume_source(commit=None):
    event = main_event("repository_dispatch")
    if (event.get("action") != EVENT or event.get("sender", {}).get("login") != "github-actions[bot]"
            or event.get("sender", {}).get("type") != "Bot"
            or os.environ.get("GITHUB_WORKFLOW_REF") != f"{REPOSITORY}/{WORKFLOW}@{MAIN}"):
        raise ValueError("Untrusted release recovery dispatch")
    payload = event["client_payload"]
    source = Source(payload["commit"], payload["run_id"], payload["attempt"])
    if commit is not None and source.commit != commit:
        raise ValueError("Recovery dispatch has a different candidate")
    if source.commit not in git("rev-list", "--first-parent", os.environ["GITHUB_SHA"]).splitlines():
        raise ValueError("Recovery candidate is outside upstream main's first-parent history")
    if not deferred_source(source, source_run(source.commit)):
        raise ValueError("Recovery source lacks completed main tests or a verified deferral")
    return source


def describe_run(run):
    if run is None:
        return "run unknown"
    return f"run {run.get('id', 'unknown')}, attempt {run.get('run_attempt', 'unknown')}, " \
        f"{run.get('status') or 'unknown'} / {run.get('conclusion') or 'no conclusion'}"


def ready_source(commits, records):
    """Consider just the first unreleased eligible merge past the last public anchor."""
    published = published_tags(records)
    unpublished = []
    for commit in commits:
        if commit in published:
            break
        unpublished.append(commit)
    for commit in reversed(unpublished):
        if commit in FAILED_RELEASE_RUNS or merged_pull_request(commit) is None:
            continue
        run = source_run(commit)
        if run is None or run.get("status") != "completed" or run.get("conclusion") != "success":
            report(f"Recovery held at {commit}: {describe_run(run)}. A successful source run is required.")
            return None
        source = Source(commit, run["id"], run["run_attempt"])
        if not deferred_source(source, run):
            report(f"Recovery held at {commit}: {describe_run(run)}. No successful deferral with passing checks.")
            return None
        prior = pending_predecessor(REPOSITORY, commit, records, commits[commits.index(commit) + 1:],
                                    merged_pull_request)
        if prior is not None:
            report(f"Recovery held for {commit} by predecessor {prior}: {describe_run(source_run(prior))}.")
            return None
        return source, run
    return None


def matching_dispatches(source, since):
    date = datetime.fromisoformat(since)
    if date.tzinfo is None:
        raise ValueError("Recovery source lacks a timed GitHub run")
    query = urlencode(dict(branch="main", event="repository_dispatch", created=f">={since}", per_page=100))
    runs = action_rows(f"{RUNS}?{query}", "workflow_runs")
    return [run for run in runs if trusted_run(run, "repository_dispatch") and run.get("display_title") == source.title]


def dispatched(source, since):
    return any(consumes_dispatch(run) for run in matching_dispatches(source, since))


def consumes_dispatch(run):
    if run.get("status") != "completed" or run.get("conclusion") != "success":
        return True
    jobs = completed_jobs(run["id"], run["head_sha"])
    # A recovery that also deferred is eligible for a fresh signal once
    # the same predecessor check has cleared.
    return not (job_conclusions(jobs, {"release-version": "success", "windows-zip": "skipped", "publish": "skipped"})
                and passed_step(jobs["release-version"], DEFERRED_STEP))


def duplicate_recovery(source, run_id):
    origin = source_run(source.commit)
    if not matches_source(origin, source):
        raise ValueError("The original main run changed before recovery")
    return any(row["id"] < run_id and consumes_dispatch(row)
               for row in matching_dispatches(source, origin["created_at"]))


def reconcile():
    event = main_event("workflow_run")
    signal = event["workflow_run"]
    if (event.get("action") != "completed" or signal.get("status") != "completed"
            or not isinstance(run_id := signal.get("id"), int)
            or signal.get("event") not in ("push", "repository_dispatch")
            or not trusted_run(signal, signal["event"])):
        raise ValueError("Untrusted workflow completion")
    current = action_read(f"{ACTIONS}/runs/{run_id}")
    if (current.get("id") != run_id or not trusted_run(current, signal["event"])
            or current.get("head_sha") != signal.get("head_sha")):
        raise ValueError("Workflow completion does not match GitHub readback")
    if current.get("status") != "completed" or current.get("run_attempt") != signal.get("run_attempt"):
        report(f"Awaiting current attempt of signal run {run_id}.")
        return

    if git("rev-parse", "HEAD") != os.environ["GITHUB_SHA"]:
        raise ValueError("Recovery must scan the trusted main checkout")
    commits = git("rev-list", "--first-parent", "HEAD").splitlines()
    records = poll_release("Read publication history for recovery", lambda: release_records(REPOSITORY))
    if not (ready := ready_source(commits, records)):
        return
    source, run = ready
    if dispatched(source, run["created_at"]):
        report(f"Recovery already requested for {source.commit}, {describe_run(run)}.")
        return
    prior_ids = {row["id"] for row in matching_dispatches(source, run["created_at"])}
    payload = dict(event_type=EVENT, client_payload=dict(commit=source.commit, run_id=source.run_id,
                                                         attempt=source.attempt))
    subprocess.run(["gh", "api", "--hostname", "github.com", "--method", "POST",
                    f"repos/{REPOSITORY}/dispatches", "--input", "-"],
                   input=json.dumps(payload), encoding="utf-8", check=True, timeout=20)
    # Bound the acknowledgement wait so the next observer normally sees this run
    # before releasing another dispatch for the same source attempt.
    for delay in (0, 2, 4, 8):
        if delay:
            time.sleep(delay)
        if any(row.get("id") not in prior_ids for row in matching_dispatches(source, run["created_at"])):
            report(f"Requested recovery for {source.commit}, {describe_run(run)}.")
            return
    raise ValueError(f"Recovery request for {source.commit} accepted but not yet visible in Actions")


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--identify"]:
            source = require_resume_source()
            if duplicate_recovery(source, int(os.environ["GITHUB_RUN_ID"])):
                report(f"Recovery already owns {source.commit} from original run {source.run_id}.")
                raise SystemExit(0)
            number = merged_pull_request(source.commit)
            if number is None:
                raise ValueError("Recovery candidate is not a verified upstream main merge")
            with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
                print(f"pull-request={number}\ncommit={source.commit}", file=output)
        elif not sys.argv[1:]:
            reconcile()
        else:
            raise ValueError("Unexpected recovery operation")
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Windows release recovery stopped: {error}") from None
