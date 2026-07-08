# apps/knowledgebase/tests_identity.py
#
# Pure-Python tests for source identity/normalization. No DB — runs under
# `manage.py test apps.knowledgebase.tests_identity` or standalone:
#     python apps/knowledgebase/tests_identity.py
import unittest

from apps.knowledgebase.identity import (
    canonical_host,
    normalize_url,
    website_key,
    document_key,
    text_key,
    content_key_for,
)


class CanonicalHostTests(unittest.TestCase):
    def test_strips_www_prefix_only(self):
        self.assertEqual(canonical_host("www.example.com"), "example.com")
        self.assertEqual(canonical_host("WWW.Example.COM"), "example.com")

    def test_does_not_mangle_w_hosts(self):
        # The old lstrip("www.") bug turned these into "eb..."/"3.org".
        self.assertEqual(canonical_host("web.example.com"), "web.example.com")
        self.assertEqual(canonical_host("w3.org"), "w3.org")
        self.assertEqual(canonical_host("www.w3.org"), "w3.org")

    def test_trailing_dot(self):
        self.assertEqual(canonical_host("example.com."), "example.com")


class NormalizeUrlTests(unittest.TestCase):
    def test_scheme_www_slash_collapse_to_same(self):
        variants = [
            "http://www.example.com",
            "https://example.com",
            "https://example.com/",
            "https://www.example.com/",
            "example.com",
            "EXAMPLE.com/",
            "https://example.com:443/",
        ]
        keys = {normalize_url(v) for v in variants}
        self.assertEqual(len(keys), 1, keys)

    def test_path_is_significant(self):
        self.assertNotEqual(
            normalize_url("https://example.com/docs"),
            normalize_url("https://example.com/blog"),
        )

    def test_trailing_slash_on_path(self):
        self.assertEqual(
            normalize_url("https://example.com/docs/"),
            normalize_url("http://www.example.com/docs"),
        )

    def test_fragment_dropped_query_kept(self):
        self.assertEqual(
            normalize_url("https://example.com/a#frag"),
            normalize_url("https://example.com/a"),
        )
        self.assertNotEqual(
            normalize_url("https://example.com/a?x=1"),
            normalize_url("https://example.com/a"),
        )

    def test_nondefault_port_kept(self):
        self.assertNotEqual(
            normalize_url("https://example.com:8080"),
            normalize_url("https://example.com"),
        )

    def test_empty(self):
        self.assertEqual(normalize_url(""), "")
        self.assertEqual(normalize_url(None), "")


class KeyTests(unittest.TestCase):
    def test_website_key_matches_across_variants(self):
        self.assertEqual(
            website_key("http://www.example.com/"),
            website_key("https://example.com"),
        )

    def test_namespaced_and_bounded(self):
        wk = website_key("https://example.com")
        self.assertTrue(wk.startswith("web:"))
        self.assertLessEqual(len(wk), 100)
        self.assertEqual(document_key("a" * 64), "doc:" + "a" * 64)
        self.assertEqual(text_key("B" * 64), "txt:" + "b" * 64)

    def test_cross_type_never_collide(self):
        # Same 64-hex under different namespaces must differ.
        h = "a" * 64
        self.assertNotEqual(document_key(h), text_key(h))

    def test_dispatch(self):
        self.assertEqual(
            content_key_for("website", url="https://example.com"),
            website_key("https://example.com"),
        )
        self.assertEqual(content_key_for("document", file_hash="f" * 64), "doc:" + "f" * 64)
        self.assertEqual(content_key_for("text", content_hash="c" * 64), "txt:" + "c" * 64)
        self.assertIsNone(content_key_for("website", url=""))
        self.assertIsNone(content_key_for("bogus"))


if __name__ == "__main__":
    unittest.main()
