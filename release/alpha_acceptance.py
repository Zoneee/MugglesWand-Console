"""Check the identity captured by the frozen GUI and its exported F8 report."""

from hashlib import file_digest
import json
import os
from pathlib import Path
from zipfile import ZipFile


FEEDBACK_PAGES = ("魔杖总览", "手势训练")


def check_feedback(manifest, index, title, report, commit, *, pages=FEEDBACK_PAGES):
    build = manifest["console_build"]
    if manifest["console_commit"] != commit or build["commit"] != commit:
        raise ValueError("BUNDLE.json does not identify the tested commit")
    build_id = build["build_id"]
    if not build_id or title != f"魔杖控制中心 · {build_id}":
        raise ValueError("The actual window title does not match BUNDLE.json")
    records = index["records"]
    if [row["context"]["page"] for row in records] != list(pages):
        raise ValueError("F8 export has missing, repeated, stale or out-of-order pages")
    for row in records:
        if row["trigger"] != "F8":
            raise ValueError("The feedback record did not come from F8")
        if row.get("console_build") != build or row["environment"]["build"] != commit:
            raise ValueError("F8 record does not match BUNDLE.json")
        if row["environment"]["console_version"] != build["version"]:
            raise ValueError("F8 record has a different Console version")
    sections = report.split("\n记录 ")[1:]
    if len(sections) != len(records) or any(
            build_id not in section or commit not in section for section in sections):
        raise ValueError("The readable F8 report does not identify every build")
    return build


def capture_feedback(click, wait_for, profile, page):
    directory = profile / "feedback"
    before = set(directory.glob("*.json"))
    click("record-alpha-feedback")

    def recorded():
        created = set(directory.glob("*.json")) - before
        if len(created) > 1:
            raise ValueError(f"One F8 generated {len(created)} records on {page}")
        if created:
            row = json.loads(created.pop().read_bytes())
            if (row["trigger"], row["context"]["page"]) != ("F8", page):
                raise ValueError(f"F8 produced a record for the wrong page on {page}")
            return row
        return None

    return wait_for(f"F8 persisted on {page}", recorded)


def write_feedback_receipt(bundle, profile, window_title, click, wait_for):
    destination = Path(os.environ["MUGGLESWAND_ALPHA_RECEIPT"])
    archive = profile / "windows-ci-feedback.zip"
    if archive.exists():
        raise ValueError("The Windows profile already has an F8 export")
    click("export-alpha-feedback")
    wait_for("F8 export from the extracted Console", archive.is_file)
    manifest = json.loads((bundle / "BUNDLE.json").read_bytes())
    with ZipFile(archive) as exported:
        index = json.loads(exported.read("index.json"))
        report = exported.read("report.txt").decode("utf-8")
        build = check_feedback(manifest, index, window_title, report, os.environ["CANDIDATE_SHA"])
        observations = []
        for row in index["records"]:
            json.loads(exported.read(row["log_file"]))
            screenshot = row["screenshot_file"]
            if screenshot and not exported.read(screenshot).startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError("F8 screenshot is not a PNG")
            observations.append({"page": row["context"]["page"], "trigger": row["trigger"],
                                 "screenshot": "saved" if screenshot else "unavailable"})
    with archive.open("rb") as contents:
        digest = file_digest(contents, "sha256").hexdigest()
    receipt = {"status": "passed", "scenario": "isolated fresh profile",
               "console_build": build, "window_title": window_title,
               "package_fingerprint": manifest["package_fingerprint"],
               "export_sha256": digest, "observations": observations,
               "packages": ["frozen Windows x64"], "hardware": "not exercised"}
    destination.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("alpha_feedback_acceptance=" + json.dumps(receipt, ensure_ascii=False), flush=True)
