"""Compatibility checks using disposable releases and simulated catalogs."""
import copy
import json
import os
import tempfile
import unittest
from unittest.mock import patch


from console.firmware import upgrade_flow as deploy
from console.bindings import effects
from console.bindings import pov_library as pov
from console.firmware import upgrade_flow
from console.bindings.center_bindings import BindingEditor
from console.storage.io import sorted_json_bytes
from tests.fixtures.device import bindings
from tests.fixtures.firmware import app_image


class LocalReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, XDG_CONFIG_HOME=tmp.name, LOCALAPPDATA=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.folder = pov.private_root()
        self.folder.mkdir(parents=True)
        self.public = pov.builtin_library()
        self.public_mono = pov.mono_library()
        self.pair = {}
        manifest = {"version": 1}
        for edition, source, name in (
            ("color", self.public, pov.BUILTIN_FILE.name),
            ("mono", self.public_mono, pov.MONO_FILE.name),
        ):
            assets = copy.deepcopy(source["assets"])
            for i in (3, 4):
                assets[i] = pov.make_text_asset(f"T{i}", color="#ff8000" if edition == "color" else "#ffffff")
                assets[i].update(id=f"builtin.demo{i}", builtin=True)
                pov._seal(assets[i])
            self.pair[edition] = lib = pov._library(assets)
            (self.folder / name).write_bytes(sorted_json_bytes(lib))
            manifest[edition] = lib["pov_library_sha256"]
        self.index = self.folder / "index.json"
        self.index.write_text(json.dumps(manifest))

    def test_separate_releases_preview_and_template_require_device_match(self):
        self.assertEqual(self.public, pov.builtin_library())
        catalog = {"effects": [{"type": k, "defaults": effects.default_params(k)} for k in effects.THEME_IDS]}
        for library in (self.public, self.pair["color"], self.pair["mono"]):
            installed = [{k: a[k] for k in ("id", "sha256", "brightness")} for a in library["assets"]]
            table = effects.color_bindings(bindings(), catalog, installed)["bindings"]
            self.assertEqual(len({row["light"]["params"].get("asset_id", row["light"]["type"])
                                  for row in table}), 13)
            for gesture in (1, 2):
                a = library["assets"][gesture + 2]
                self.assertEqual(table[gesture]["light"]["params"]["asset_id"], a["id"])
                self.assertEqual(BindingEditor._find_preview_asset(pov, self.public, [], a["id"], a["sha256"]), a)
        installed[4]["sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            effects.color_bindings(bindings(), catalog, installed)
        self.assertIsNone(BindingEditor._find_preview_asset(pov, self.public, [], installed[4]["id"], "0"*64))

    def test_keep_installed_and_migrate_only_within_matched_pair(self):
        for lib in self.pair.values():
            self.assertEqual(deploy.preservation_pov_library(lib, []), lib)
        old = pov.add_asset(self.pair["mono"], pov.make_text_asset("F12"))
        new = pov.color_library(old)
        self.assertEqual(new["assets"][:5], self.pair["color"]["assets"])
        self.assertEqual(new["assets"][5:], old["assets"][5:])
        with self.assertRaisesRegex(ValueError, "内置"):
            pov.remove_asset(new, new["assets"][4]["id"])
        self.assertEqual(pov.color_library(self.public_mono), self.public)

    def test_no_implicit_trust_of_imported_or_mixed_assets(self):
        mixed = self.pair["color"]["assets"][:4] + self.public["assets"][4:]
        with self.assertRaises(ValueError):
            pov.validate_library(pov._library(mixed))
        self.index.unlink()
        with self.assertRaises(ValueError):
            pov.validate_library(self.pair["color"])
        with self.assertRaises(deploy.Error):
            deploy.preservation_pov_library(self.pair["color"], [self.folder])
        self.assertEqual(pov.builtin_library(), self.public)

    def test_pixel_tampering_blocks_private_build_without_changing_public_defaults(self):
        lib = copy.deepcopy(self.pair["color"])
        lib["assets"][4]["pixels"][0][0][0] ^= 1
        (self.folder / pov.BUILTIN_FILE.name).write_bytes(sorted_json_bytes(lib))
        with self.assertRaisesRegex(ValueError, "校验"):
            deploy.preservation_pov_library(self.pair["color"], [])
        self.assertEqual(deploy.preservation_pov_library(self.public, []), self.public)

    def test_historic_image_duration_requires_exact_digest(self):
        samples = self.folder / "images"
        samples.mkdir()
        image = samples / "history.bin"
        image.write_bytes(app_image(b"old"))
        (self.folder / "firmware-seconds.json").write_text(json.dumps({upgrade_flow.dep._sha256(image): 3}))
        with patch.object(upgrade_flow, "PROJECT_ROOT", self.folder):
            inventory = lambda: upgrade_flow.inventory(samples, self.folder.parent)
            self.assertEqual(inventory()[0]["seconds"], 3)
            image.write_bytes(app_image(b"other"))
            self.assertEqual(inventory()[0]["seconds"], "—")


if __name__ == "__main__":
    unittest.main()
