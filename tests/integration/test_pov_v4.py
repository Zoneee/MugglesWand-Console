"""POV correctness, immutable catalog, and model-independent preservation."""
import copy
import json
from pathlib import Path
import sys
import shutil
import tempfile
import unittest
from unittest.mock import patch
from PIL import Image, ImageChops, ImageOps

from console.bindings import pov_library as pov
from console.firmware import upgrade_flow as deploy
from console.firmware import deployment
from tests.fixtures.firmware import app_image
from tests.fixtures import firmware as deployment_fixtures


class PovTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.library = pov.builtin_library()

    def test_two_complete_words_are_shipped_and_reproducible(self):
        self.assertEqual([a['name'] for a in self.library['assets']], ['MugglesWand','Star','Rainbow','Lumos','Nox'])
        # Regenerate the color catalog from its versioned masks. FreeType's
        # runtime antialiasing may differ across the supported hosts.
        for asset, mask in zip(self.library['assets'][3:], pov.mono_library()['assets'][3:]):
            self.assertEqual(asset['id'], mask['id'])
            self.assertEqual(asset['pixels'], pov.colorize_builtin(mask)['pixels'])
            self.assertIsNotNone(pov.asset_image(pov.make_text_asset(asset['name'])).getbbox())
            self.assertEqual(asset['rows']*10, 1280)
            self.assertEqual(asset['brightness'], 64)
            image = pov.asset_image(asset)
            self.assertEqual(image.size, (128,41))
            box = image.getbbox()
            self.assertIsNotNone(box)
            self.assertGreater(box[0],0)
            self.assertGreater(box[1],0)
            self.assertLess(box[2],128)
            self.assertLess(box[3],41)
        self.assertNotEqual(self.library['assets'][3]['pixels'], self.library['assets'][4]['pixels'])

    def test_color_masks_keep_old_edges_and_endpoints(self):
        old=pov.mono_library()
        self.assertEqual(len(self.library["assets"]),5)
        for white,asset in zip(old["assets"],self.library["assets"]):
            if asset["name"] in ("MugglesWand","Rainbow"):
                self.assertEqual(white,asset)
                continue
            self.assertNotEqual(white["sha256"],asset["sha256"])
            first=pov.asset_image(white)
            new=pov.asset_image(asset)
            for key in ("id","rows","width","direction","brightness"):
                self.assertEqual(white[key],asset[key])
            for grey, rgb in zip(first.getdata(),new.getdata()):
                self.assertEqual(any(grey),any(rgb))
            coords=sorted((x if asset["name"]=="Star" else y,new.getpixel((x,y)))
                          for x in range(new.width) for y in range(new.height) if first.getpixel((x,y))[0]==255)
            top, bottom = coords[0][1],coords[-1][1]
            if asset["name"]=="Lumos":
                self.assertGreater(top[0],top[1]*2)
                self.assertGreater(bottom[1],140)
            elif asset["name"]=="Nox":
                self.assertGreater(top[1],bottom[1])
                self.assertEqual(top[2]+bottom[2],0)
            else:
                self.assertGreater(bottom[0],top[0])
                self.assertGreater(max(rgb[1] for _,rgb in coords),190)
                self.assertTrue(all(rgb[2]>240 for _,rgb in coords))

    def test_working_migration_keeps_old_bytes_and_custom_assets(self):
        old=pov.add_asset(pov.mono_library(),pov.make_text_asset("ABC"))
        path=self.root/".gesture-trainer/pov-library.json"
        pov.save_library(path,old)
        raw=path.read_bytes()
        migrated,backup=pov.migrate_working_library(path)
        self.assertEqual(backup.read_bytes(),raw)
        self.assertEqual(migrated['assets'][5:],old['assets'][5:])
        self.assertEqual(migrated['assets'][:5],self.library['assets'])
        self.assertEqual(pov.migrate_working_library(path),(migrated,None))
        self.assertEqual(deploy.preservation_pov_library(old,[self.root]),old)
        self.assertEqual(deploy.preservation_pov_library(pov.mono_library(),[]),pov.mono_library())
        mixed=copy.deepcopy(old)
        mixed['assets'][3]=self.library['assets'][3]
        with self.assertRaisesRegex(ValueError,'内置'):
            pov.validate_library(pov._library(mixed['assets']))
        with self.assertRaisesRegex(ValueError,'历史部署'):
            pov.migrate_working_library(self.root/'.gesture-trainer/runs/test/pov-library.json')



    def test_mirror_changes_picture_not_led_orientation(self):
        first = pov.make_text_asset('F12', direction='v_left_right')
        flipped = pov.make_text_asset('F12', direction='v_left_right', mirror=True)
        self.assertIsNone(ImageChops.difference(ImageOps.mirror(pov.asset_image(first)), pov.asset_image(flipped)).getbbox())
        # Bottom LED displays bottom pixel. Reversing rows is the *sweep* reverse.
        image = pov.asset_image(first)
        self.assertEqual(tuple(first['pixels'][30][0]), image.getpixel((30,40)))
        horizontal = pov.make_text_asset('F12', direction='h_top_down')
        image = pov.asset_image(horizontal)
        self.assertEqual(tuple(horizontal['pixels'][30][0]), image.getpixel((40,30)))

    def test_missing_chinese_glyph_and_empty_text_are_rejected(self):
        for text in ('', '\n', '王', 'a'*81, 'The quick brown fox jumps over the lazy dog'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                pov.make_text_asset(text)

    def test_transparent_pixels_do_not_leak_and_animation_not_silent_first_frame(self):
        image = Image.new('RGBA',(8,8),(255,0,0,0))
        source = self.root/'transparent.png'
        image.save(source)
        self.assertIsNone(pov.asset_image(pov.make_image_asset(source)).getbbox())
        animated = self.root/'two.gif'
        Image.new('RGB',(8,8),'red').save(animated,save_all=True,append_images=[Image.new('RGB',(8,8),'blue')])
        with self.assertRaisesRegex(ValueError,'静态'):
            pov.make_image_asset(animated)

    def test_limit_counts_only_custom_and_bound_deletion_is_rejected(self):
        lib = self.library
        for i in range(8):
            lib = pov.add_asset(lib, pov.make_text_asset(str(i)))
        self.assertEqual(len(lib['assets']),13)
        with self.assertRaisesRegex(ValueError,'8'):
            pov.add_asset(lib,pov.make_text_asset('9'))
        asset_id = lib['assets'][-1]['id']
        with self.assertRaisesRegex(ValueError,'引用'):
            pov.remove_asset(lib,asset_id,[asset_id])
        self.assertEqual(len(pov.remove_asset(lib,asset_id)['assets']),12)
        with self.assertRaisesRegex(ValueError,'内置'):
            pov.remove_asset(lib,'builtin.lumos')

    def test_builtin_copy_is_custom_and_identity_detects_tampering(self):
        lib = pov.add_asset(self.library,self.library['assets'][3])
        self.assertFalse(lib['assets'][-1]['builtin'])
        self.assertEqual(lib['assets'][-1]['pixels'],lib['assets'][3]['pixels'])
        lib['assets'][-1]['pixels'][0][0][0] ^= 1
        with self.assertRaisesRegex(ValueError,'校验'):
            pov.validate_library(lib)
        lib = copy.deepcopy(self.library)
        lib['assets'][0]['name']='tampered'
        pov._seal(lib['assets'][0])
        lib['pov_library_sha256']=pov._library_hash(lib['assets'])
        with self.assertRaisesRegex(ValueError,'内置'):
            pov.validate_library(lib)

    def test_atomic_roundtrip_and_lookup_exact_installed_library(self):
        lib = pov.add_asset(self.library,pov.make_text_asset('LOVE'))
        path = self.root/'.gesture-trainer/pov-deployments/run/firmware/pov-library.json'
        pov.save_library(path,lib)
        # Search nested firmware snapshots as well as mutable working libraries.
        found = deploy.preservation_pov_library({'pov_library_sha256':lib['pov_library_sha256']},[self.root])
        self.assertEqual(found,lib)
        with self.assertRaisesRegex(deployment.DeploymentError,'备份'):
            deploy.preservation_pov_library({'pov_library_sha256':'a'*64},[self.root])

    def test_application_validation_rejects_bootloader_and_truncated_descriptor(self):
        valid = app_image()
        deployment._validate_firmware_bytes(valid)
        for damaged in (valid[:24], valid[:32]+bytes(256), b'\0'*4096):
            with self.assertRaises(deployment.DeploymentError):
                deployment._validate_firmware_bytes(damaged)

    def test_bound_pattern_prevents_accidental_removal(self):
        data={'bindings':[{'id':0,'enabled':False,'light':{'type':'pov','params':{'asset_id':'custom.keep'}}}]}
        self.assertEqual(deploy.referenced_assets(data),{'custom.keep'})
        with self.assertRaises(deployment.DeploymentError):
            deploy.verify_pov_build({'pov_library_sha256':'bad'},self.library)

    def test_isolated_build_embeds_selected_assets_and_records_exact_identity(self):
        fixture=deployment_fixtures.DeploymentFixture();fixture.setUp();self.addCleanup(fixture.doCleanups)
        _,result,model=fixture.manifest()
        source,compiler=fixture.source_and_compiler()
        app=source/'src/APP';app.mkdir()
        shutil.copy2(pov.FIRMWARE/'src/APP/APP_POVPatterns.h',app/'APP_POVPatterns.h')
        before=deployment._source_hashes(source)
        lib=pov.add_asset(self.library,pov.make_text_asset('F12'))
        with patch.object(deployment, "local_pio_command", return_value=[sys.executable, str(compiler)]):
            artifact=deployment.prepare_firmware(source,result,fixture.root/'with-pov',fixture.cancel,fixture.emit,pov_library=lib)
        built=json.loads((artifact.parent/'firmware.json').read_text())
        deploy.verify_pov_build(built,lib)
        self.assertEqual(built['model_sha256'],model['model_sha256'])
        self.assertEqual(pov.load_library(artifact.parent/'pov-library.json'),lib)
        self.assertEqual(pov.load_library(artifact.parent/'source/src/APP/pov-library.json'),lib)
        header = (artifact.parent/'source/src/APP/APP_POVCatalog.h').read_text()
        self.assertNotIn('kPovPatterns', header)
        for i, asset in enumerate(lib['assets']):
            self.assertIn(f'&kPovAsset{i}[0][0]', header)
            self.assertIn('CRGB(%d,%d,%d)' % tuple(asset['pixels'][0][0]), header)
        self.assertEqual(deployment._source_hashes(source),before)




if __name__ == '__main__':
    unittest.main()
