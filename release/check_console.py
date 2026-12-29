"""Run the existing Console suites, reporting tests that need separate public sources."""
import argparse
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
COMPANION_TESTS = {
    "test_device_control_firmware", "test_device_control_policy", "test_firmware_bindings_v4",
    "test_firmware_lights_v4", "test_firmware_management", "test_firmware_runtime43",
    "test_firmware_transport", "test_network_policy", "test_runtime43", "test_web_bindings44",
    "test_web_network", "test_effects.EffectsTests.test_preview_matches_actual_portable_firmware_renderer",
    "test_pov_v4.PovTests.test_isolated_build_embeds_selected_assets_and_records_exact_identity",
    "test_preprocessing_v2.FirmwareParityTests", "test_preprocessing_v3.FirmwareParityTests",
    "test_training",
}


def flatten(suite):
    for entry in suite:
        if isinstance(entry, unittest.TestSuite):
            yield from flatten(entry)
        else:
            yield entry


def stable_id(test: unittest.TestCase) -> str:
    return test.id().split(".", 2)[2] if test.id().startswith("tests.") else test.id()


def collect(directory: Path, *, with_companion: bool = False) -> unittest.TestSuite:
    excluded = set() if with_companion else COMPANION_TESTS
    suite = unittest.TestSuite()
    origins = {}
    for path in sorted(directory.rglob("test_*.py")):
        if "fixtures" in path.relative_to(directory).parts or path.stem in excluded:
            continue
        module = ".".join(path.relative_to(ROOT).with_suffix("").parts)
        loader = unittest.TestLoader()
        loaded = loader.loadTestsFromName(module)
        if loader.errors:
            raise RuntimeError(f"Could not load {module}:\n" + "\n".join(loader.errors))
        for test in flatten(loaded):
            identifier = stable_id(test)
            if any(identifier == name or identifier.startswith(name + ".") for name in excluded):
                continue
            if identifier in origins:
                raise RuntimeError(f"Duplicate selected test ID {identifier}: {origins[identifier]} and {module}")
            origins[identifier] = module
            suite.addTest(test)
    return suite


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true", help="list selected test IDs")
    parser.add_argument("--with-companion", action="store_true", help="include firmware and trainer tests")
    parser.add_argument("--allow-headless", action="store_true", help="allow explicit Tk display skips")
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT))
    directory = ROOT / "tests"
    try:
        suite = collect(directory, with_companion=args.with_companion)
    except Exception as error:
        print(f"Console test collection failed: {error}", file=sys.stderr)
        return 1
    if args.collect:
        for item in sorted(stable_id(test) for test in flatten(suite)):
            print(item)
        return 0 if suite.countTestCases() else 1
    if not args.with_companion:
        print("Console-only test run. Tests requiring the companion firmware or training checkout:", flush=True)
        for name in sorted(COMPANION_TESTS):
            print(f"  {name}", flush=True)
        print("The Windows ZIP smoke exercises the GUI, CPU training, inference and model install on loopback.",
              flush=True)

    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful() or result.testsRun == 0:
        return 1
    if any("Tk display unavailable" in reason for _, reason in result.skipped) and not args.allow_headless:
        print("GUI tests did not run. Provide a display or use xvfb-run.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
