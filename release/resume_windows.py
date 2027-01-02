"""Recheck deferred Windows publications after a trusted main workflow completes."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import math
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
from release_retry import (INLINE_STEP, INLINE_STOP, MAX_RETRIES, RATE_RECORD, RETRY_PLAN, SCHEDULE,
                           UPLOAD_PLAN, UPLOAD_RATE, EvidenceThrottled, emit_record, rate_name, read_archive,
                           record_throttle, reservation_name, retry_time)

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
ALPHA11_FIRST_RETRY = 53167824157
ALPHA11_FIRST_RETRY_JOB = 164642799077
ALPHA11_FIRST_RETRY_CHECKOUT = "16582601a9847fbf0943a108710011878d9624c5"
PUBLISH_STEP = ('Run python3 release/publish_windows.py --candidate candidate --source accepted-source '
                '--commit "$CANDIDATE_SHA" --version "$CONSOLE_VERSION" --publish')


def action_read(url):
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
            return release_request(phase, url)
        except ReleaseRequestError as error:
            if error.status in (403, 429):
                if error.transient and error.retry_after is not None and math.isfinite(error.retry_after):
                    raise EvidenceThrottled(phase, error) from None
                raise
            if not fallback or not error.transient:
                raise
            delay = max(fallback, error.retry_after or 0)
            if waited + delay > ACTION_READ_WAIT_BUDGET:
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


def record_recovery_throttle(error):
    # No state is persisted for pull requests, push builds, or other actors.
    if os.environ.get("GITHUB_EVENT_NAME") != "repository_dispatch":
        return
    payload = bot_dispatch(EVENT, WORKFLOW)
    source = Source(payload["commit"], payload["run_id"], payload["attempt"])
    dispatched = payload.get("retry", 0)
    started = int(os.environ.get("CONSOLE_RETRIES_STARTED") or dispatched)
    if type(dispatched) is not int or not 0 <= dispatched <= started <= MAX_RETRIES:
        raise ValueError("Unexpected Windows release retry count")
    due = record_throttle(source, started, error)
    if due is None:
        report(f"{error}; {source.title} exhausted its retry budget.")
    else:
        report(f"{error}; retained {source.title}; next eligible {datetime.fromtimestamp(due, timezone.utc).isoformat()}.")


def describe_run(run):
    if run is None:
        return "run unknown"
    return f"run {run.get('id', 'unknown')}, attempt {run.get('run_attempt', 'unknown')}, " \
        f"{run.get('status') or 'unknown'} / {run.get('conclusion') or 'no conclusion'}"


def ready_source(commits, records, *, prove=True):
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
        if prove and not deferred_source(source, run):
            report(f"Recovery held at {commit}: {describe_run(run)}. No verified unbuilt release with passing checks.")
            return None
        prior = pending_predecessor(REPOSITORY, commit, records, commits[commits.index(commit) + 1:],
                                    merged_pull_request)
        if prior is not None:
            report(f"Recovery held for {commit} by predecessor {prior}: {describe_run(source_run(prior))}.")
            return None
        if prove and source == PUBLISH_READ_FAILURE_SOURCE:
            retry_tag_preflight(source, commits, records)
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


def require_clean_publish_recovery(commit, records, version, *, pinned=False):
    tag = f"v{PUBLISH_READ_FAILURE_VERSION}"
    if version != PUBLISH_READ_FAILURE_VERSION or any(
            record.get("tag_name") == tag or record.get("target_commitish") == commit
            or ((identity := release_build(record)) and identity.commit == commit) for record in records):
        raise ValueError("The Alpha.11 recovery already has a Release or a different allocation")
    refs = remote_tag_refs(REPOSITORY)
    expected = {f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"} if pinned else set()
    if ((not pinned and f"refs/tags/{tag}" in refs)
            or any(ref not in expected and oid == commit for ref, oid in refs.items())):
        raise ValueError("The Alpha.11 recovery already has a tag")


def tag_preflight(commit, checkout, version):
    changed = git("diff", "--name-only", "--no-renames", "--diff-filter=AM", checkout, commit,
                  "--", ".github/workflows/")
    if changed:
        report(f"Workflow compatibility requires v{version} to already point at {commit}.")
    return bool(changed)


def retry_tag_preflight(source, commits, records, *, reopen=False):
    version = select_version(records, source.commit, seed=candidate_version_seed(source.commit))
    pinned = tag_preflight(source.commit, commits[0], version)
    verify_tag(REPOSITORY, f"v{version}", source.commit, required=pinned)
    if source == PUBLISH_READ_FAILURE_SOURCE:
        require_clean_publish_recovery(source.commit, records, version, pinned=pinned)
    elif reopen and any((identity := release_build(record)) and identity.commit == source.commit for record in records):
        raise ValueError("Rate-limited recovery already has a release or draft")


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


def duplicate_recovery(source, run_id, retry=0, *, commits=()):
    origin = read_source(source)
    if not matches_source(origin, source):
        raise ValueError("The original main run changed before recovery")
    previous = [row for row in matching_dispatches(source, origin["created_at"]) if row["id"] < run_id]
    if retry:
        plan = rate_plan(source, previous, commits=commits, permitted=retry, active_run=run_id)
        approved = reservation(source, retry, commits)
        if (plan is None or approved is None or plan["ordinal"] != retry
                or any(approved.get(key) != value for key, value in plan.items())
                or time.time() < plan["due"]):
            raise ValueError("No valid due reservation for the Windows release retry")
        return False
    return prior_dispatch_consumes(source, previous)


def prior_dispatch_consumes(source, previous):
    if source == PUBLISH_READ_FAILURE_SOURCE:
        if (not any(pinned_publish_read_failure(row) for row in previous)
                or not any(row.get("id") == ALPHA11_FIRST_RETRY for row in previous)):
            raise ValueError("Missing the pinned Alpha.11 recovery history; retry budget is preserved")
        # Both dispatches are known to have already happened. Only a verified
        # rate receipt/reservation in the common path may move this source.
        return True
    return any(consumes_dispatch(row, source) for row in previous)


def retry_artifact(name, *, rows=None):
    if rows is None:
        query = urlencode(dict(name=name, per_page=100))
        rows = action_rows(f"{ACTIONS}/artifacts?{query}", "artifacts")
    else:
        rows = [row for row in rows if row.get("name") == name]
    if not rows:
        return None
    if len(rows) != 1 or rows[0].get("name") != name or rows[0].get("expired") is not False:
        raise ValueError(f"Ambiguous or expired trusted retry record: {name}")
    artifact, = rows
    owner = artifact.get("workflow_run") or {}
    if (any(type(value) is not int or value < 1 for value in (artifact.get("id"), owner.get("id")))
            or owner.get("repository_id") != 1503319384 or owner.get("head_repository_id") != 1503319384
            or owner.get("head_branch") != "main" or not SHA.fullmatch(owner.get("head_sha") or "")):
        raise ValueError("Untrusted Windows release retry artifact owner")
    digest = artifact.get("digest")
    if not isinstance(digest, str) or not digest.startswith("sha256:") or len(digest) != 71:
        raise ValueError("Missing Windows release retry artifact digest")
    return artifact["id"], owner, digest


def artifact_record(artifact, filename):
    return read_archive(f"{ACTIONS}/artifacts/{artifact[0]}/zip", filename, artifact[2])


def required_rate_job(jobs, phase, *, documentary=False):
    earlier = {"merged-main": (), "release-version": ("merged-main",),
               "publish": ("merged-main", "release-version", "windows-zip")}
    failing_step = {"merged-main": "Verify the completed original main checks and deferred candidate",
                    "release-version": ALLOCATE_STEP, "publish": PUBLISH_STEP}
    if phase not in earlier:
        return False
    stages = {"merged-main", "release-version", "windows-zip", "publish"}
    job = jobs.get(phase, {})
    state = job.get("conclusion") if documentary else "failure"
    if state not in ("failure", "cancelled", "timed_out"):
        return False
    expected = {name: "success" if name in earlier[phase] else state if name == phase else "skipped"
                for name in stages}
    if not job_conclusions(jobs, expected | {"tests": "skipped", "signal-recheck": "skipped"}):
        return False
    if not documentary:
        return step_ended(job, failing_step[phase], "failure")
    entered = any(step.get("name", "").startswith(INLINE_STEP) and step.get("started_at")
                  and step.get("conclusion") != "skipped" for step in job.get("steps", []))
    return entered and (step_ended(job, INLINE_STOP, "failure") or state in ("cancelled", "timed_out"))


def historical_alpha11_rate(source, latest):
    if source != PUBLISH_READ_FAILURE_SOURCE or latest.get("id") != ALPHA11_FIRST_RETRY:
        return None
    if latest.get("head_sha") != ALPHA11_FIRST_RETRY_CHECKOUT or latest.get("conclusion") != "failure":
        raise ValueError("Alpha.11 historical recovery checkout differs")
    jobs = completed_jobs(ALPHA11_FIRST_RETRY, ALPHA11_FIRST_RETRY_CHECKOUT, attempt=1)
    if (not required_rate_job(jobs, "merged-main")
            or jobs["merged-main"].get("id") != ALPHA11_FIRST_RETRY_JOB
            or action_rows(f"{ACTIONS}/runs/{ALPHA11_FIRST_RETRY}/artifacts?per_page=100", "artifacts")):
        raise ValueError("The known Alpha.11 read-only failure no longer matches")
    observed = int(datetime.fromisoformat(jobs["merged-main"]["completed_at"]).timestamp())
    # The precise anonymous reset was not logged. Preserve that prior dispatch as retry 1,
    # wait out a full anonymous quota window, and read the original evidence anew.
    return dict(started=1, due=retry_time(observed, observed + 3600, 1))


def recovery_rate(source, latest):
    if (not trusted_run(latest, "repository_dispatch") or latest.get("display_title") != source.title
            or latest.get("actor", {}).get("login") != "github-actions[bot]"
            or latest.get("status") != "completed" or latest.get("run_attempt") != 1
            or latest.get("conclusion") not in ("failure", "cancelled", "timed_out")):
        return None
    if migrated := historical_alpha11_rate(source, latest):
        return migrated
    run_id = latest["id"]
    rows = action_rows(f"{ACTIONS}/runs/{run_id}/artifacts?per_page=100", "artifacts")
    artifact = None
    documentary = True
    for ordinal in reversed(range(MAX_RETRIES + 1)):
        if artifact := retry_artifact(rate_name(run_id, 1, ordinal), rows=rows):
            break
    if artifact is None:
        documentary = False
        artifact = retry_artifact(rate_name(run_id, 1), rows=rows)
    if artifact is None:
        return None
    _, owner, _ = artifact
    if owner["id"] != run_id or owner["head_sha"] != latest["head_sha"]:
        raise ValueError("Rate-limit evidence came from another recovery")
    receipt = artifact_record(artifact, RATE_RECORD)
    if (receipt.get("source") != asdict(source) or receipt.get("run_id") != run_id
            or receipt.get("attempt") != 1 or receipt.get("status") not in (403, 429)):
        raise ValueError("Wrong source in Windows release throttle receipt")
    phase = receipt.get("phase")
    jobs = completed_jobs(run_id, latest["head_sha"], attempt=1)
    if (not required_rate_job(jobs, phase, documentary=documentary)
            or (not documentary and not passed_step(jobs[phase], UPLOAD_RATE))):
        raise ValueError("Rate-limit receipt was not produced by the failed proof job")
    started = receipt.get("started")
    if documentary and started != ordinal:
        raise ValueError("Rate-limit receipt ordinal differs from its official artifact")
    completed = datetime.fromisoformat(jobs[phase]["completed_at"]).timestamp()
    observed, reset = receipt.get("observed"), receipt.get("reset")
    beginning = datetime.fromisoformat(jobs[phase]["started_at"]).timestamp()
    if type(observed) is not int or not beginning <= observed <= completed + 1:
        raise ValueError("Rate-limit observation is outside the official job window")
    due = None if type(started) is int and started == MAX_RETRIES else retry_time(observed, reset, started)
    if receipt.get("due") != due:
        raise ValueError("Inconsistent Windows release retry deadline")
    # Revalidate attempt after reading its jobs and artifact.
    current = action_read(f"{ACTIONS}/runs/{run_id}")
    if any(current.get(key) != latest.get(key) for key in (
            "id", "run_attempt", "head_sha", "status", "conclusion", "display_title")):
        raise ValueError("Recovery attempt changed while reading its rate-limit receipt")
    return receipt


def retry_ancestry(source, checkout, commits):
    return checkout in commits and source.commit in commits[commits.index(checkout):]


def reservation(source, ordinal, commits):
    artifact = retry_artifact(reservation_name(source, ordinal))
    if artifact is None:
        return None
    _, owner, _ = artifact
    if not retry_ancestry(source, owner["head_sha"], commits):
        raise ValueError("Windows release reservation is outside trusted main history")
    run = action_read(f"{ACTIONS}/runs/{owner['id']}")
    ingress = run.get("event")
    if (owner["id"] != run.get("id") or owner["head_sha"] != run.get("head_sha")
            or (ingress == "repository_dispatch" and run.get("actor", {}).get("login") != "github-actions[bot]")):
        raise ValueError("Untrusted release retry reservation run")
    plan = artifact_record(artifact, RETRY_PLAN)
    if (plan.get("source") != asdict(source) or plan.get("ordinal") != ordinal
            or plan.get("recheck") != owner["id"] or plan.get("attempt") != run.get("run_attempt")):
        raise ValueError("Windows release retry reservation identity mismatch")
    phase = plan.get("inline")
    if phase is None:
        if ingress not in ("workflow_run", "schedule", "repository_dispatch") or not trusted_run(
                run, ingress, RECHECK_WORKFLOW):
            raise ValueError("Untrusted release retry reservation workflow")
    elif (phase not in ("merged-main", "release-version", "publish") or ingress != "repository_dispatch"
          or not trusted_run(run, ingress) or run.get("display_title") != source.title
          or plan.get("previous_run") != run.get("id")):
        raise ValueError("Untrusted inline release retry reservation workflow")
    rows = action_rows(f"{ACTIONS}/runs/{owner['id']}/attempts/{plan['attempt']}/jobs?per_page=100", "jobs")
    def recorded_step(job):
        if phase is None:
            return passed_step(job, UPLOAD_PLAN)
        return any(step.get("name", "").startswith(INLINE_STEP) and step.get("started_at")
                   and step.get("conclusion") != "skipped" for step in job.get("steps", []))

    if not any(job.get("name") == (phase or "recheck") and job.get("run_id") == owner["id"]
               and job.get("run_attempt") == plan["attempt"] and job.get("head_sha") == owner["head_sha"]
               and recorded_step(job) for job in rows):
        raise ValueError("Windows release retry reservation upload is not verified")
    return plan


def rate_plan(source, history, *, commits, permitted=None, active_run=None):
    if not history:
        return None
    latest = max(history, key=lambda run: run["id"])
    if not (rate := recovery_rate(source, latest)):
        return None
    if not retry_ancestry(source, latest.get("head_sha"), commits):
        raise ValueError("Windows release throttle receipt is outside trusted main history")
    if (latest["id"] == ALPHA11_FIRST_RETRY and source == PUBLISH_READ_FAILURE_SOURCE
            and not any(verified_publish_read_failure(row) for row in history if row["id"] == PUBLISH_READ_FAILURE_RUN)):
        raise ValueError("Missing verified original Alpha.11 publisher and native ZIP evidence")
    started = rate["started"]
    for ordinal in range(1, MAX_RETRIES + 1):
        expected = ordinal <= started and not (source == PUBLISH_READ_FAILURE_SOURCE and ordinal == 1)
        previous = reservation(source, ordinal, commits)
        if (previous is not None and active_run is not None and previous.get("inline")
                and previous.get("recheck") == active_run):
            previous = None  # The current run is proving its earlier cross-job admission.
        if expected:
            issuer = previous.get("previous_run", latest["id"] + 1) if previous else latest["id"] + 1
            if issuer > latest["id"] or (issuer == latest["id"] and not previous.get("inline")):
                raise ValueError("A prior Windows release retry reservation is missing, expired or inconsistent")
        if not expected and previous is not None and ordinal != permitted:
            report(f"Retry {ordinal} is already reserved for {source.title}.")
            return None
    if started == MAX_RETRIES:
        report(f"{source.title} exhausted its three evidence retries.")
        return None
    return dict(source=asdict(source), ordinal=started + 1, due=rate["due"], previous_run=latest["id"])


def dispatch_reserved_retry():
    event = os.environ.get("GITHUB_EVENT_NAME")
    if os.environ.get("GITHUB_WORKFLOW_REF") != f"{REPOSITORY}/{RECHECK_WORKFLOW}@{MAIN}":
        raise ValueError("Windows release retries require the trusted recheck workflow")
    if event == "schedule":
        require_retry_schedule()
    elif event == "repository_dispatch":
        bot_dispatch(RECHECK_EVENT, RECHECK_WORKFLOW)
    elif event == "workflow_run":
        if not push_completion():
            raise ValueError("The retry signal is no longer the official main completion")
    else:
        raise ValueError("Untrusted Windows release retry invocation")
    plan = json.loads((Path(os.environ["RUNNER_TEMP"]) / RETRY_PLAN).read_bytes())
    source = Source(**plan["source"])
    ordinal = plan["ordinal"]
    if (type(ordinal) is not int or not 1 <= ordinal <= MAX_RETRIES
            or plan.get("recheck") != int(os.environ["GITHUB_RUN_ID"])
            or plan.get("attempt") != int(os.environ["GITHUB_RUN_ATTEMPT"]) or time.time() < plan["due"]):
        raise ValueError("Invalid or early Windows release retry reservation")
    commits = trusted_main_commits()
    if reservation(source, ordinal, commits) != plan:
        raise ValueError("The Windows release retry was not durably reserved")
    records = publication_history()
    ready = ready_source(commits, records)
    if ready is None or ready[0] != source:
        raise ValueError("The reserved Windows release retry is no longer the queue head")
    history = matching_dispatches(source, ready[1]["created_at"])
    if not history or max(row["id"] for row in history) != plan["previous_run"]:
        raise ValueError("A newer Windows release recovery already owns the slot")
    retry_tag_preflight(source, commits, records, reopen=True)
    dispatch(EVENT, **plan["source"], retry=ordinal)
    report(f"Requested Windows release retry {ordinal}/{MAX_RETRIES} for {source.title}.")


def require_retry_schedule():
    if (os.environ.get("GITHUB_REF") != MAIN or os.environ.get("GITHUB_REPOSITORY") != REPOSITORY
            or os.environ.get("GITHUB_WORKFLOW_REF") != f"{REPOSITORY}/{RECHECK_WORKFLOW}@{MAIN}"
            or json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes()).get("schedule") != SCHEDULE):
        raise ValueError("Untrusted Windows release retry schedule")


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
    event = os.environ.get("GITHUB_EVENT_NAME")
    publication_signal = event == "repository_dispatch"
    if publication_signal:
        payload = bot_dispatch(RECHECK_EVENT, RECHECK_WORKFLOW)
    elif event == "schedule":
        # A scheduled invocation has no ordinary push or publication to authorize; use it
        # only to revisit a proven due rate-limit record for the first-parent queue head.
        require_retry_schedule()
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
    if not (ready := ready_source(commits, records, prove=False)):
        return
    source, run = ready
    previous = matching_dispatches(source, run["created_at"])
    if plan := rate_plan(source, previous, commits=commits):
        if time.time() < plan["due"]:
            report(f"Windows release retry {plan['ordinal']} for {source.commit} is held until UTC epoch {plan['due']}.")
            return
        if not deferred_source(source, run):
            raise ValueError("The rate-limited candidate no longer has passing original evidence")
        retry_tag_preflight(source, commits, records, reopen=True)
        plan.update(recheck=int(os.environ["GITHUB_RUN_ID"]), attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]))
        emit_record("retry_reservation", RETRY_PLAN, reservation_name(source, plan["ordinal"]), plan)
        return
    if event == "schedule":
        return
    if prior_dispatch_consumes(source, previous):
        report(f"Recovery already requested for {source.commit}, {describe_run(run)}.")
        return
    if not previous and any(reservation(source, n, commits) for n in range(1, MAX_RETRIES + 1)):
        raise ValueError("A Windows release retry remains reserved despite missing recovery history")
    if not deferred_source(source, run):
        report(f"Recovery held at {source.commit}: no verified unbuilt release with passing checks.")
        return
    retry_tag_preflight(source, commits, records)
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
            commits = trusted_main_commits()
            if source.commit not in commits:
                raise ValueError("Recovery candidate is outside current upstream main's first-parent history")
            retry = bot_dispatch(EVENT, WORKFLOW).get("retry", 0)
            if type(retry) is not int or not 0 <= retry <= MAX_RETRIES:
                raise ValueError("Invalid Windows release retry ordinal")
            if duplicate_recovery(source, int(os.environ["GITHUB_RUN_ID"]), retry, commits=commits):
                report(f"Recovery already owns {source.commit} from original run {source.run_id}.")
                raise SystemExit(0)
            number = merged_pull_request(source.commit)
            if number is None:
                raise ValueError("Recovery candidate is not a verified upstream main merge")
            with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
                print(f"pull-request={number}\ncommit={source.commit}", file=output)
        elif sys.argv[1:] == ["--signal-published"]:
            signal_publication()
        elif sys.argv[1:] == ["--dispatch-rate-retry"]:
            dispatch_reserved_retry()
        elif not sys.argv[1:]:
            reconcile()
        else:
            raise ValueError("Unexpected recovery operation")
    except EvidenceThrottled as error:
        if sys.argv[1:] == ["--identify"]:
            record_recovery_throttle(error)
        raise SystemExit(f"Windows release recovery stopped: {error}") from None
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Windows release recovery stopped: {error}") from None
