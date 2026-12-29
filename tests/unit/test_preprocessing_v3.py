"""Signal behavior, replay and shared-vector tests of actual C++ V3 code."""
from __future__ import annotations
import copy
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

TOOL = Path(__file__).resolve().parents[2]
if str(TOOL) not in sys.path:
    sys.path.insert(0, str(TOOL))
from console.capture import smooth_preprocessing as p


def frames(values, intervals=(10000,), begin=0):
    result, at = [], begin
    for i, value in enumerate(values):
        if i:
            at += intervals[(i - 1) % len(intervals)]
        gx, gz = value if isinstance(value, tuple) else (value, 0.0)
        result.append(dict(stream_id="test", seq=i, t_us=at, gx=gx, gz=gz, flags=0, dropped=0))
    return result


def action(count=80, amplitude=0.8):
    return frames([0.0] * 50 + [amplitude] * count + [0.0] * 60)


def events(raw, seconds=3):
    gate = p.Segmenter(seconds)
    out = []
    for i, frame in enumerate(raw):
        result = gate.feed(frame)
        if result:
            out.append((i, result))
    return out


class SignalTests(unittest.TestCase):
    def test_duration_policy_is_validated_and_not_in_feature_hash(self):
        original = p.PROFILE_HASH
        for value in (1, "1.5", 3, 4.5, 5):
            self.assertEqual(p.policy(value)["max_motion_us"], int(float(value) * 1e6))
        for value in (True, None, 0.5, 5.5, "x", math.nan, 1.25):
            with self.subTest(value=value), self.assertRaises(ValueError):
                p.policy(value)
        self.assertNotIn("max_motion_us", p.PROFILE)
        self.assertEqual(p.PROFILE_HASH, original)
        raw = action()
        self.assertEqual(p.preprocess(raw, max_seconds=1)["features"], p.preprocess(raw, max_seconds=5)["features"])

    def test_filter_attenuates_high_frequency_but_preserves_constant_signal(self):
        raw = frames([math.sin(2 * math.pi * 20 * i / 100) for i in range(300)])
        filt = p.Filter()
        filtered = [filt.feed(f)["gx"] for f in raw]
        before = math.sqrt(sum(f["gx"] ** 2 for f in raw[50:]) / 250)
        after = math.sqrt(sum(v * v for v in filtered[50:]) / 250)
        self.assertLess(after, before * 0.4)
        constant = p.Filter()
        self.assertEqual([constant.feed(f)["gx"] for f in frames([0.75] * 100)], [0.75] * 100)

    def test_raw_is_unchanged_and_seed_replays_continuous_filter_exactly(self):
        raw = frames([(math.sin(i / 7), math.cos(i / 11)) for i in range(240)], intervals=(8000, 12000))
        original = copy.deepcopy(raw)
        filt = p.Filter()
        all_filtered, seeds = [], []
        for frame in raw:
            seeds.append(filt.state)
            all_filtered.append(filt.feed(frame))
        for first in (1, 19, 77):
            restored = p.Filter(json.loads(json.dumps(seeds[first])))
            replay = [restored.feed(f) for f in raw[first:200]]
            self.assertEqual(replay, all_filtered[first:200])
        self.assertEqual(raw, original)

    def test_gap_resets_filter_and_cannot_splice_an_action(self):
        raw = action()
        raw[85]["seq"] += 2
        gate_events = events(raw)
        self.assertTrue(any(e["status"] == "rejected" for _, e in gate_events))
        self.assertFalse(any(e["status"] == "complete" for _, e in gate_events))
        filt = p.Filter()
        filt.feed(frames([1])[0])
        bad = frames([0, 0])[1]
        bad["flags"] = 1
        with self.assertRaises(ValueError):
            filt.feed(bad)
        self.assertIsNone(filt.state["previous_frame"])
        clean = frames([0.25])[0]
        self.assertEqual(filt.feed(clean)["gx"], 0.25)

    def test_auto_event_replays_seed_and_keeps_filter_between_gestures(self):
        raw = frames([0.0] * 50 + [0.8] * 80 + [0.0] * 70 + [0.9] * 60 + [0.0] * 60)
        actual = events(raw)
        self.assertEqual([event["status"] for _, event in actual], ["complete", "complete"])
        for _, event in actual:
            replay = p.preprocess(event["frames"], initial_state=event["initial_state"])
            self.assertEqual(replay["features"], event["features"])
            self.assertEqual(replay["filtered_frames"], event["filtered_frames"])
            self.assertIsNotNone(event["initial_state"]["previous_frame"])

    def test_duration_gate_uses_complete_motion_and_never_saves_truncated_prefix(self):
        self.assertEqual([e["status"] for _, e in events(action(440), 5)], ["complete"])
        self.assertEqual([e["status"] for _, e in events(action(440), 3)], ["rejected"])
        boundary = frames([0.8] * 301)
        self.assertEqual(len(p.preprocess(boundary, manual=True, max_seconds=3)["features"]), 100)
        with self.assertRaises(ValueError):
            p.preprocess(frames([0.8] * 302), manual=True, max_seconds=3)
        self.assertFalse(any(e["status"] == "complete" for _, e in events(frames([0.0]*50+[4.0]+[0.0]*60))))

    def test_legacy_adapter_is_explicit_assumption_without_fake_raw_metadata(self):
        result = p.preprocess_legacy_window([[math.sin(i / 9), 0] for i in range(100)])
        self.assertTrue(result["timing_assumed"])
        self.assertEqual(result["assumed_sample_hz"], 100)
        self.assertEqual(len(result["features"]), 100)
        self.assertNotIn("frames", result)
        self.assertNotIn("initial_state", result)


@unittest.skipUnless(shutil.which("g++"), "host g++ is required for firmware parity")
class FirmwareParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.program = Path(cls.temporary.name) / "v3"
        model = TOOL.parent.parent / "2.Firmware/MugglesWand-src/src/Model"
        result = subprocess.run(["g++", "-std=c++11", "-Wall", "-Wextra", "-Werror", "-I", str(model),
                                 str(model / "GesturePreprocessV3.cpp"), str((Path(__file__).resolve().parents[1] / "fixtures/preprocess_v3_host.cpp")),
                                 "-o", str(cls.program)], capture_output=True, text=True)
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)

    def host(self, mode, raw, manual=False, seconds=3, seed=None):
        seeded = bool(seed and seed.get("previous_frame") is not None)
        lines = [f"{mode} {int(manual)} {int(seconds*1000)} {int(seeded)} {len(raw)}"]
        def row(f):
            return f"{f['seq']} {f['t_us']} {f['gx']:.17g} {f['gz']:.17g} {f['flags']} {f['dropped']}"
        if seeded:
            lines.append(row(seed["previous_frame"]) + f" {seed['gx']:.17g} {seed['gz']:.17g}")
        lines.extend(row(f) for f in raw)
        completed = subprocess.run([str(self.program)], input="\n".join(lines)+"\n", text=True,
                                   capture_output=True, check=True, timeout=5)
        return completed.stdout.splitlines()

    def assert_prepared(self, expected, lines):
        start, end, weak = map(int, lines[0].split())
        self.assertEqual((start,end,bool(weak)), (expected["used_start"],expected["used_end"],expected["weak_signal"]))
        self.assertEqual(len(lines[1:]),100)
        for wanted, line in zip(expected["features"],lines[1:]):
            for a,b in zip(wanted,map(float,line.split())):
                self.assertAlmostEqual(a,b,delta=max(2e-7,abs(a)*2e-7))

    def test_exact_profile_and_continuous_seeded_ema_match_cpp(self):
        self.assertEqual(self.host("H",[]),[p.PROFILE_ID,p.PROFILE_HASH])
        raw = frames([(math.sin(i/9), math.cos(i/17)) for i in range(250)], intervals=(5000,15000), begin=10**16)
        filt=p.Filter()
        for f in raw[:53]: filt.feed(f)
        seed=filt.state
        expected=[filt.feed(f) for f in raw[53:]]
        lines=self.host("F",raw[53:],seed=seed)
        for wanted,line in zip(expected,lines):
            tag,gx,gz=line.split()
            self.assertEqual(tag,"ok")
            self.assertAlmostEqual(float(gx),wanted["gx"],delta=2e-7)
            self.assertAlmostEqual(float(gz),wanted["gz"],delta=2e-7)

    def test_manual_and_seed_replay_features_match_cpp(self):
        vectors=[frames([0.0]*30),frames([0.0]*10+[0.2]*3+[0.0]*10),
                 frames([(math.sin(i/13),math.cos(i/21)) for i in range(250)],intervals=(8000,12000))]
        for raw in vectors:
            filt=p.Filter()
            for f in raw[:5]: filt.feed(f)
            seed=filt.state
            expected=p.preprocess(raw[5:],manual=True,initial_state=seed)
            lines=self.host("P",raw[5:],manual=True,seed=seed)
            self.assertEqual(lines[0],"ok")
            self.assert_prepared(expected,lines[1:])

    def test_automatic_gate_and_bounded_capacity_match_cpp(self):
        gap=action()
        gap[80]["flags"]=2
        for raw,seconds in [(action(),3),(action(5),3),(action(440),5),(action(440),3),(gap,3),
                            (frames([0.0]*50+[0.8]*80+[0.0]*70+[0.9]*60+[0.0]*60),3)]:
            expected=events(raw,seconds)
            lines=self.host("S",raw,seconds=seconds)
            at=0
            for index,event in expected:
                tag,i,status,start,end=lines[at].split();at+=1
                self.assertEqual((tag,int(i),int(status)),("event",index,1 if event["status"]=="complete" else 2))
                if event["frames"]:
                    self.assertEqual((int(start),int(end)),(event["frames"][0]["seq"],event["frames"][-1]["seq"]))
                if event["status"]=="complete":
                    self.assert_prepared(event,lines[at:at+101]);at+=101
            self.assertEqual(lines[at],f"capacity {p.Segmenter(seconds).capacity}")
            self.assertEqual(at+1,len(lines))


if __name__ == "__main__":
    unittest.main()
