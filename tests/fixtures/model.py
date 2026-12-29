"""A published model package with synthetic bytes for manifest validation."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from console.capture.smooth_preprocessing import PROFILE, PROFILE_HASH, PROFILE_ID
from console.models.model_package import compute_bundle_hash
from console.training.training_recipe import build_recipe, recipe_summary
from tests.fixtures.training import defaults


class PackageFixture(unittest.TestCase):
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
