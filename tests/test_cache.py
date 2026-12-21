from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import cache


class CacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_cache_"))
        self.addCleanup(
            lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True)
        )
        self.out_dir = self.tmp / "output"

    def _write(self, relative: str, content: str = "x") -> Path:
        path = self.out_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def _populate(self) -> None:
        self._write("html/slimedit_1.txt", "abc")
        self._write("html/slimedit_2.txt", "de")
        self._write("cache/twig/intermediate/site_1.json", "{}")
        self._write("cache/twig/export/1.json", "{}")
        self._write("cache/rulebox/intermediate/site_1.json", "{}")
        self._write("cache/rulebox/intermediate/site_1.empty.json", "{}")
        self._write("cache/rulebox/export/1.json", "{}")
        self._write("reports/project/site/feed.xlsx", "report")

    def test_cache_paths_match_pipeline_layout(self) -> None:
        self.assertEqual(
            cache.cache_path(self.out_dir, "html"), self.out_dir / "html"
        )
        self.assertEqual(
            cache.cache_path(self.out_dir, "twig"),
            self.out_dir / "cache" / "twig",
        )
        self.assertEqual(
            cache.cache_path(self.out_dir, "rulebox"),
            self.out_dir / "cache" / "rulebox",
        )
        with self.assertRaises(ValueError):
            cache.cache_path(self.out_dir, "reports")

    def test_stats_count_files_and_bytes_per_category(self) -> None:
        self._populate()
        stats = {stat.key: stat for stat in cache.all_cache_stats(self.out_dir)}
        self.assertEqual(stats["html"].files, 2)
        self.assertEqual(stats["html"].bytes, 5)
        self.assertTrue(stats["html"].exists)
        self.assertEqual(stats["twig"].files, 2)
        self.assertEqual(stats["twig"].bytes, 4)
        self.assertEqual(stats["rulebox"].files, 3)
        self.assertEqual(stats["rulebox"].bytes, 6)
        self.assertEqual(stats["html"].label, "Overview HTML")

    def test_stats_missing_output_dir_reports_zeros(self) -> None:
        stats = cache.all_cache_stats(self.out_dir)
        self.assertEqual(len(stats), 3)
        for stat in stats:
            self.assertFalse(stat.exists)
            self.assertEqual(stat.files, 0)
            self.assertEqual(stat.bytes, 0)

    def test_clear_selected_keeps_other_caches_and_reports(self) -> None:
        self._populate()
        results = cache.clear_caches(self.out_dir, ["html"])
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].ok)
        self.assertEqual(results[0].key, "html")
        self.assertEqual(results[0].files, 2)
        self.assertEqual(results[0].bytes, 5)
        self.assertTrue((self.out_dir / "html").is_dir())
        self.assertEqual(list((self.out_dir / "html").iterdir()), [])
        self.assertTrue(
            (self.out_dir / "cache" / "twig" / "export" / "1.json").exists()
        )
        self.assertTrue(
            (
                self.out_dir
                / "cache"
                / "rulebox"
                / "intermediate"
                / "site_1.empty.json"
            ).exists()
        )
        self.assertTrue(
            (self.out_dir / "reports" / "project" / "site" / "feed.xlsx").exists()
        )

    def test_clear_all_removes_every_cache_category(self) -> None:
        self._populate()
        results = cache.clear_caches(self.out_dir)
        self.assertEqual([r.key for r in results], ["html", "twig", "rulebox"])
        self.assertEqual(sum(r.files for r in results), 7)
        stats = cache.all_cache_stats(self.out_dir)
        self.assertEqual(sum(stat.files for stat in stats), 0)
        self.assertTrue(
            (self.out_dir / "reports" / "project" / "site" / "feed.xlsx").exists()
        )

    def test_clear_missing_category_is_noop(self) -> None:
        results = cache.clear_caches(self.out_dir, ["twig"])
        self.assertEqual(results[0].files, 0)
        self.assertEqual(results[0].bytes, 0)
        self.assertTrue(results[0].ok)

    def test_clear_collects_errors_and_reports_only_removed_files(self) -> None:
        first = self._write("html/slimedit_1.txt", "abc")
        self._write("html/slimedit_2.txt", "de")
        original_unlink = Path.unlink

        def flaky_unlink(path, *args, **kwargs):
            if path == first:
                raise OSError("file is locked")
            return original_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", flaky_unlink):
            results = cache.clear_caches(self.out_dir, ["html"])
        self.assertFalse(results[0].ok)
        self.assertEqual(len(results[0].errors), 1)
        self.assertIn("slimedit_1.txt", results[0].errors[0])
        self.assertEqual(results[0].files, 1)
        self.assertEqual(results[0].bytes, 2)
        self.assertTrue(first.exists())
        self.assertFalse((self.out_dir / "html" / "slimedit_2.txt").exists())

    def test_clearing_rulebox_cache_resets_in_memory_negative_cache(self) -> None:
        from core import rulebox

        sidecar_path = self.out_dir / "cache" / "rulebox" / "intermediate" / "site_1.json"
        self._write(
            "cache/rulebox/intermediate/site_1.empty.json",
            '{"__version__": 1, "entries": {"attr": {"ts": 9999999999, "hint": "empty"}}}',
        )
        rulebox._negative_set(sidecar_path, "attr", "empty")
        self.assertEqual(rulebox._negative_get(sidecar_path, "attr"), "empty")
        cache.clear_caches(self.out_dir, ["rulebox"])
        self.assertIsNone(rulebox._negative_get(sidecar_path, "attr"))
        self.assertEqual(rulebox._negative_inter, {})

    def test_clearing_rulebox_cache_deletes_list_names_and_resets_memory(self) -> None:
        from core import rulebox_lists

        path = rulebox_lists.lists_cache_path(
            self.out_dir / "cache" / "rulebox", "355131"
        )
        rulebox_lists.save_lists(
            path,
            "355131",
            {"90156": {"name": "Own_Factory_SKU", "deleted": False}},
        )
        self.assertIsNotNone(rulebox_lists.get_cached_lists(path))
        cache.clear_caches(self.out_dir, ["rulebox"])
        self.assertFalse(path.exists())
        self.assertIsNone(rulebox_lists.get_cached_lists(path))

    def test_format_size(self) -> None:
        self.assertEqual(cache.format_size(0), "0 B")
        self.assertEqual(cache.format_size(999), "999 B")
        self.assertEqual(cache.format_size(1024), "1.0 KB")
        self.assertEqual(cache.format_size(1536), "1.5 KB")
        self.assertEqual(cache.format_size(1024 * 1024), "1.0 MB")
        self.assertEqual(cache.format_size(5 * 1024 ** 3), "5.0 GB")
        self.assertEqual(cache.format_size(-5), "0 B")


if __name__ == "__main__":
    unittest.main()
