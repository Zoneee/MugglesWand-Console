"""Durable evidence and reservations for trusted Windows release retries."""
from dataclasses import asdict
from hashlib import sha256
import io
import json
import math
import os
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener
from zipfile import ZipFile

from publish_windows import NoRedirect, ReleaseRequestError
from merged_main import REPOSITORY

MAX_RETRIES = 3
# The release queue stops if records can have expired, even if an API list no
# longer includes them. Existing releases and their original checks stay intact.
MAX_SOURCE_AGE = 7 * 86400
RATE_RECORD = "console-release-rate.json"
RETRY_PLAN = "console-release-retry.json"
SCHEDULE = "3-58/5 * * * *"
PHASES = {"merged-main", "release-version", "publish"}
UPLOAD_RATE = "Record the rate-limited recovery"
UPLOAD_PLAN = "Reserve the next Windows release retry"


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


def rate_name(run_id, attempt):
    return f"console-release-rate-{run_id}-{attempt}"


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
    if phase not in PHASES or not 0 <= started <= MAX_RETRIES:
        raise ValueError("Unexpected Windows release throttle producer")
    due = retry_time(error.observed, error.reset, started) if started < MAX_RETRIES else None
    emit_record("rate_receipt", RATE_RECORD, rate_name(run_id, attempt),
                dict(source=asdict(source), run_id=run_id, attempt=attempt, phase=phase, started=started,
                     observed=error.observed, reset=error.reset, due=due, status=error.status))
    return due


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
