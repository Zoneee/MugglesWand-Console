"""Exercise the extracted Windows ZIP with generated samples and no real device."""
import json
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


def loopback_only(event, args):
    if event == "socket.connect":
        host = args[1][0]
    elif event in {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"}:
        host = args[0]
    else:
        return
    if host != "127.0.0.1":
        raise RuntimeError("Windows ZIP smoke permits only its loopback peer.")


def exercise(bundle, report):
    sys.addaudithook(loopback_only)
    # Use the same resource resolver as the frozen executable, using its exact ZIP layout.
    sys.frozen = True
    sys.executable = str(bundle / "MugglesWand-Console.exe")
    from app_paths import DATA_ROOT
    from model_package import validate_model_package
    from workflow import atomic_json, train_dataset_v3

    sys.path.append(str(Path(__file__).resolve().parent))
    from model_install_probe import exercise_protocol

    directory = DATA_ROOT / "离线验收 samples"
    seed_samples(directory)
    cancel = threading.Event()

    def emit(event, **payload):
        print(event, payload.get("message", ""), flush=True)

    result = train_dataset_v3(directory, 3, cancel, emit, epochs=1, frozen=True)
    package = validate_model_package(result)
    if {item["source"] for item in package["training_recipe"]["class_sources"].values()} != {"personal"}:
        raise ValueError("Training did not use the generated samples for every class")
    protocol = exercise_protocol(result)
    print(json.dumps({"model_install_probe": protocol}), flush=True)
    atomic_json(report, {"model_bundle_sha256": package["model_bundle_sha256"],
                         "offline_training": "passed", "model_protocol": "passed",
                         "protocol_evidence": protocol, "synthetic_samples": True})


if __name__ == "__main__":
    exercise(Path(sys.argv[1]), Path(sys.argv[2]))
