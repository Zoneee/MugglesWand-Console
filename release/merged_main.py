"""Identify release-eligible pushes with GitHub's commit-to-pull-request API."""
import json
import os
from pathlib import Path
import re
import subprocess
import time

REPOSITORY = "Zoneee/MugglesWand-Console"
MAIN = "refs/heads/main"
SHA = re.compile(r"[0-9a-f]{40}")
RETRY_DELAYS = (3, 8, 16)


def require_main_push(commit):
    if (os.environ.get("GITHUB_EVENT_NAME") != "push"
            or os.environ.get("GITHUB_REPOSITORY") != REPOSITORY
            or os.environ.get("GITHUB_REF") != MAIN
            or os.environ.get("GITHUB_SHA") != commit):
        raise ValueError("Release identification requires a push of this commit to upstream main")
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    before = event["before"]
    if (event["repository"]["full_name"] != REPOSITORY or event["ref"] != MAIN
            or any(event[flag] is not False for flag in ("created", "deleted", "forced"))
            or not SHA.fullmatch(before) or before in ("0" * 40, commit)
            or not SHA.fullmatch(commit) or commit == "0" * 40 or event["after"] != commit):
        raise ValueError("Release identification requires a forward update to upstream main at the event SHA")


def associated_pull_requests(commit):
    output = subprocess.check_output(
        ["gh", "api", "--hostname", "github.com", "-H", "X-GitHub-Api-Version: 2022-11-28",
         "--paginate", "--slurp", f"repos/{REPOSITORY}/commits/{commit}/pulls?per_page=100"],
        text=True, encoding="utf-8", timeout=15)
    pages = json.loads(output)
    if not isinstance(pages, list) or not pages or any(not isinstance(page, list) for page in pages):
        raise ValueError("Unexpected GitHub response for commit pull requests")
    return [pr for page in pages for pr in page]


def merged_pull_request(commit):
    for delay in (*RETRY_DELAYS, 0):
        try:
            matches = {
                pr["number"] for pr in associated_pull_requests(commit)
                if pr["state"] == "closed" and pr["merged_at"] and pr["merge_commit_sha"] == commit
                and pr["base"]["ref"] == "main" and pr["base"]["repo"]["full_name"] == REPOSITORY
                and (pr["head"]["repo"] or {}).get("full_name") == REPOSITORY
            }
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError) as error:
            if not delay:
                raise ValueError(f"GitHub pull request lookup failed for {commit}: {error}") from error
            print(f"GitHub pull request lookup failed ({error}); retrying in {delay}s.", flush=True)
        else:
            if len(matches) > 1:
                raise ValueError(f"Multiple merged main pull requests match {commit}: {sorted(matches)}")
            if matches:
                number, = matches
                if type(number) is not int or number < 1:
                    raise ValueError("GitHub returned an invalid pull request number")
                return number
            if not delay:
                return None
            print(f"No exact merged main pull request for {commit} yet. Rechecking in {delay}s.", flush=True)
        time.sleep(delay)


def main():
    commit = os.environ["GITHUB_SHA"]
    require_main_push(commit)
    number = merged_pull_request(commit)
    if number is None:
        print(f"No exact merged main pull request for {commit}; skipping Windows publication.")
        return
    print(f"Confirmed https://github.com/{REPOSITORY}/pull/{number} merged to main at {commit}.")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"pull-request={number}", file=output)
        print(f"commit={commit}", file=output)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError) as error:
        raise SystemExit(f"Windows release identification failed: {error}") from None
