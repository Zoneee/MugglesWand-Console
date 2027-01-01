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
from urllib.parse import urlencode, urlsplit

from build_windows import git
from merged_main import MAIN, REPOSITORY, SHA, merged_pull_request
from publish_windows import (API, RETRY_DELAYS, ReleaseRequestError, candidate_version_seed, pending_predecessor,
                             poll_release, release_records, release_request, remote_tag_refs, report,
                             verify_public_recovery, verify_tag)
from release_version import FAILED_RELEASE_RUNS, published_tags, release_build, select_version

WORKFLOW = ".github/workflows/windows-offline.yml"
RECHECK_WORKFLOW = ".github/workflows/windows-release-recheck.yml"
EVENT = "console-release-resume"
RECHECK_EVENT = "console-release-recheck"
DEFERRED_STEP = "Record predecessor wait"
ALLOCATE_STEP = "Resolve the version from upstream main and release history"
ACTIONS = f"{API}/repos/{REPOSITORY}/actions"
RUNS = f"{ACTIONS}/workflows/windows-offline.yml/runs"
ACTION_READ_BACKOFF = (2, 5, 10, 0)
ACTION_READ_WAIT_BUDGET = 45
ACTION_RATE_LIMIT_WAIT_BUDGET = 120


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


# This original run stopped at the verified Alpha.7 metadata error before
# packaging. It must still be released in order, with the normal Windows jobs.
VERSION_FAILURE_SOURCE = Source("f1a3bc994386893716b880ab78ac7562a4d41496", 53146577771, 1)
VERSION_FAILURE_JOB = 164576188215

# The official log for job 164612463967 records the Actions evidence GET 403
# during version allocation, before any packaging or publishing.
EVIDENCE_FAILURE_SOURCE = Source("fb48a1bf1a9719e059448a24e3d3ec2b5c0ceeda", 53153667942, 1)
EVIDENCE_FAILURE_RUN = 53158164253
EVIDENCE_FAILURE_CHECKOUT = "bdc3d70d262c273e7031d4d6977caef939f733fb"
EVIDENCE_FAILURE_JOB = 164612463967

# Job 164633319686 accepted both exact Alpha.11 ZIPs, then failed on the
# read-only source check at 16:19:22Z before calling the release mutation API.
PUBLISH_READ_FAILURE_SOURCE = Source("91858cdccb29329b3c336c90a38e2fb17eed6dd3", 53155768105, 1)
PUBLISH_READ_FAILURE_RUN = 53164083266
PUBLISH_READ_FAILURE_CHECKOUT = "09dbee8d8f8174b02fbaa8f037c70de62b3826b3"
PUBLISH_READ_FAILURE_JOB = 164633319686
PUBLISH_READ_FAILURE_ARTIFACT = 18410813706
PUBLISH_READ_FAILURE_ARTIFACT_DIGEST = "sha256:3444fb6d1405792a85d11231c248b314ce7ab6a598b6ca679d4cbe99fafa0105"
PUBLISH_READ_FAILURE_VERSION = "5.0.0-alpha.11"
PUBLISH_STEP = ('Run python3 release/publish_windows.py --candidate candidate --source accepted-source '
                '--commit "$CANDIDATE_SHA" --version "$CONSOLE_VERSION" --publish')


def action_read(url):
    # Keep public Actions evidence reads on the existing anonymous API route.
    route = urlsplit(url)
    upstream = urlsplit(ACTIONS)
    if ((route.scheme, route.netloc) != (upstream.scheme, upstream.netloc)
            or not route.path.startswith(upstream.path + "/") or "%" in route.path
            or any(part in (".", "..") for part in route.path.split("/"))):
        raise ValueError("Untrusted upstream Windows workflow evidence endpoint")
    phase = f"Read upstream Windows workflow evidence ({route.path.removeprefix(upstream.path)})"
    waited = 0
    for fallback in ACTION_READ_BACKOFF:
        try:
            return release_request(phase, url, authenticated=False)
        except ReleaseRequestError as error:
            if not fallback or not error.transient:
                raise
            is_throttle = error.status in (403, 429) and error.retry_after is not None
            if error.status in (403, 429) and not is_throttle:
                raise
            budget = ACTION_RATE_LIMIT_WAIT_BUDGET if is_throttle else ACTION_READ_WAIT_BUDGET
            delay = max(fallback, error.retry_after or 0)
            if waited + delay > budget:
                report(f"{error}; server retry delay exceeds the remaining evidence-read budget.")
                raise
            report(f"{error}; retrying evidence read in {delay:g}s.")
            time.sleep(delay)
            waited += delay


def action_rows(url, key):
    result = action_read(url)
    if (not isinstance(result, dict) or not isinstance(rows := result.get(key), list)
            or type(result.get("total_count")) is not int or result["total_count"] != len(rows)
            or not all(isinstance(row, dict) for row in rows)):
        raise ValueError("Incomplete GitHub Actions evidence")
    return rows


def trusted_run(run, event, workflow=WORKFLOW):
    return (run.get("event") == event and run.get("path") == workflow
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
    if source.commit == PUBLISH_READ_FAILURE_SOURCE.commit and source != PUBLISH_READ_FAILURE_SOURCE:
        return False
    expected = "failure" if source == VERSION_FAILURE_SOURCE else "success"
    return (run is not None and trusted_run(run, "push") and run.get("head_sha") == source.commit
            and run.get("id") == source.run_id and run.get("run_attempt") == source.attempt
            and run.get("status") == "completed" and run.get("conclusion") == expected)


def read_source(source):
    return action_read(f"{ACTIONS}/runs/{source.run_id}")


def completed_jobs(run_id, head_sha, *, attempt=None):
    route = (f"/attempts/{attempt}/jobs?per_page=100" if attempt is not None
             else "/jobs?filter=latest&per_page=100")
    jobs = action_rows(f"{ACTIONS}/runs/{run_id}{route}", "jobs")
    by_name = {}
    for job in jobs:
        name = job.get("name")
        if (not isinstance(name, str) or name in by_name or job.get("run_id") != run_id
                or job.get("head_sha") != head_sha or job.get("status") != "completed"
                or (attempt is not None and job.get("run_attempt") != attempt)):
            raise ValueError(f"Unconfirmed jobs for run {run_id}")
        by_name[name] = job
    return by_name


def job_conclusions(jobs, expected):
    return all(jobs.get(name, {}).get("conclusion") == outcome for name, outcome in expected.items())


def passed_step(job, step):
    return any(entry.get("name") == step and entry.get("conclusion") == "success"
               for entry in job.get("steps", []) if isinstance(entry, dict))


def step_ended(job, name, conclusion):
    steps = [entry.get("conclusion") for entry in job.get("steps", [])
             if isinstance(entry, dict) and entry.get("name") == name]
    return steps == [conclusion]


def deferred_source(source, run):
    """Verify the original checks and why packaging was never entered."""
    if not matches_source(run, source):
        return False
    jobs = completed_jobs(source.run_id, source.commit, attempt=source.attempt)
    version_failed = source == VERSION_FAILURE_SOURCE
    expected = {"merged-main": "success", "release-version": "failure" if version_failed else "success",
                "tests (ubuntu-latest)": "success", "tests (windows-2025)": "success",
                "windows-zip": "skipped", "publish": "skipped"}
    if not (job_conclusions(jobs, expected)
            and passed_step(jobs["tests (ubuntu-latest)"],
                            "Run xvfb-run -a python -m unittest -v tests.gui.alpha_regression")
            and passed_step(jobs["tests (windows-2025)"], "Run python -m unittest -v tests.gui.alpha_regression")):
        return False
    allocation = jobs["release-version"]
    if version_failed:
        if not (allocation.get("id") == VERSION_FAILURE_JOB
                and all(jobs[name].get("run_attempt") == source.attempt for name in expected)
                and passed_step(jobs["tests (ubuntu-latest)"], "Run xvfb-run -a python release/check_console.py")
                and passed_step(jobs["tests (windows-2025)"], "Run python release/check_console.py")
                and step_ended(allocation, ALLOCATE_STEP, "failure")
                and step_ended(allocation, DEFERRED_STEP, "skipped")
                and not action_rows(f"{ACTIONS}/runs/{source.run_id}/artifacts?per_page=100", "artifacts")):
            return False
    elif not passed_step(allocation, DEFERRED_STEP):
        return False
    return matches_source(read_source(source), source)


def main_event(kind):
    if (os.environ.get("GITHUB_EVENT_NAME") != kind or os.environ.get("GITHUB_REF") != MAIN
            or os.environ.get("GITHUB_REPOSITORY") != REPOSITORY):
        raise ValueError("Release recovery requires an upstream main event")
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    if event.get("repository", {}).get("full_name") != REPOSITORY:
        raise ValueError("Unexpected release recovery repository")
    return event


def bot_dispatch(action, workflow):
    event = main_event("repository_dispatch")
    if (event.get("action") != action or event.get("sender", {}).get("login") != "github-actions[bot]"
            or event.get("sender", {}).get("type") != "Bot"
            or os.environ.get("GITHUB_WORKFLOW_REF") != f"{REPOSITORY}/{workflow}@{MAIN}"):
        raise ValueError("Untrusted release recovery dispatch")
    return event["client_payload"]


def require_resume_source(commit=None):
    payload = bot_dispatch(EVENT, WORKFLOW)
    source = Source(payload["commit"], payload["run_id"], payload["attempt"])
    if commit is not None and source.commit != commit:
        raise ValueError("Recovery dispatch has a different candidate")
    if source.commit not in git("rev-list", "--first-parent", os.environ["GITHUB_SHA"]).splitlines():
        raise ValueError("Recovery candidate is outside upstream main's first-parent history")
    if not deferred_source(source, read_source(source)):
        raise ValueError("Recovery source lacks completed main tests or a verified unbuilt release")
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
        if run is None or run.get("status") != "completed":
            report(f"Recovery held at {commit}: {describe_run(run)}. A completed source run is required.")
            return None
        source = Source(commit, run["id"], run["run_attempt"])
        if not deferred_source(source, run):
            report(f"Recovery held at {commit}: {describe_run(run)}. No verified unbuilt release with passing checks.")
            return None
        prior = pending_predecessor(REPOSITORY, commit, records, commits[commits.index(commit) + 1:],
                                    merged_pull_request)
        if prior is not None:
            report(f"Recovery held for {commit} by predecessor {prior}: {describe_run(source_run(prior))}.")
            return None
        if source == PUBLISH_READ_FAILURE_SOURCE:
            version = select_version(records, commit, seed=candidate_version_seed(commit))
            require_clean_publish_recovery(commit, records, version)
            if git("rev-parse", f"{commits[0]}:.github/workflows") != git(
                    "rev-parse", f"{commit}:.github/workflows"):
                raise ValueError("Alpha.11 recovery requires the same upstream workflow tree")
        if source in (VERSION_FAILURE_SOURCE, EVIDENCE_FAILURE_SOURCE):
            if any((identity := release_build(record)) and identity.commit == commit for record in records):
                raise ValueError("The known prebuild failure unexpectedly already has a release record")
            version = select_version(records, commit, seed=candidate_version_seed(commit))
            requires_tag = source == EVIDENCE_FAILURE_SOURCE and bool(git(
                "diff", "--name-only", "--no-renames", "--diff-filter=AM",
                commits[0], commit, "--", ".github/workflows/"))
            verify_tag(REPOSITORY, f"v{version}", commit, required=requires_tag)
        return source, run
    return None


def matching_dispatches(source, since):
    date = datetime.fromisoformat(since)
    if date.tzinfo is None:
        raise ValueError("Recovery source lacks a timed GitHub run")
    query = urlencode(dict(branch="main", event="repository_dispatch", created=f">={since}", per_page=100))
    runs = action_rows(f"{RUNS}?{query}", "workflow_runs")
    return [run for run in runs if trusted_run(run, "repository_dispatch") and run.get("display_title") == source.title]


def require_clean_publish_recovery(commit, records, version):
    tag = f"v{PUBLISH_READ_FAILURE_VERSION}"
    if version != PUBLISH_READ_FAILURE_VERSION or any(
            record.get("tag_name") == tag or record.get("target_commitish") == commit
            or ((identity := release_build(record)) and identity.commit == commit) for record in records):
        raise ValueError("The Alpha.11 recovery already has a Release or a different allocation")
    refs = remote_tag_refs(REPOSITORY)
    if f"refs/tags/{tag}" in refs or commit in refs.values():
        raise ValueError("The Alpha.11 recovery already has a tag")


def pinned_publish_read_failure(run):
    return (trusted_run(run, "repository_dispatch") and run.get("id") == PUBLISH_READ_FAILURE_RUN
            and run.get("head_sha") == PUBLISH_READ_FAILURE_CHECKOUT
            and run.get("display_title") == PUBLISH_READ_FAILURE_SOURCE.title
            and run.get("actor", {}).get("login") == "github-actions[bot]"
            and type(run.get("run_attempt")) is int and run["run_attempt"] == 1
            and (run.get("status"), run.get("conclusion")) == ("completed", "failure"))


def verified_publish_read_failure(run):
    if not pinned_publish_read_failure(run):
        return False
    jobs = completed_jobs(PUBLISH_READ_FAILURE_RUN, PUBLISH_READ_FAILURE_CHECKOUT, attempt=1)
    states = {"merged-main": "success", "tests": "skipped", "release-version": "success",
              "windows-zip": "success", "publish": "failure", "signal-recheck": "skipped"}
    if not job_conclusions(jobs, states):
        return False
    publish_job, zip_job = jobs["publish"], jobs["windows-zip"]
    failed_steps = [step.get("name") for step in publish_job.get("steps", [])
                    if isinstance(step, dict) and step.get("conclusion") == "failure"]
    if not (publish_job.get("id") == PUBLISH_READ_FAILURE_JOB and failed_steps == [PUBLISH_STEP]
            and passed_step(publish_job, "Run actions/download-artifact@v4")
            and passed_step(jobs["release-version"], ALLOCATE_STEP)
            and passed_step(zip_job, "Accept the exact pair on an isolated Windows profile")
            and passed_step(zip_job, "Verify the Windows software receipt and ZIPs")
            and passed_step(zip_job, "Run actions/upload-artifact@v4")):
        return False
    artifact = action_read(f"{ACTIONS}/artifacts/{PUBLISH_READ_FAILURE_ARTIFACT}")
    owner = artifact.get("workflow_run") or {}
    return (artifact.get("id") == PUBLISH_READ_FAILURE_ARTIFACT and artifact.get("expired") is False
            and artifact.get("name") == f"offline-windows-{PUBLISH_READ_FAILURE_SOURCE.commit}-1"
            and artifact.get("digest") == PUBLISH_READ_FAILURE_ARTIFACT_DIGEST
            and owner.get("id") == PUBLISH_READ_FAILURE_RUN and owner.get("head_branch") == "main"
            and owner.get("head_sha") == PUBLISH_READ_FAILURE_CHECKOUT
            and owner.get("repository_id") == owner.get("head_repository_id") == 1503319384
            and pinned_publish_read_failure(action_read(f"{ACTIONS}/runs/{PUBLISH_READ_FAILURE_RUN}")))


def pinned_evidence_failure(run):
    return (trusted_run(run, "repository_dispatch") and run.get("id") == EVIDENCE_FAILURE_RUN
            and run.get("head_sha") == EVIDENCE_FAILURE_CHECKOUT
            and run.get("display_title") == EVIDENCE_FAILURE_SOURCE.title
            and run.get("actor", {}).get("login") == "github-actions[bot]"
            and type(run.get("run_attempt")) is int and run["run_attempt"] == 1
            and (run.get("status"), run.get("conclusion")) == ("completed", "failure"))


def verified_evidence_failure(source, run):
    """Read back the one known failed dispatch and prove it never built or published."""
    if source != EVIDENCE_FAILURE_SOURCE or not pinned_evidence_failure(run):
        return False
    jobs = completed_jobs(EVIDENCE_FAILURE_RUN, EVIDENCE_FAILURE_CHECKOUT)
    expected = {"merged-main": "success", "tests": "skipped", "release-version": "failure",
                "windows-zip": "skipped", "publish": "skipped", "signal-recheck": "skipped"}
    if not (job_conclusions(jobs, expected) and all(
            type(jobs[name].get("run_attempt")) is int and jobs[name]["run_attempt"] == 1 for name in expected)):
        return False
    allocation = jobs["release-version"]
    failed_steps = [step.get("name") for step in allocation.get("steps", [])
                    if isinstance(step, dict) and step.get("conclusion") == "failure"]
    return (allocation.get("id") == EVIDENCE_FAILURE_JOB and failed_steps == [ALLOCATE_STEP]
            and jobs["windows-zip"].get("steps") == [] and jobs["publish"].get("steps") == []
            and step_ended(allocation, DEFERRED_STEP, "skipped")
            and not action_rows(f"{ACTIONS}/runs/{EVIDENCE_FAILURE_RUN}/artifacts?per_page=100", "artifacts")
            and pinned_evidence_failure(action_read(f"{ACTIONS}/runs/{EVIDENCE_FAILURE_RUN}"))
            and deferred_source(source, read_source(source)))


def consumes_dispatch(run, source=None):
    if source == PUBLISH_READ_FAILURE_SOURCE:
        return not verified_publish_read_failure(run)
    if source == EVIDENCE_FAILURE_SOURCE:
        # Only the pinned prebuild failure can admit one new dispatch. Any
        # other dispatch for this source occupies its slot, even if it fails.
        return not verified_evidence_failure(source, run)
    if run.get("status") != "completed" or run.get("conclusion") != "success":
        return True
    jobs = completed_jobs(run["id"], run["head_sha"])
    # A recovery that also deferred is eligible for a fresh signal once
    # the same predecessor check has cleared.
    return not (job_conclusions(jobs, {"release-version": "success", "windows-zip": "skipped", "publish": "skipped"})
                and passed_step(jobs["release-version"], DEFERRED_STEP))


def duplicate_recovery(source, run_id):
    origin = read_source(source)
    if not matches_source(origin, source):
        raise ValueError("The original main run changed before recovery")
    previous = [row for row in matching_dispatches(source, origin["created_at"]) if row["id"] < run_id]
    return prior_dispatch_consumes(source, previous)


def prior_dispatch_consumes(source, previous):
    if source == PUBLISH_READ_FAILURE_SOURCE and not any(pinned_publish_read_failure(row) for row in previous):
        raise ValueError("Missing the pinned Alpha.11 failed recovery")
    return any(consumes_dispatch(row, source) for row in previous)


def trusted_main_commits():
    checkout = os.environ["GITHUB_SHA"]
    if git("rev-parse", "HEAD") != checkout:
        raise ValueError("Recovery must scan from the trusted main checkout")
    git("fetch", "--no-tags", f"https://github.com/{REPOSITORY}.git", MAIN)
    commits = git("rev-list", "--first-parent", "FETCH_HEAD").splitlines()
    if checkout not in commits:
        raise ValueError("Recovery checkout is outside current upstream main's first-parent history")
    return commits


def dispatch(event_type, **payload):
    subprocess.run(["gh", "api", "--hostname", "github.com", "--method", "POST",
                    f"repos/{REPOSITORY}/dispatches", "--input", "-"],
                   input=json.dumps(dict(event_type=event_type, client_payload=payload)),
                   encoding="utf-8", check=True, timeout=20)


def published_anchor(commit, commits, records):
    if commit not in commits:
        return False
    matches = [(record, identity) for record in records
               if (identity := release_build(record)) and identity.commit == commit
               and not identity.draft and record.get("published_at")]
    if len(matches) != 1:
        return False
    record, identity = matches[0]
    verify_public_recovery(REPOSITORY, record, identity)
    return True


def signal_publication(source=None):
    if source is None:
        source = require_resume_source()
    commits = trusted_main_commits()
    records = publication_history(source.commit)
    if not published_anchor(source.commit, commits, records):
        raise ValueError(f"Recovery publication is not verified for {source.commit}")
    if ready_source(commits, records) is None:
        return
    dispatch(RECHECK_EVENT, commit=source.commit, run_id=source.run_id, attempt=source.attempt,
             recovery_run_id=int(os.environ["GITHUB_RUN_ID"]), recovery_attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]))
    report(f"Requested next recheck after verified publication of {source.commit}.")


def successful_recovery_signal(payload, commits):
    if not isinstance(payload, dict):
        raise ValueError("Invalid publication signal payload")
    source = Source(payload["commit"], payload["run_id"], payload["attempt"])
    run_id, attempt = payload["recovery_run_id"], payload["recovery_attempt"]
    if any(type(value) is not int or value < 1 for value in (run_id, attempt)):
        raise ValueError("Invalid publication signal run or attempt")
    def publish_state():
        run = action_read(f"{ACTIONS}/runs/{run_id}")
        checkout = run.get("head_sha")
        if (not trusted_run(run, "repository_dispatch") or run.get("id") != run_id
                or run.get("run_attempt") != attempt or run.get("display_title") != source.title
                or checkout not in commits or source.commit not in commits[commits.index(checkout):]
                or run.get("actor", {}).get("login") != "github-actions[bot]"):
            raise ValueError("Publication signal does not match a trusted recovery attempt")
        workflow_state = run.get("status"), run.get("conclusion")
        if workflow_state not in (("in_progress", None), ("completed", "success")):
            return "unverified"

        url = f"{ACTIONS}/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"
        jobs = [job for job in action_rows(url, "jobs") if job.get("name") == "publish"]
        if (len(jobs) != 1 or jobs[0].get("run_id") != run_id or jobs[0].get("run_attempt") != attempt
                or jobs[0].get("head_sha") != checkout):
            return "unverified"
        job_state = jobs[0].get("status"), jobs[0].get("conclusion")
        if job_state == ("in_progress", None):
            return "pending"
        return "success" if job_state == ("completed", "success") else "unverified"

    # Wait for the job, leaving API backoff and Retry-After to action_read.
    for delay in (*RETRY_DELAYS, 0):
        state = publish_state()
        if state != "pending" or not delay:
            if state == "success" and deferred_source(source, read_source(source)):
                return source.commit
            break
        report(f"Recovery publish job is still running. Checking again in {delay}s.")
        time.sleep(delay)
    return None


def push_completion():
    event = main_event("workflow_run")
    signal = event["workflow_run"]
    if (event.get("action") != "completed" or signal.get("status") != "completed"
            or type(run_id := signal.get("id")) is not int or not trusted_run(signal, "push")):
        raise ValueError("Untrusted workflow completion")
    current = action_read(f"{ACTIONS}/runs/{run_id}")
    if (current.get("id") != run_id or not trusted_run(current, "push")
            or current.get("head_sha") != signal.get("head_sha")):
        raise ValueError("Workflow completion does not match GitHub readback")
    if current.get("status") != "completed" or current.get("run_attempt") != signal.get("run_attempt"):
        report(f"Awaiting current attempt of signal run {run_id}.")
        return False
    return True


def publication_history(commit=None):
    return poll_release("Read publication history for recovery", lambda: release_records(REPOSITORY),
                        ready=lambda records: commit is None or commit in published_tags(records))


def accepted_receipt(name):
    query = urlencode(dict(name=name, per_page=100))
    for artifact in action_rows(f"{ACTIONS}/artifacts?{query}", "artifacts"):
        owner = artifact.get("workflow_run") or {}
        if artifact.get("name") != name or artifact.get("expired") is not False or owner.get("head_branch") != "main":
            continue
        run_id = owner["id"]
        if type(run_id) is not int or not SHA.fullmatch(owner.get("head_sha") or ""):
            raise ValueError("Incomplete dispatch receipt provenance")
        run = action_read(f"{ACTIONS}/runs/{run_id}")
        if run.get("id") == run_id and run.get("head_sha") == owner.get("head_sha") and any(
                trusted_run(run, event, RECHECK_WORKFLOW) for event in ("workflow_run", "repository_dispatch")):
            return True
    return False


def reconcile():
    publication_signal = os.environ.get("GITHUB_EVENT_NAME") == "repository_dispatch"
    if publication_signal:
        payload = bot_dispatch(RECHECK_EVENT, RECHECK_WORKFLOW)
    elif not push_completion():
        return

    commits = trusted_main_commits()
    published_commit = None
    if publication_signal:
        published_commit = successful_recovery_signal(payload, commits)
        if not published_commit:
            report("Recheck held: the recovery publish job is unverified.")
            return

    records = publication_history(published_commit)
    if published_commit and not published_anchor(published_commit, commits, records):
        report(f"Recheck held: public release for {published_commit} is unverified.")
        return
    if not (ready := ready_source(commits, records)):
        return
    source, run = ready
    previous = matching_dispatches(source, run["created_at"])
    if prior_dispatch_consumes(source, previous):
        report(f"Recovery already requested for {source.commit}, {describe_run(run)}.")
        return
    prior_ids = {row["id"] for row in previous}
    # A proven re-deferral opens a new generation; an unlisted run does not.
    name = f"resume-accepted-{source.commit}-{source.run_id}-{source.attempt}-{max(prior_ids, default=0)}"
    if accepted_receipt(name):
        report(f"Recovery already accepted for {source.commit}; awaiting Actions visibility.")
        return
    dispatch(EVENT, commit=source.commit, run_id=source.run_id, attempt=source.attempt)
    report(f"Recovery request accepted for {source.commit}, {describe_run(run)}.")
    try:
        for delay in (0, 2, 4, 8, 16):
            if delay:
                time.sleep(delay)
            if any(row["id"] not in prior_ids for row in matching_dispatches(source, run["created_at"])):
                return
    except (ValueError, KeyError) as error:
        report(f"Actions visibility read failed after dispatch acceptance: {error}")
    report(f"Recovery run for {source.commit} is not yet visible; retaining its accepted dispatch receipt.")
    receipt = Path(os.environ["RUNNER_TEMP"]) / "console-release-dispatch.json"
    receipt.write_text(json.dumps(dict(commit=source.commit, run_id=source.run_id, attempt=source.attempt,
                                       recheck_run_id=os.environ["GITHUB_RUN_ID"], prior_runs=sorted(prior_ids))),
                       encoding="utf-8")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"receipt={name}", file=output)


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--identify"]:
            source = require_resume_source()
            if source.commit not in trusted_main_commits():
                raise ValueError("Recovery candidate is outside current upstream main's first-parent history")
            if duplicate_recovery(source, int(os.environ["GITHUB_RUN_ID"])):
                report(f"Recovery already owns {source.commit} from original run {source.run_id}.")
                raise SystemExit(0)
            number = merged_pull_request(source.commit)
            if number is None:
                raise ValueError("Recovery candidate is not a verified upstream main merge")
            with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
                print(f"pull-request={number}\ncommit={source.commit}", file=output)
        elif sys.argv[1:] == ["--signal-published"]:
            signal_publication()
        elif not sys.argv[1:]:
            reconcile()
        else:
            raise ValueError("Unexpected recovery operation")
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Windows release recovery stopped: {error}") from None
