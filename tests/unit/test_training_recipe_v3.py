from __future__ import annotations

from collections import Counter
import csv
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from shutil import move
from unittest.mock import patch

TOOL = Path(__file__).resolve().parents[2]
if str(TOOL) not in sys.path: sys.path.insert(0, str(TOOL))
from console.storage import gesture_dataset as dataset_v3
from console.capture.smooth_preprocessing import Filter
from console.training import training_recipe as recipe
from console.training.workflow import training_problem_v3
from console.training.train_offline import training_statistics


def defaults(root, count=3):
    root.mkdir()
    for label in range(13):
        with (root / f'{label}.csv').open('w', newline='') as stream:
            writer = csv.writer(stream)
            for sample in range(count):
                writer.writerow([label] + [0.2 * (label + 1) + 0.001 * sample + 0.0001 * i for i in range(200)])


def personal(root, label=0, number=0, training_only=False, duration=0.8):
    length = int(duration * 100) + 1
    raw = [dict(stream_id=f'fixture-{label}-{number}', seq=i, t_us=i*10000,
                gx=0.7+number*.02, gz=0.2+label*.01, flags=0, dropped=0) for i in range(length)]
    return dataset_v3.save_attempt(root, label, {'mode':'manual', 'frames':raw,
              'initial_state':Filter().state, 'max_seconds':3,
              'training_only':training_only}, save_sample=True)


class RecipeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve(); self.default = self.base/'defaults'; self.data = self.base/'personal'
        defaults(self.default)

    def build(self, target=5, seconds=3):
        return recipe.build_recipe(self.data, target, seconds, default_dir=self.default)

    def test_all_defaults_are_readonly_approximate_sources_not_personal_captures(self):
        result = self.build()
        self.assertFalse(self.data.exists())
        self.assertEqual(len(result['samples']), 39)
        self.assertTrue(all(x['source']=='default' for x in result['class_sources'].values()))
        self.assertTrue(result['sources']['default']['timing_assumed'])
        self.assertFalse(result['sources']['default']['real_raw_available'])
        self.assertEqual({k:len(v) for k,v in result['partitions'].items()}, {'train':13,'validation':13,'test':13})
        recipe.validate_recipe(result)

    def test_one_complete_personal_class_replaces_default_class_without_copying_other_csvs(self):
        for index in range(5): personal(self.data,number=index)
        result = self.build()
        self.assertEqual(result['class_sources']['0']['source'], 'personal')
        self.assertEqual(Counter(result['samples'][i]['label'] for i in result['partitions']['train'])[0],3)
        self.assertEqual({p.name for p in self.data.glob('*.csv')},{'0.csv'})
        self.assertNotIn('0.csv',result['sources']['default']['files'])
        self.assertEqual(result['class_sources']['1']['count'],3)

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "requires NumPy")
    def test_v3_balanced_statistics_match_source_trainer_on_uneven_partitions(self):
        import numpy as np

        samples = [
            {"label": label, "group_id": f"{label}-{i:03d}", "training_only": False}
            for label in range(13) for i in range(5 if label == 0 else 120)
        ]
        partitions = recipe._splits(samples, 42)
        labels = np.array([sample["label"] for sample in samples], dtype=np.int32)
        for name, personal, default in (("train", 3, 72), ("validation", 1, 24), ("test", 1, 24)):
            self.assertEqual(list(np.bincount(labels[partitions[name]])), [personal, *([default] * 12)])
        self.assertEqual(len(set(sum(partitions.values(), []))), len(samples))

        channels = np.array([[0., 20.], [13., -6.]], dtype=np.float32)
        features = np.broadcast_to(channels[(labels != 0).astype(int), None, :], (len(labels), 100, 2)).copy()
        features[partitions["validation"]] = 1e8
        features[partitions["test"]] = -1e8
        selected = partitions["train"]
        mean, std, weights = training_statistics(features, labels, selected, np)

        # V3 train.py uses per-sample float32 weights and weighted float64 moments.
        counts = Counter(labels[selected])
        reference = np.array([len(selected) / (13 * counts[label]) for label in labels[selected]], dtype=np.float32)
        mass = reference.astype(np.float64)[:, None, None]
        total = float(mass.sum()) * 100
        training = features[selected].astype(np.float64)
        center = (training * mass).sum(axis=(0, 1)) / total
        spread = np.sqrt(((training - center) ** 2 * mass).sum(axis=(0, 1)) / total) + 1e-6
        np.testing.assert_array_equal(weights, reference)
        np.testing.assert_array_equal(mean, center.astype(np.float32))
        np.testing.assert_array_equal(std, spread.astype(np.float32))
        np.testing.assert_allclose(mean, [12, -4], atol=1e-6)
        np.testing.assert_allclose(std, np.sqrt([12, 48]) + 1e-6, atol=1e-6)

    def test_started_partial_class_never_falls_back_to_defaults(self):
        personal(self.data)
        with self.assertRaisesRegex(ValueError,'不能退回默认'):
            self.build()

    def test_training_only_corrections_cannot_supply_validation_or_test(self):
        for ordinary in (0,1,2):
            samples=[{'label':label,'group_id':f'{label}-{i}', 'training_only':label==0 and i>=ordinary}
                     for label in range(13) for i in range(5)]
            if ordinary<2:
                with self.assertRaisesRegex(ValueError,'至少需要 2 条'):
                    recipe._splits(samples,42)
            else:
                partitions=recipe._splits(samples,42)
                for key in ('validation','test'):
                    self.assertTrue(all(not samples[i]['training_only'] for i in partitions[key]))
                    self.assertEqual(sum(samples[i]['label']==0 for i in partitions[key]),1)
                self.assertEqual(sum(samples[i]['label']==0 for i in partitions['train']),3)

    def test_same_group_never_crosses_folds_even_for_duplicate_variants(self):
        samples=[{'label':label,'group_id':f'{label}-{i//2}', 'training_only':False}
                 for label in range(13) for i in range(10)]
        partitions=recipe._splits(samples,42); membership={}
        for name,indices in partitions.items():
            for i in indices:
                key=samples[i]['group_id']
                self.assertEqual(membership.setdefault(key,name),name)
        samples.append({'label':1,'group_id':'0-0','training_only':False})
        with self.assertRaisesRegex(ValueError,'多个标签'):
            recipe._splits(samples,42)

    def test_recipe_digest_separates_runtime_policy_from_numeric_sources(self):
        first=self.build(seconds=3);second=self.build(seconds=4)
        self.assertEqual(first['recipe_hash'],second['recipe_hash'])
        self.assertNotEqual(first['runtime_policy'],second['runtime_policy'])
        first['samples'][0]['features'][0][0]+=1
        with self.assertRaisesRegex(ValueError,'摘要'):
            recipe.validate_recipe(first)
        # Cached data cannot be corrupted by a caller changing its returned copy.
        recipe.validate_recipe(self.build())

    def test_source_freshness_ignores_unused_defaults_but_detects_used_files(self):
        for index in range(5): personal(self.data,number=index)
        full=self.build();summary=recipe.recipe_summary(full)
        (self.default/'0.csv').write_text('unused now')
        recipe.validate_source_snapshot(summary,self.data)
        with (self.default/'1.csv').open('a') as stream:stream.write('\n')
        with self.assertRaisesRegex(ValueError,'默认数据'):
            recipe.validate_source_snapshot(summary,self.data)

    def test_relocated_windows_console_uses_identical_bundled_defaults(self):
        summary = recipe.recipe_summary(self.build())
        moved = self.base / "relocated-defaults"
        move(self.default, moved)
        with (patch.object(recipe, "BUNDLE", self.base),
              patch.object(recipe, "DEFAULT_ORIGINAL_DIR", moved)):
            recipe.validate_source_snapshot(summary, self.data, target=5, max_seconds=3)
        self.assertEqual(Path(summary["sources"]["default"]["path"]), self.default)

    def test_shorter_policy_checks_actual_filtered_movement_not_old_button_limit(self):
        for index in range(5):personal(self.data,number=index,duration=1.6)
        self.build(seconds=3)
        with self.assertRaisesRegex(ValueError,'当前时长'):
            self.build(seconds=1)

    def test_legacy_personal_directory_is_never_silently_migrated(self):
        self.data.mkdir();(self.data/'0.csv').write_text('0,1,2\n')
        with self.assertRaisesRegex(ValueError,'旧数据'):
            self.build()
        self.assertEqual((self.data/'0.csv').read_text(),'0,1,2\n')


if __name__=='__main__':unittest.main()
