from __future__ import annotations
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
from tests.unit.test_training_recipe_v3 import defaults,personal


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.data=self.root/'data';self.default=self.root/'defaults';defaults(self.default)
        self.run=self.root/'run';self.run.mkdir()
        # These tests exercise metadata/content identity, not the TFLite parser;
        # the real Interpreter is exercised separately with the trained smoke model.
        raw=b'\x20\0\0\0TFL3'+bytes(range(100))
        (self.run/'gesture_model.tflite').write_bytes(raw)
        recipe=build_recipe(self.data,5,3,default_dir=self.default)
        recipe_bytes=json.dumps(recipe).encode();(self.run/'training-recipe.json').write_bytes(recipe_bytes)
        self.manifest={'schema_version':1,'status':'complete','classes':13,'dataset_version':3,
            'model_file':'gesture_model.tflite','model_sha256':hashlib.sha256(raw).hexdigest(),
            'mean':[0.,.1],'std':[1.,2.],'preprocess_id':PROFILE_ID,'preprocess_hash':PROFILE_HASH,
            'preprocess_profile':PROFILE,'trigger_threshold':.6,
            'input':{'shape':[1,100,2],'dtype':'int8','scale':.125,'zero_point':-4},
            'output':{'shape':[1,13],'dtype':'int8','scale':1/256,'zero_point':-128},
            'training_recipe':recipe_summary(recipe),'recipe_file':'training-recipe.json',
            'recipe_file_sha256':hashlib.sha256(recipe_bytes).hexdigest()}
        self.manifest['model_bundle_sha256']=compute_bundle_hash(self.manifest)
        self.path=self.run/'training-result.json';self.write()

    def write(self):self.path.write_text(json.dumps(self.manifest))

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
