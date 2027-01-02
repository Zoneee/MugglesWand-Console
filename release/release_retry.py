"""Durable evidence and reservations for trusted Windows release retries."""
from dataclasses import asdict
from hashlib import sha256
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener
from zipfile import ZipFile

from publish_windows import NoRedirect, ReleaseRequestError
from merged_main import REPOSITORY

MAX_RETRIES = 3
RATE_RECORD = "console-release-rate.json"
RETRY_PLAN = "console-release-retry.json"
SCHEDULE = "3-58/5 * * * *"
PHASES = {"merged-main", "release-version", "publish"}
UPLOAD_RATE = "Record the rate-limited recovery"
UPLOAD_PLAN = "Reserve the next Windows release retry"
INLINE_STEP = "Retry rate-limited release evidence"
INLINE_STOP = "Stop unverified release evidence"
# A runner must still be able to upload the claim, re-read the original
# evidence and leave its outputs. Start the clock before checkout.
JOB_SECONDS = {"merged-main": 180, "release-version": 300, "publish": 21600}
FINISH_RESERVE = 65
CLAIM_RESERVE = 20
OUTPUT_RESERVE = 15


class EvidenceThrottled(ReleaseRequestError):
    def __init__(self, phase, error, *, observed=None):
        super().__init__(phase, f"HTTP {error.status}", status=error.status)
        self.observed = math.ceil(time.time() if observed is None else observed)
        self.reset = self.observed + math.ceil(error.retry_after)


def retry_time(observed, reset, started):
    if type(started) is not int or not 0 <= started < MAX_RETRIES:
        raise ValueError("Windows release exhausted its three evidence retries")
    if any(type(value) is not int or value < 1 for value in (observed, reset)) or reset < observed:
        raise ValueError("Invalid Windows release throttle time")
    return max(observed + 60 * (2 ** started), reset)


def rate_name(run_id, attempt, started=None):
    base = f"console-release-rate-{run_id}-{attempt}"
    return base if started is None else f"{base}-{started}"


def reservation_name(source, ordinal):
    return f"console-release-retry-{source.commit}-{source.run_id}-{source.attempt}-{ordinal}"


def emit_record(output, filename, name, record):
    path = Path(os.environ["RUNNER_TEMP"]) / filename
    path.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
        print(f"{output}={name}", file=stream)


def record_throttle(source, started, error):
    run_id = int(os.environ["GITHUB_RUN_ID"])
    attempt = int(os.environ["GITHUB_RUN_ATTEMPT"])
    phase = os.environ["GITHUB_JOB"]
    if phase not in PHASES or type(started) is not int or not 0 <= started <= MAX_RETRIES:
        raise ValueError("Unexpected Windows release throttle producer")
    due = retry_time(error.observed, error.reset, started) if started < MAX_RETRIES else None
    emit_record("rate_receipt", RATE_RECORD, rate_name(run_id, attempt, started),
                dict(source=asdict(source), run_id=run_id, attempt=attempt, phase=phase, started=started,
                     observed=error.observed, reset=error.reset, due=due, status=error.status))
    return due


def preserved_record(source):
    record = json.loads((Path(os.environ["RUNNER_TEMP"]) / RATE_RECORD).read_bytes())
    if (record.get("source") != source or record.get("run_id") != int(os.environ["GITHUB_RUN_ID"])
            or record.get("attempt") != int(os.environ["GITHUB_RUN_ATTEMPT"])
            or record.get("phase") != os.environ["GITHUB_JOB"]):
        raise ValueError("Inline retry does not match this recovery job")
    return record


def remaining_budget():
    phase = os.environ["GITHUB_JOB"]
    try:
        started = float(os.environ["CONSOLE_RELEASE_JOB_STARTED"])
    except (KeyError, ValueError):
        return 0
    elapsed = time.monotonic() - started
    return JOB_SECONDS[phase] - elapsed if math.isfinite(elapsed) and elapsed >= 0 else 0


def wait_to_reserve(record):
    due = record["due"]
    if due is None:
        return False
    delay = max(0, due - time.time())
    remaining = remaining_budget()
    reserve = FINISH_RESERVE + CLAIM_RESERVE
    if delay + reserve > remaining:
        print(f"Retained release rate receipt for trusted recheck at UTC epoch {due}: "
              f"{math.ceil(delay)}s wait plus {reserve}s reserved exceeds the "
              f"{max(0, math.floor(remaining))}s job budget.", flush=True)
        return False
    print(f"Waiting {math.ceil(delay)}s in the original job for release retry {record['started'] + 1}.", flush=True)
    while (delay := due - time.time()) > 0:
        if delay + reserve > remaining_budget():
            return False
        time.sleep(delay)
    return remaining_budget() >= reserve


def inline_command(phase):
    if phase == "merged-main":
        return [sys.executable, "release/resume_windows.py", "--identify"]
    command = [sys.executable, "release/publish_windows.py", "--commit", os.environ["CANDIDATE_SHA"]]
    if phase == "release-version":
        return [*command, "--resolve-version"]
    if phase == "publish":
        return [*command, "--candidate", "candidate", "--source", "accepted-source",
                "--version", os.environ["CONSOLE_VERSION"], "--publish"]
    raise ValueError("Unexpected inline release retry phase")


def inline_retry(mode):
    # Import lazily: resume_windows also owns the trusted dispatcher and source type.
    from resume_windows import EVENT, WORKFLOW, Source, bot_dispatch

    payload = bot_dispatch(EVENT, WORKFLOW)
    source = Source(payload["commit"], payload["run_id"], payload["attempt"])
    record = preserved_record(asdict(source))
    if record["attempt"] != 1:
        raise ValueError("Inline release retries require the original recovery workflow attempt")
    artifact_id = os.environ.get("RATE_ARTIFACT_ID", "")
    if not artifact_id.isdecimal() or int(artifact_id) < 1:
        raise ValueError("The rate-limit receipt was not durably uploaded")
    if record.get("due") is None:
        return
    ordinal = record["started"] + 1
    plan = dict(source=asdict(source), ordinal=ordinal, due=record["due"], previous_run=record["run_id"],
                recheck=record["run_id"], attempt=record["attempt"], inline=record["phase"])
    if mode == "reserve":
        if wait_to_reserve(record):
            emit_record("inline_claim", RETRY_PLAN, reservation_name(source, ordinal), plan)
        return
    claim_id = os.environ.get("CLAIM_ARTIFACT_ID", "")
    persisted = json.loads((Path(os.environ["RUNNER_TEMP"]) / RETRY_PLAN).read_bytes())
    if (not claim_id.isdecimal() or int(claim_id) < 1 or persisted != plan or time.time() < plan["due"]):
        raise ValueError("The inline retry has no valid durable reservation")
    remaining = remaining_budget()
    if remaining < FINISH_RESERVE:
        raise ValueError("Reserved inline retry ran out of budget before revalidation; leaving its claim intact")

    path = Path(os.environ["RUNNER_TEMP"]) / RATE_RECORD
    path.unlink()
    result = subprocess.run(inline_command(record["phase"]),
                            env=dict(os.environ, CONSOLE_RETRIES_STARTED=str(ordinal)),
                            timeout=remaining - OUTPUT_RESERVE, check=False)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"started={ordinal}", file=output)
        if result.returncode == 0:
            print("completed=true", file=output)
            return
    if path.exists() and preserved_record(asdict(source)).get("started") == ordinal:
        return  # The next round can persist this new, explicitly confirmed limit.
    raise ValueError("The reserved inline release retry failed without new rate-limit evidence")


def read_archive(url, filename, digest):
    """Read one Actions-owned artifact; never send the job token to object storage."""
    upstream = f"https://api.github.com/repos/{REPOSITORY}/actions/artifacts/"
    if not url.startswith(upstream) or not url.removeprefix(upstream).removesuffix("/zip").isdigit():
        raise ValueError("Untrusted Actions artifact endpoint")
    opener = build_opener(NoRedirect())
    request = Request(url, headers={"Authorization": f"Bearer {os.environ['GH_TOKEN']}",
                                   "X-GitHub-Api-Version": "2022-11-28"})
    try:
        with opener.open(request, timeout=15):
            raise ValueError("Expected an official Actions artifact redirect")
    except HTTPError as error:
        location = error.headers.get("Location", "")
        error.close()
        if error.code != 302:
            raise ValueError(f"Could not download trusted Actions retry record: HTTP {error.code}") from None
    route = urlsplit(location)
    if (route.scheme != "https" or not route.hostname or route.username or route.password or route.port
            or not (route.hostname.endswith(".actions.githubusercontent.com")
                    or route.hostname.endswith(".blob.core.windows.net"))):
        raise ValueError("Untrusted Actions artifact download host")
    with opener.open(Request(location), timeout=15) as response:
        raw = response.read(65537)
    if len(raw) > 65536:
        raise ValueError("Oversized Actions retry archive")
    if digest != "sha256:" + sha256(raw).hexdigest():
        raise ValueError("Actions retry artifact does not match its official SHA-256")
    with ZipFile(io.BytesIO(raw)) as archive:
        if archive.namelist() != [filename] or archive.getinfo(filename).file_size > 8192:
            raise ValueError("Unexpected Actions retry archive members")
        record = json.loads(archive.read(filename))
    if not isinstance(record, dict):
        raise ValueError("Invalid Actions retry record")
    return record


if __name__ == "__main__":
    try:
        if sys.argv[1:] not in (["reserve"], ["execute"]):
            raise ValueError("Expected a trusted inline retry operation")
        inline_retry(sys.argv[1])
    except subprocess.TimeoutExpired:
        raise SystemExit("Inline release proof reached its deadline; its durable reservation remains occupied") from None
    except (KeyError, OSError, TypeError, ValueError) as error:
        raise SystemExit(f"Inline release retry stopped: {error}") from None
