from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core import parser


class ParserTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_parser_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def test_invalid_input_type(self) -> None:
        with self.assertRaises(parser.ParseError) as ctx:
            parser.parse_html(None)  # type: ignore[arg-type]
        self.assertIn("must be a str or Path", str(ctx.exception))

    def test_missing_and_directory_paths(self) -> None:
        with self.assertRaises(parser.ParseError) as ctx:
            parser.parse_html(self.tmp / "missing.txt")
        self.assertIn("not found", str(ctx.exception))

        with self.assertRaises(parser.ParseError) as ctx:
            parser.parse_html(self.tmp)
        self.assertIn("not a file", str(ctx.exception))

    def test_missing_markers_reports_required_markers(self) -> None:
        path = self.tmp / "empty.html"
        path.write_text("<html><body>nothing</body></html>", encoding="utf-8")
        with self.assertRaises(parser.ParseError) as ctx:
            parser.parse_html(path)
        message = str(ctx.exception)
        self.assertIn("missing markers", message)
        self.assertIn("source-columns", message)
        self.assertIn("intermediate-columns", message)
        self.assertNotIn("export-columns", message)

    def test_append_missing_markers_only_lists_required_missing(self) -> None:
        path = self.tmp / "partial.html"
        path.write_text("<html>source-columns</html>", encoding="utf-8")
        detail = parser._append_missing_markers("load failed", path)
        self.assertIn("missing markers: intermediate-columns", detail)
        self.assertNotIn("source-columns", detail)

        path.write_text("<html>source-columns intermediate-columns</html>", encoding="utf-8")
        self.assertEqual(
            parser._append_missing_markers("load failed", path), "load failed"
        )

    def test_append_missing_markers_unreadable_path(self) -> None:
        self.assertEqual(
            parser._append_missing_markers("detail", self.tmp / "missing.txt"),
            "detail",
        )


if __name__ == "__main__":
    unittest.main()
