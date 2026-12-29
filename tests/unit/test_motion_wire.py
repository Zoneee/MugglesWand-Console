"""Bounded protocol 2 decoding accepts packets only after framing and validation."""
import unittest

from console.capture.wire import NDJSONDecoder, ProtocolError, motion_frame
from tests.fixtures.capture import frame


class MotionWireTests(unittest.TestCase):
    def test_partial_multiple_corrupt_and_oversize_lines(self):
        decoder = NDJSONDecoder()
        self.assertEqual(list(decoder.feed(b'{"type":"po')), [])
        self.assertEqual(list(decoder.feed(b'ng"}\n{"type":"pong"}\n')),
                         [{"type": "pong"}, {"type": "pong"}])
        for content in (b'[{"type":"pong"}]\n', b'{"type":"sample","gx":NaN}\n',
                        b'x' * 512, b'{bad}\n'):
            with self.subTest(content=content[:25]), self.assertRaises(ProtocolError):
                list(NDJSONDecoder().feed(content))
        for changes in ({"seq": True}, {"t_us": -1}, {"gx": float("nan")}, {"stream_id": ""}):
            with self.subTest(changes=changes), self.assertRaises(ProtocolError):
                motion_frame({**frame(0), **changes})

    def test_historical_text_is_not_a_protocol_packet(self):
        from tests.fixtures.legacy_fixture import interrupted_trace

        log = interrupted_trace(self)
        original = log.read_bytes()
        with self.assertRaises(ProtocolError):
            list(NDJSONDecoder().feed(original.splitlines(keepends=True)[0]))
        self.assertEqual(log.read_bytes(), original)
