"""Run the existing Console suites, reporting tests that need separate public sources."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIRMWARE_TESTS = {
    "test_device_control_firmware", "test_device_control_policy", "test_firmware_bindings_v4",
    "test_firmware_lights_v4", "test_firmware_management", "test_firmware_runtime43",
    "test_firmware_transport", "test_network_policy", "test_runtime43", "test_web_bindings44",
    "test_web_network", "test_effects.EffectsTests.test_preview_matches_actual_portable_firmware_renderer",
    "test_pov_v4.PovTests.test_isolated_build_embeds_selected_assets_and_records_exact_identity",
    "test_pov_v4.PovTests.test_network_upgrade_preserves_hardware_duration_and_rejects_drift",
    "test_preprocessing_v2.FirmwareParityTests", "test_preprocessing_v3.FirmwareParityTests",
}


def flatten(suite):
    for entry in suite:
        if isinstance(entry, unittest.TestSuite):
            yield from flatten(entry)
        else:
            yield entry


def main():
    sys.path.insert(0, str(ROOT))
    directory = ROOT / "tests"
    loader = unittest.TestLoader()
    missing = FIRMWARE_TESTS | {"test_training"}
    print("Console-only test run. Tests requiring the companion firmware or training checkout:", flush=True)
    for name in sorted(missing):
        print(f"  {name}", flush=True)
    print("The Windows ZIP smoke separately opens the Console, trains on CPU and tests the model protocol on loopback.",
          flush=True)

    suite = unittest.TestSuite()
    for path in sorted(directory.glob("test_*.py")):
        if path.stem in missing:
            continue
        for test in flatten(loader.discover(str(directory), pattern=path.name)):
            identifier = test.id()
            if not any(identifier == name or identifier.startswith(name + ".") for name in missing):
                suite.addTest(test)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful() or result.testsRun == 0:
        return 1
    if any("Tk display unavailable" in reason for _, reason in result.skipped):
        if "--allow-headless" not in sys.argv:
            print("GUI tests did not run. Provide a display or use xvfb-run.", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
