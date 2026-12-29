from __future__ import annotations
from pathlib import Path
import shutil
import sys
import unittest

TOOL=Path(__file__).resolve().parents[2]
if str(TOOL) not in sys.path:sys.path.insert(0,str(TOOL))
from tests.fixtures import model as fixtures
from tests.fixtures.training import personal
from console.storage.io import atomic_json
from console.training.workflow import current_model_v3,diagnostic_model


class WorkflowV3Tests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.PackageFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.data, self.run = fixture.data.resolve(), fixture.run.resolve()
        self.selected=self.data/'.gesture-trainer/runs/20260101-fixture'
        shutil.copytree(self.run,self.selected)
        self.result=self.selected/'training-result.json'
        self.state=self.data/'.gesture-trainer/state.json'
        atomic_json(self.state,{'status':'complete','result':str(self.result.relative_to(self.data))})

    def test_valid_package_is_independent_of_current_dataset(self):
        path,_=current_model_v3(self.data)
        self.assertEqual(path,self.result)
        personal(self.data)
        path,_=current_model_v3(self.data)
        self.assertIsNone(path)
        historical,reason=diagnostic_model(self.data)
        self.assertEqual(historical,self.result)
        self.assertIn('诊断',reason)

    def test_failed_training_blocks_upload_but_keeps_diagnostic_package(self):
        atomic_json(self.state,{'status':'failed','result':'.gesture-trainer/runs/missing/training-result.json'})
        self.assertIsNone(current_model_v3(self.data)[0])
        result,reason=diagnostic_model(self.data)
        self.assertEqual(result,self.result)
        self.assertIn('历史模型',reason)

    def test_runtime_duration_alone_does_not_invalidate_numeric_model(self):
        self.assertEqual(current_model_v3(self.data,max_seconds=4)[0],self.result)

    def test_explicit_state_uses_its_run_even_if_a_newer_run_exists(self):
        shutil.copytree(self.run, self.selected.with_name("99999999-other"))
        self.assertEqual(current_model_v3(self.data)[0], self.result)

    def test_broken_state_never_authorizes_upload_or_hides_historical_model(self):
        for state in (b"{", b"[]", b'{"status":"complete","result":"../outside.json"}'):
            with self.subTest(state=state):
                self.state.write_bytes(state)
                self.assertIsNone(current_model_v3(self.data)[0])
                self.assertEqual(diagnostic_model(self.data)[0], self.result)


if __name__=='__main__':unittest.main()
