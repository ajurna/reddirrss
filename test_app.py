"""Offline tests for app.py — no network, no real API key."""

import json
import os
import threading
import unittest
import urllib.error
import urllib.request
from email.utils import parsedate_to_datetime
from unittest import mock
from xml.etree import ElementTree as ET

import app

SAMPLE_POST = {
    "id": "1tkez6e",
    "name": "t3_1tkez6e",
    "title": "Hello & <world>",
    "author": "user123",
    "permalink": "/r/ClaudeCode/comments/1tkez6e/x",
    "url": "https://reddit.com/r/ClaudeCode/comments/1tkez6e/x",
    "link_url": None,
    "text": "Some <b>body</b> & more",
    "subreddit": "ClaudeCode",
    "upvotes": 42,
    "comments": 12,
    "created_utc": 1779445765,
    "created": "2026-05-22T10:29:25.000Z",
}

LINK_POST = dict(SAMPLE_POST, id="abc123", text="", link_url="https://example.com/post")

IMAGE_POST = dict(SAMPLE_POST, id="img1", is_gallery=True,
                  gallery_images=[{"id": "abc", "url": "https://i.redd.it/abc.jpg",
                                   "preview_url": "https://cf.preview.redd.it/abc.jpg?width=640"}])

MARKDOWN_POST = dict(SAMPLE_POST, id="md1",
                     text="Check out **this** and [a link](https://example.com).")


class RouteTests(unittest.TestCase):
    def test_valid_routes(self):
        self.assertEqual(app.parse_route("/r/python/new.xml"), ("subreddit", "python", "new"))
        self.assertEqual(app.parse_route("/u/spez/top.xml"), ("user", "spez", "top"))

    def test_bad_sort(self):
        with self.assertRaises(ValueError):
            app.parse_route("/r/python/bogus.xml")

    def test_not_a_feed_url(self):
        for path in ("/", "/r/python/new.json", "/r/python", "/r/a/b/c.xml", "/x/python/new.xml"):
            with self.assertRaises(ValueError, msg=path):
                app.parse_route(path)

    def test_name_injection_rejected(self):
        for name in ("..", "a%2Fb", "has space", "a" * 31):
            with self.assertRaises(ValueError, msg=name):
                app.parse_route(f"/r/{name}/new.xml")


class QueryTests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(app.parse_query(""), (25, None))

    def test_limit_clamped(self):
        self.assertEqual(app.parse_query("limit=500"), (100, None))
        self.assertEqual(app.parse_query("limit=0"), (1, None))

    def test_bad_values(self):
        with self.assertRaises(ValueError):
            app.parse_query("limit=abc")
        with self.assertRaises(ValueError):
            app.parse_query("t=decade")

    def test_valid_timeframe(self):
        self.assertEqual(app.parse_query("t=week&limit=10"), (10, "week"))


class FeedTests(unittest.TestCase):
    def test_feed_xml_shape(self):
        xml = app.build_feed("t", "https://x", "d", [SAMPLE_POST, LINK_POST])
        root = ET.fromstring(xml)
        self.assertEqual(root.tag, "rss")
        self.assertEqual(root.get("version"), "2.0")
        items = root.findall("./channel/item")
        self.assertEqual(len(items), 2)

        first, second = items
        self.assertEqual(first.findtext("title"), "Hello & <world>")
        self.assertEqual(first.findtext("link"), SAMPLE_POST["url"])
        self.assertEqual(first.findtext("author"), "user123")
        self.assertEqual(first.findtext("category"), "ClaudeCode")
        # the full body lives in <content:encoded>, Markdown rendered and HTML-escaped
        encoded = first.findtext(f"{{{app.CONTENT_NS}}}encoded")
        self.assertIn("Some &lt;b&gt;body&lt;/b&gt; &amp; more", encoded)
        # <description> is a short teaser, not the full body
        self.assertIn("Some", first.findtext("description"))
        # pubDate must be valid RFC 822
        self.assertIsNotNone(parsedate_to_datetime(first.findtext("pubDate")))
        # link post with no text falls back to its link_url
        self.assertEqual(second.findtext("description"), "Link: https://example.com/post")
        self.assertIn("example.com/post", second.findtext(f"{{{app.CONTENT_NS}}}encoded"))

    def test_empty_feed(self):
        root = ET.fromstring(app.build_feed("t", "https://x", "d", []))
        self.assertEqual(root.findall("./channel/item"), [])

    def test_post_images_selection(self):
        self.assertEqual(app.post_images(IMAGE_POST), ["https://i.redd.it/abc.jpg"])  # gallery: full-size url wins
        self.assertEqual(app.post_images(dict(SAMPLE_POST, url="https://i.redd.it/xyz.png")),
                         ["https://i.redd.it/xyz.png"])
        self.assertEqual(app.post_images(dict(SAMPLE_POST, url="https://example.com/photo.JPG?v=2")),
                         ["https://example.com/photo.JPG?v=2"])  # extension is case-insensitive, query ignored
        self.assertEqual(app.post_images(SAMPLE_POST), [])  # text post, no image
        self.assertEqual(app.post_images(dict(SAMPLE_POST, gallery_images=[])), [])

    def test_image_post_embeds_img_tag(self):
        desc = ET.fromstring(app.build_feed("t", "https://x", "d", [IMAGE_POST])).findtext("./channel/item/description")
        self.assertTrue(desc.startswith('<img src="https://i.redd.it/abc.jpg" />'), desc)
        self.assertIn("Some &lt;b&gt;body&lt;/b&gt; &amp; more", desc)  # escaped text teaser follows the image

    def test_gallery_renders_every_image(self):
        post = dict(SAMPLE_POST, id="gal1", text="", link_url="https://www.reddit.com/gallery/gal1",
                    is_gallery=True, gallery_images=[
                        {"url": "https://i.redd.it/one.jpg"},
                        {"url": "https://i.redd.it/two.jpg"},
                        {"preview_url": "https://preview.redd.it/three.jpg"},  # no url -> preview fallback
                    ])
        encoded = ET.fromstring(app.build_feed("t", "https://x", "d", [post])).findtext(
            f"./channel/item/{{{app.CONTENT_NS}}}encoded")
        self.assertEqual(encoded.count("<img "), 3)
        # every image is present, in order, stacked with <br/> between them
        self.assertIn('<img src="https://i.redd.it/one.jpg" /><br/>'
                      '<img src="https://i.redd.it/two.jpg" /><br/>'
                      '<img src="https://preview.redd.it/three.jpg" />', encoded)

    def test_content_encoded_renders_markdown(self):
        root = ET.fromstring(app.build_feed("t", "https://x", "d", [MARKDOWN_POST]))
        encoded = root.findtext(f"./channel/item/{{{app.CONTENT_NS}}}encoded")
        self.assertIn("<strong>this</strong>", encoded)
        self.assertIn('<a href="https://example.com">a link</a>', encoded)

    def test_raw_html_and_dangerous_links_are_inert(self):
        post = dict(SAMPLE_POST, text='<script>alert(1)</script> [x](javascript:alert(2))')
        root = ET.fromstring(app.build_feed("t", "https://x", "d", [post]))
        encoded = root.findtext(f"./channel/item/{{{app.CONTENT_NS}}}encoded")
        self.assertNotIn("<script>", encoded)          # raw HTML is escaped, never emitted as a tag
        self.assertIn("&lt;script&gt;", encoded)
        self.assertNotIn('href="javascript:', encoded)  # dangerous scheme never becomes a link

    def test_description_is_short_teaser(self):
        post = dict(SAMPLE_POST, text=("word " * 100).strip())
        desc = ET.fromstring(app.build_feed("t", "https://x", "d", [post])).findtext("./channel/item/description")
        self.assertTrue(desc.endswith("\u2026"), desc)  # truncated
        self.assertLess(len(desc), app.DESCRIPTION_PREVIEW_CHARS + 10)


class FetchTests(unittest.TestCase):
    def setUp(self):
        app._cache.clear()
        self.env = mock.patch.dict(os.environ, {"REDDITAPIS_API_KEY": "test-key"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(app._cache.clear)

    def test_second_call_served_from_cache(self):
        body = json.dumps({"posts": [SAMPLE_POST], "after": None}).encode()
        with mock.patch.object(app.urllib.request, "urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = body
            app.fetch_posts("subreddit", "python", "new", 25, None)
            app.fetch_posts("subreddit", "python", "new", 25, None)
            self.assertEqual(urlopen.call_count, 1)

    def test_user_route_hits_submitted_endpoint(self):
        body = json.dumps({"posts": [], "after": None}).encode()
        with mock.patch.object(app.urllib.request, "urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = body
            app.fetch_posts("user", "spez", "top", 10, "week")
            req = urlopen.call_args[0][0]
            self.assertIn("/api/reddit/user/spez/submitted", req.full_url)
            self.assertIn("sort=top", req.full_url)
            self.assertIn("t=week", req.full_url)
            self.assertEqual(req.get_header("Authorization"), "Bearer test-key")

    def test_missing_key_is_503(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(app.ApiError) as ctx:
                app.fetch_posts("subreddit", "python", "new", 25, None)
            self.assertEqual(ctx.exception.status, 503)

    def test_http_error_maps_to_status(self):
        err = app.urllib.error.HTTPError("https://x", 404, "Not Found", {}, None)
        err.read = lambda: json.dumps({"code": "SUBREDDIT_NOT_FOUND", "message": "no such sub"}).encode()
        with mock.patch.object(app.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(app.ApiError) as ctx:
                app.fetch_posts("subreddit", "nosuchsub", "new", 25, None)
            self.assertEqual(ctx.exception.status, 404)
            self.assertIn("SUBREDDIT_NOT_FOUND", ctx.exception.message)
            self.assertIn("no such sub", ctx.exception.message)  # upstream explanation is surfaced


class HttpTests(unittest.TestCase):
    """End-to-end against a real (local, ephemeral-port) server."""

    @classmethod
    def setUpClass(cls):
        class Quiet(app.FeedHandler):
            def log_message(self, *args):
                pass

        cls.server = app.ThreadingHTTPServer(("127.0.0.1", 0), Quiet)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def get(self, path):
        url = f"http://127.0.0.1:{self.port}{path}"
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def test_index_serves_builder_page(self):
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("<form", body)
        self.assertIn("feed builder", body)

    def test_bad_sort_is_400(self):
        status, body = self.get("/r/python/bogus.xml")
        self.assertEqual(status, 400)
        self.assertIn("invalid sort", body)

    def test_missing_key_is_503(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            status, body = self.get("/r/python/new.xml")
            self.assertEqual(status, 503)
            self.assertIn("REDDITAPIS_API_KEY", body)


if __name__ == "__main__":
    unittest.main()
