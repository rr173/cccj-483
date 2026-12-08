"""Unit tests for powder composition math and idempotency hashing."""
import unittest

from flocklab import powder as pw
from flocklab.web import ApiError


class CompositionTests(unittest.TestCase):
    def test_split_is_proportional_and_conserves_weight(self):
        sources = {"RB-1": 300, "RB-2": 100}
        taken, remaining = pw.split_sources(sources, 80)
        self.assertEqual(pw.total_weight(taken), 80)
        self.assertEqual(pw.total_weight(remaining), 320)
        self.assertEqual(taken, {"RB-1": 60, "RB-2": 20})
        self.assertEqual(remaining, {"RB-1": 240, "RB-2": 80})

    def test_split_with_awkward_ratio_uses_largest_remainder(self):
        sources = {"RB-1": 1, "RB-2": 1, "RB-3": 1}
        taken, remaining = pw.split_sources(sources, 2)
        self.assertEqual(pw.total_weight(taken), 2)
        self.assertEqual(pw.total_weight(remaining), 1)
        self.assertEqual(pw.total_weight({**taken, **remaining}), 3)

    def test_split_full_and_zero_remainder(self):
        sources = {"RB-1": 50}
        taken, remaining = pw.split_sources(sources, 50)
        self.assertEqual(taken, {"RB-1": 50})
        self.assertEqual(remaining, {})

    def test_split_more_than_available_rejected(self):
        with self.assertRaises(ApiError) as ctx:
            pw.split_sources({"RB-1": 10}, 11)
        self.assertEqual(ctx.exception.code, "INSUFFICIENT_POWDER")

    def test_merge_accumulates_sources(self):
        merged = pw.merge_sources({"RB-1": 10, "RB-2": 5}, {"RB-2": 7, "RB-3": 3})
        self.assertEqual(merged, {"RB-1": 10, "RB-2": 12, "RB-3": 3})

    def test_positive_int_validation(self):
        for bad in (0, -3, 1.5, True, "10", None):
            with self.assertRaises(ApiError):
                pw.positive_int(bad, "weight")
        self.assertEqual(pw.positive_int(7, "weight"), 7)

    def test_contains_helpers(self):
        sources = {"RB-1": 10, "RB-2": 0}
        self.assertTrue(pw.contains_batch(sources, "RB-1"))
        self.assertFalse(pw.contains_batch(sources, "RB-2"))
        self.assertEqual(pw.contains_any(sources, {"RB-2", "RB-9"}), [])
        self.assertEqual(pw.contains_any(sources, {"RB-1", "RB-9"}), ["RB-1"])

    def test_content_hash_stable_and_sensitive(self):
        body = {"b": 2, "a": 1}
        h1 = pw.content_hash("POST /x", body)
        h2 = pw.content_hash("POST /x", {"a": 1, "b": 2})
        self.assertEqual(h1, h2)  # key order independent
        self.assertNotEqual(h1, pw.content_hash("POST /x", {"a": 1, "b": 3}))
        self.assertNotEqual(h1, pw.content_hash("POST /y", body))

    def test_normalize_sources_rejects_bad_values(self):
        with self.assertRaises(ApiError):
            pw.normalize_sources({"RB-1": 0})
        with self.assertRaises(ApiError):
            pw.normalize_sources({"": 5})
        self.assertEqual(pw.normalize_sources(None), {})
        self.assertEqual(pw.normalize_sources({"B": 3, "A": 1}), {"A": 1, "B": 3})


if __name__ == "__main__":
    unittest.main()
