import tempfile
import unittest
from pathlib import Path

from chromecaster.portal import (
    PortalStream,
    _load_restore_token,
    _request_path,
    _save_restore_token,
    parse_streams,
)


class ParseStreamsTests(unittest.TestCase):
    def test_parses_portal_start_results(self) -> None:
        # Shape of org.freedesktop.portal.ScreenCast.Start results (unpacked a{sv}).
        results = {
            "streams": [
                (
                    42,
                    {
                        "position": (0, 0),
                        "size": (1920, 1080),
                        "source_type": 1,
                    },
                )
            ],
            "restore_token": "abc",
        }
        self.assertEqual(
            parse_streams(results),
            [
                PortalStream(
                    node_id=42,
                    size=(1920, 1080),
                    position=(0, 0),
                    source_type=1,
                )
            ],
        )

    def test_missing_optional_fields(self) -> None:
        [stream] = parse_streams({"streams": [(7, {})]})
        self.assertEqual(stream, PortalStream(node_id=7))
        self.assertIsNone(stream.size)
        self.assertIsNone(stream.position)
        self.assertIsNone(stream.source_type)

    def test_malformed_entries_are_skipped(self) -> None:
        results = {
            "streams": [
                "not-a-tuple",
                (1,),
                ("bad", {}),
                (3, "not-a-dict"),
                (4, {"size": (10,), "position": "x", "source_type": 2}),
            ]
        }
        streams = parse_streams(results)
        self.assertEqual([s.node_id for s in streams], [3, 4])
        self.assertIsNone(streams[1].size)
        self.assertIsNone(streams[1].position)
        self.assertEqual(streams[1].source_type, 2)
        self.assertEqual(parse_streams({}), [])

    def test_request_path(self) -> None:
        self.assertEqual(
            _request_path("1_234", "chromecaster1_2"),
            "/org/freedesktop/portal/desktop/request/1_234/chromecaster1_2",
        )


class RestoreTokenTests(unittest.TestCase):
    def test_roundtrip_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "token"
            self.assertIsNone(_load_restore_token(path))
            _save_restore_token(path, "token-123")
            self.assertEqual(path.read_text(encoding="utf-8"), "token-123\n")
            self.assertEqual(_load_restore_token(path), "token-123")
            path.write_text("  \n", encoding="utf-8")
            self.assertIsNone(_load_restore_token(path))
            self.assertIsNone(_load_restore_token(None))
            _save_restore_token(None, "ignored")


if __name__ == "__main__":
    unittest.main()
