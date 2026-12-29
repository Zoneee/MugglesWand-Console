from __future__ import annotations
from tests.fixtures.model import PackageFixture
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

TOOL=Path(__file__).resolve().parents[2]
if str(TOOL) not in sys.path:sys.path.insert(0,str(TOOL))
from console.models.model_package import compute_bundle_hash,validate_model_package,validate_recipe_current
from console.capture.smooth_preprocessing import PROFILE,PROFILE_HASH,PROFILE_ID
from console.training.training_recipe import build_recipe,recipe_summary
from tests.fixtures.training import defaults,personal


class PackageTests(PackageFixture):


    def test_valid_package_is_independent_of_current_dataset(self):
        valid=validate_model_package(self.path)
        self.assertEqual(valid['model_bundle_sha256'],self.manifest['model_bundle_sha256'])
        self.assertFalse(self.data.exists())
        validate_recipe_current(self.path,self.data)
        personal(self.data)
        # Immutable diagnosis remains available; upload freshness is lost.
        validate_model_package(self.path)
        with self.assertRaisesRegex(ValueError,'个人样本'):
            validate_recipe_current(self.path,self.data)

    def test_bundle_identity_covers_weights_norm_profile_and_quantization(self):
        original=compute_bundle_hash(self.manifest)
        for field,value in (('mean',[1.,.1]),('std',[1.,3.]),('model_sha256','0'*64),
                            ('preprocess_hash','0'*64),('trigger_threshold',.7)):
            changed=copy.deepcopy(self.manifest);changed[field]=value
            self.assertNotEqual(original,compute_bundle_hash(changed))
        changed=copy.deepcopy(self.manifest);changed['input']['scale']=.25
        self.assertNotEqual(original,compute_bundle_hash(changed))
        changed=copy.deepcopy(self.manifest);changed['runtime_policy']={'max_seconds':5}
        self.assertEqual(original,compute_bundle_hash(changed))

    def test_mutated_model_or_normalization_is_rejected(self):
        self.manifest['mean'][0]=1;self.write()
        with self.assertRaisesRegex(ValueError,'归一化'):
            validate_model_package(self.path)
        self.manifest['mean'][0]=0;self.write()
        (self.run/'gesture_model.tflite').write_bytes(b'bad model')
        with self.assertRaisesRegex(ValueError,'模型文件'):
            validate_model_package(self.path)

    def test_custom_threshold_cannot_disagree_with_fixed_firmware(self):
        self.manifest['trigger_threshold']=.5
        self.manifest['model_bundle_sha256']=compute_bundle_hash(self.manifest);self.write()
        with self.assertRaisesRegex(ValueError,'固定为 0.6'):
            validate_model_package(self.path)

    def test_dataset_version_cannot_select_a_different_firmware_preprocessor(self):
        # dataset_version is excluded from bundle identity, so it must be
        # checked against the signed execution profile before a build.
        self.manifest['dataset_version'] = 2
        self.write()
        with self.assertRaisesRegex(ValueError, '数据集版本与模型输入处理版本不一致'):
            validate_model_package(self.path)

    def test_changed_frozen_recipe_is_not_accepted_for_upload(self):
        (self.run/'training-recipe.json').write_text('{}')
        validate_model_package(self.path)
        with self.assertRaisesRegex(ValueError,'配方已变化'):
            validate_recipe_current(self.path,self.data)


if __name__=='__main__':unittest.main()
