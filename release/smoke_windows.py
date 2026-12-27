"""Exercise the extracted Windows ZIP with generated samples and no real device."""
from pathlib import Path
import sys
import threading


def seed_samples(directory):
    from dataset_v3 import save_attempt, validate_dataset
    from preprocessing_v3 import Filter

    directory.mkdir(parents=True)
    for label in range(13):
        for sample in range(3):
            frames = [
                dict(stream_id=f"test-{label}-{sample}", seq=i, t_us=i * 10_000,
                     gx=.70 + sample * .02, gz=.20 + label * .01, flags=0, dropped=0)
                for i in range(81)
            ]
            save_attempt(directory, label, {
                "mode": "manual", "frames": frames, "initial_state": Filter().state, "max_seconds": 3,
            }, save_sample=True)
    validate_dataset(directory, require_complete=True)


def exercise(bundle, report):
    # Use the same resource resolver as the frozen executable, using its exact ZIP layout.
    sys.frozen = True
    sys.executable = str(bundle / "MugglesWand-Console.exe")
    from app_paths import DATA_ROOT, FIRMWARE_DIR
    from deployment import _sha256, prepare_firmware, verify_built_identity
    from model_package import validate_model_package
    from pov_library import load_library
    from workflow import atomic_json, train_dataset_v3

    sys.path.append(str(Path(__file__).resolve().parent))
    from firmware_probe_evidence import verify_image

    directory = DATA_ROOT / "离线验收 samples"
    seed_samples(directory)
    cancel = threading.Event()

    def emit(event, **payload):
        print(event, payload.get("message", ""), flush=True)

    result = train_dataset_v3(directory, 3, cancel, emit, epochs=1, frozen=True)
    package = validate_model_package(result)
    if {item["source"] for item in package["training_recipe"]["class_sources"].values()} != {"personal"}:
        raise ValueError("Training did not use the generated samples for every class")
    output = directory / "build"
    image = prepare_firmware(FIRMWARE_DIR, result, output, cancel, emit, max_seconds=3, build_jobs=2)
    import json
    build = json.loads((output / "firmware.json").read_bytes())
    verify_built_identity(build, package, 3)
    if build["firmware_sha256"] != _sha256(image):
        raise ValueError("Built image digest differs from the build manifest")
    profile = load_library(FIRMWARE_DIR / "src/APP/pov-library.json")
    evidence = verify_image(image, output / "source/.pio/build" / build["environment"] / "partitions.bin",
                            {key: package[key] for key in ("model_sha256", "model_bundle_sha256",
                                                          "preprocess_id", "preprocess_hash")}
                            | {"pov_library_sha256": profile["pov_library_sha256"]},
                            model=(result.parent / package["model_file"]).read_bytes())
    print(json.dumps({"extracted_zip_firmware": evidence}), flush=True)
    atomic_json(report, {"firmware_sha256": build["firmware_sha256"],
                         "firmware_evidence": evidence,
                         "model_bundle_sha256": package["model_bundle_sha256"],
                         "training_and_compile": "passed", "synthetic_samples": True})


if __name__ == "__main__":
    exercise(Path(sys.argv[1]), Path(sys.argv[2]))
