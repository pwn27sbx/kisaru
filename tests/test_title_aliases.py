"""Tests for scripts/title_aliases.py and Pass 1 altTitles extraction.

All tests are 100% offline and isolate XDG_STATE_HOME inside a TemporaryDirectory.
"""

import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import manga_sources  # noqa: E402
import manhwaweb_source  # noqa: E402
import title_aliases  # noqa: E402
import zonatmo_source  # noqa: E402


class SourceAltTitlesTest(unittest.TestCase):
    def test_zonatmo_list_item_extracts_alt_titles_subtitle_and_synonyms(self):
        raw = {
            "slug": "tienda-del-placer",
            "title": "Tienda del Placer",
            "cover": "/2025/12/x.webp",
            "total_chapters": 136,
            "alt_titles": ["The Hole is Open", "Glory Hole", "구멍가게, 구멍 열었습니다"],
            "subtitle": "La tienda del placer",
            "synonyms": [
                {"text": "Tienda del Placer", "lang": "es"},
                {"text": "The Hole is Open", "lang": "en"},
            ],
        }
        item = zonatmo_source._list_item(raw)
        self.assertEqual(item["title"], "Tienda del Placer")
        self.assertIn("Glory Hole", item["altTitles"])
        self.assertIn("The Hole is Open", item["altTitles"])
        self.assertIn("La tienda del placer", item["altTitles"])

    def test_manhwaweb_map_item_extracts_alt_titles_from_raw_names(self):
        raw = {
            "real_id": "glory_hole_1679782381480",
            "name_esp": "La Tienda del Placer",
            "the_real_name": "La Tienda del Placer",
            "name_raw": "Glory Hole",
            "_imagen": "https://img1mw.xyz/x.webp",
            "_status": "finalizado",
            "_tipo": "manhwa",
            "_numero_cap": 151.5,
        }
        item = manhwaweb_source.map_item(raw)
        self.assertEqual(item["title"], "La Tienda del Placer")
        self.assertEqual(item["altTitles"], ["Glory Hole"])

    def test_mangadex_list_item_extracts_alt_titles(self):
        raw = {
            "id": "abc-123",
            "attributes": {
                "title": {"en": "Glory Hole"},
                "altTitles": [
                    {"tr": "Mavi Kilit"},
                    {"uz": "Ko'k Zindon"},
                    {"es": "La Tienda del Placer"},
                    {"ko": "구멍가게"},
                    {"en": "The Hole is Open"},
                ],
                "status": "completed",
                "lastChapter": "151",
                "tags": [],
            },
            "relationships": [],
        }
        item = manga_sources._list_item(raw)
        self.assertIn("The Hole is Open", item["altTitles"])
        self.assertNotIn("Mavi Kilit", item["altTitles"])
        self.assertNotIn("Ko'k Zindon", item["altTitles"])


class TitleAliasesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_xdg = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = self._tmp.name
        title_aliases.clear_memory_cache()

    def tearDown(self):
        title_aliases.clear_memory_cache()
        if self._old_xdg is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self._old_xdg
        self._tmp.cleanup()

    def test_extract_filters_non_latin_duplicates_short_and_caps_at_two(self):
        answers = [
            ("zonatmo", {
                "results": [{
                    "id": "tienda-del-placer",
                    "title": "Tienda del Placer",
                    "altTitles": [
                        "La tienda del placer",      # article-equivalent to query -> drop
                        "구멍가게, 구멍 열었습니다",    # non-Latin -> drop
                        "구멍가게 (2024 ver.)",       # mixed Hangul + ASCII -> drop
                        "Hi",                         # too short -> drop
                        "The Hole is Open",           # keep #1
                        "Glory Hole",                 # keep #2
                        "Third Alias Ignored",        # beyond cap of 2 -> drop
                    ],
                }],
            }),
        ]
        aliases = title_aliases.extract("Tienda del Placer", answers)
        self.assertEqual(aliases, ["The Hole is Open", "Glory Hole"])

    def test_extract_ignores_unrelated_partial_hits(self):
        answers = [
            ("zonatmo", {
                "results": [{
                    "id": "other",
                    "title": "Placer de Cocinar",
                    "altTitles": ["Cooking Pleasure"],
                }],
            }),
        ]
        self.assertEqual(title_aliases.extract("Tienda del Placer", answers), [])

    def test_resolve_persists_and_reuses_cache_when_source_is_empty(self):
        answers = [
            ("zonatmo", {
                "results": [{
                    "id": "tienda-del-placer",
                    "title": "Tienda del Placer",
                    "altTitles": ["Glory Hole"],
                }],
            }),
        ]
        first = title_aliases.resolve("Tienda del Placer", answers)
        self.assertEqual(first, ["Glory Hole"])

        # Clear in-memory cache and simulate zonatmo returning nothing: disk cache answers.
        title_aliases.clear_memory_cache()
        second = title_aliases.resolve("Tienda del Placer", [("zonatmo", {"results": []})])
        self.assertEqual(second, ["Glory Hole"])

        cache_file = os.path.join(self._tmp.name, "kisaru", "title_aliases.json")
        self.assertTrue(os.path.isfile(cache_file))

    def test_resolve_ignores_expired_and_corrupt_cache(self):
        cache_dir = os.path.join(self._tmp.name, "kisaru")
        os.makedirs(cache_dir, exist_ok=True)
        cache_file = os.path.join(cache_dir, "title_aliases.json")

        # Expired entry
        with open(cache_file, "w", encoding="utf-8") as fh:
            json.dump({"tienda del placer": {"aliases": ["Old"], "ts": time.time() - 9999999}}, fh)
        self.assertEqual(title_aliases.resolve("Tienda del Placer", []), [])

        # Corrupt JSON
        title_aliases.clear_memory_cache()
        with open(cache_file, "w", encoding="utf-8") as fh:
            fh.write("{not valid json")
        self.assertEqual(title_aliases.resolve("Tienda del Placer", []), [])

        # Valid JSON with non-numeric ts (null / string) must not crash read or write
        title_aliases.clear_memory_cache()
        with open(cache_file, "w", encoding="utf-8") as fh:
            json.dump({
                "tienda del placer": {"aliases": ["Glory Hole"], "ts": None},
                "other": {"aliases": ["Bad Ts"], "ts": "not-a-number"},
            }, fh)
        self.assertEqual(title_aliases.resolve("Tienda del Placer", []), [])
        # Writing a new valid entry prunes malformed ts entries cleanly without raising
        answers = [("zonatmo", {"results": [{"title": "Tienda del Placer", "altTitles": ["Glory Hole"]}]})]
        self.assertEqual(title_aliases.resolve("Tienda del Placer", answers), ["Glory Hole"])


if __name__ == "__main__":
    unittest.main()
