"""Reddit RSS feeds backed by redditapis.com.

Endpoints:
    GET /r/<subreddit>/<sort>.xml   subreddit posts
    GET /u/<username>/<sort>.xml    a user's submitted posts
    sort: new | hot | top | rising | controversial | best
    optional query params: ?t=hour|day|week|month|year|all  ?limit=1..100

Auth: set REDDITAPIS_API_KEY in the environment (REDDITAPIS_KEY also accepted).
Key dashboard: https://www.redditapis.com/dashboard/api-keys

Run: python app.py [port]   (default port 8000)

Items carry the full post body — every gallery image plus Markdown-rendered selftext,
as safe HTML — in <content:encoded>, with a short teaser in <description>.
"""

import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.etree import ElementTree as ET

from markdown_it import MarkdownIt

API_BASE = "https://api.redditapis.com"
USER_AGENT = "reddit-rss/1.0"
SORTS = ("new", "hot", "top", "rising", "controversial", "best")
TIMEFRAMES = ("hour", "day", "week", "month", "year", "all")
DEFAULT_LIMIT = 25
MAX_LIMIT = 100
# shortcut: in-process memory cache only; switch to Redis/disk cache if you run multiple instances.
CACHE_TTL = 300  # seconds

_cache: dict[str, tuple[float, list]] = {}

# Feed-builder UI served at "/". Keep the "cached for 5 minutes" hint in sync with CACHE_TTL.
PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Reddit RSS \u2014 feed builder</title>
<style>
  body { font-family: system-ui, sans-serif; max-width: 640px; margin: 2rem auto; padding: 0 1rem; color: #1a1a1a; }
  h1 { font-size: 1.4rem; }
  label { display: block; margin: .8rem 0 .2rem; font-weight: 600; }
  input, select { width: 100%; padding: .45rem; font-size: 1rem; box-sizing: border-box; }
  .row { display: flex; gap: .8rem; }
  .row > div { flex: 1; }
  button { margin-top: 1rem; padding: .5rem 1rem; font-size: 1rem; cursor: pointer; }
  #out { margin-top: 1.2rem; display: none; }
  #url { font-family: monospace; }
  .hint { color: #666; font-size: .85rem; }
  a { color: #0b62c4; }
</style>
</head>
<body>
<h1>Reddit RSS feed builder</h1>
<p class="hint">Pick what to follow and you get a link to paste into any RSS reader.
Powered by redditapis.com ($0.0015 per fetch, first 1,000 reads/month free);
results are cached for 5 minutes.</p>
<form id="f" onsubmit="return build(event)">
  <label for="kind">Feed type</label>
  <select id="kind">
    <option value="r">Subreddit (r\u2026)</option>
    <option value="u">User\u2019s posts (u\u2026)</option>
  </select>
  <label for="name">Name</label>
  <input id="name" placeholder="python" pattern="[A-Za-z0-9_]{1,30}" required>
  <div class="row">
    <div>
      <label for="sort">Sort</label>
      <select id="sort">
        <option>new</option><option>hot</option><option selected>top</option>
        <option>rising</option><option>controversial</option><option>best</option>
      </select>
    </div>
    <div>
      <label for="t">Timeframe <span class="hint">(top / controversial)</span></label>
      <select id="t">
        <option value="">\u2014</option><option>hour</option><option>day</option>
        <option selected>week</option><option>month</option><option>year</option><option>all</option>
      </select>
    </div>
    <div>
      <label for="limit">Limit</label>
      <input id="limit" type="number" min="1" max="100" value="25">
    </div>
  </div>
  <button type="submit">Create feed link</button>
</form>
<div id="out">
  <label for="url">Your feed link</label>
  <input id="url" readonly>
  <button onclick="copyUrl()">Copy</button>
  <p><a id="open" href="#" target="_blank">Open / test the feed \u2192</a></p>
</div>
<script>
function build(ev) {
  ev.preventDefault();
  var kind = document.getElementById('kind').value;
  var name = document.getElementById('name').value.trim().replace(/^\\/?(r|u)\\//, '');
  var sort = document.getElementById('sort').value;
  var t = document.getElementById('t').value;
  var limit = document.getElementById('limit').value;
  var base = location.pathname.slice(0, -1);  // served as a directory index (trailing slash); keep any reverse-proxy subpath
  var url = location.origin + base + '/' + kind + '/' + encodeURIComponent(name) + '/' + sort + '.xml';
  var q = [];
  if (t) q.push('t=' + t);
  if (limit && limit != 25) q.push('limit=' + limit);
  if (q.length) url += '?' + q.join('&');
  document.getElementById('url').value = url;
  document.getElementById('open').href = url;
  document.getElementById('out').style.display = 'block';
  return false;
}
function copyUrl() {
  var u = document.getElementById('url');
  u.select();
  if (navigator.clipboard) navigator.clipboard.writeText(u.value);
  else document.execCommand('copy');
}
</script>
</body>
</html>
"""


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def parse_route(path: str) -> tuple[str, str, str]:
    """Return (kind, name, sort); kind is 'subreddit' or 'user'. Raises ValueError."""
    m = re.fullmatch(r"/([ru])/([^/]+)/([^/]+)\.xml", path)
    if not m:
        raise ValueError("not a feed URL; try /r/python/new.xml or /u/spez/top.xml")
    kind, name, sort = m.group(1), m.group(2), m.group(3)
    if not re.fullmatch(r"[A-Za-z0-9_]{1,30}", name):
        raise ValueError(f"invalid {'subreddit' if kind == 'r' else 'username'}: {name!r}")
    if sort not in SORTS:
        raise ValueError(f"invalid sort {sort!r}; use one of: {', '.join(SORTS)}")
    return ("subreddit" if kind == "r" else "user"), name, sort


def parse_query(qs: str) -> tuple[int, str | None]:
    """Return (limit, t). Raises ValueError on bad input."""
    q = urllib.parse.parse_qs(qs)
    try:
        limit = max(1, min(MAX_LIMIT, int(q.get("limit", [DEFAULT_LIMIT])[0])))
    except ValueError:
        raise ValueError("limit must be a number between 1 and 100")
    t = q.get("t", [None])[0]
    if t is not None and t not in TIMEFRAMES:
        raise ValueError(f"invalid t {t!r}; use one of: {', '.join(TIMEFRAMES)}")
    return limit, t


def fetch_posts(kind: str, name: str, sort: str, limit: int, t: str | None) -> list[dict]:
    """Fetch one page of posts from redditapis.com. Uses a TTL cache to avoid repeat billing."""
    key = os.environ.get("REDDITAPIS_API_KEY") or os.environ.get("REDDITAPIS_KEY")
    if not key:
        raise ApiError(503, "REDDITAPIS_API_KEY is not set. "
                            "Create a key at https://www.redditapis.com/dashboard/api-keys")

    query = {"sort": sort, "limit": limit}
    if t:
        query["t"] = t
    if kind == "subreddit":
        path = "/api/reddit/posts"
        query["subreddit"] = name
    else:
        path = f"/api/reddit/user/{urllib.parse.quote(name, safe='')}/submitted"
    url = f"{API_BASE}{path}?{urllib.parse.urlencode(query)}"

    now = time.time()
    cached = _cache.get(url)
    if cached and cached[0] > now:
        return cached[1]

    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {key}",
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    })
    try:
        # user-history endpoints measure 15-22s upstream; keep headroom
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = note = ""
        try:
            body = json.loads(err.read().decode("utf-8"))
            detail = body.get("code") or body.get("error") or ""
            note = body.get("message") or ""
        except Exception:
            pass
        status = err.code if err.code < 500 else 502
        msg = f"redditapis returned {err.code}" + (f" ({detail})" if detail else "")
        if note:
            msg += f": {note}"
        raise ApiError(status, msg)
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        raise ApiError(502, f"could not reach redditapis: {err}")

    posts = data.get("posts") or []
    _cache[url] = (now + CACHE_TTL, posts)
    return posts


# redditapis returns post selftext as Markdown. The "default" preset escapes all raw HTML
# and refuses javascript:/data:/vbscript: link targets, so rendered output is safe to embed.
_markdown = MarkdownIt("default")

# RSS content-module namespace for <content:encoded>.
CONTENT_NS = "http://purl.org/rss/1.0/modules/content/"
ET.register_namespace("content", CONTENT_NS)

# How much of the rendered body goes into the short <description> teaser.
DESCRIPTION_PREVIEW_CHARS = 200


def render_body(text: str) -> str:
    """Render a post's Markdown selftext to safe HTML (empty string if blank)."""
    if not text or not text.strip():
        return ""
    return _markdown.render(text).strip()


def text_preview(body_html: str, limit: int = DESCRIPTION_PREVIEW_CHARS) -> str:
    """Plain-text teaser for <description>: drop the renderer's tags, collapse whitespace, truncate.

    Entities are left escaped so the teaser stays safe when readers render <description> as HTML.
    """
    text = re.sub(r"<[^>]+>", " ", body_html)
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[:limit].rstrip() + "\u2026"
    return text


IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp")


def post_images(post: dict) -> list[str]:
    """Every inline image URL for a post, in order. Galleries carry all of their images."""
    gallery = post.get("gallery_images") or []
    if gallery and isinstance(gallery[0], dict):
        urls = [u for u in (img.get("url") or img.get("preview_url")
                            for img in gallery if isinstance(img, dict)) if u]
        if urls:
            return urls
    url = post.get("url") or ""
    if url.split("?")[0].lower().endswith(IMAGE_EXTS) or "i.redd.it" in url or "preview.redd.it" in url:
        return [url]
    return []


def build_feed(title: str, link: str, description: str, posts: list[dict]) -> str:
    """Render an RSS 2.0 document. ElementTree handles XML escaping."""
    rss = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(rss, "channel")

    def add(parent, tag, text=None, **attrs):
        el = ET.SubElement(parent, tag, attrs)
        if text is not None:
            el.text = text

    add(channel, "title", title)
    add(channel, "link", link)
    add(channel, "description", description)
    add(channel, "language", "en-us")
    if posts:
        newest = max(int(p.get("created_utc") or 0) for p in posts)
        add(channel, "lastBuildDate", formatdate(newest, usegmt=True))

    for post in posts:
        item = ET.SubElement(channel, "item")
        add(item, "title", post.get("title") or "(untitled)")
        url = post.get("url") or ""
        add(item, "link", url)
        add(item, "guid", url, isPermaLink="true")
        add(item, "author", post.get("author") or "[deleted]")

        text = (post.get("text") or "").strip()
        body_html = render_body(text)
        img_html = "<br/>".join(f'<img src="{html.escape(u, quote=True)}" />' for u in post_images(post))

        # <content:encoded>: the full post body — every image, then Markdown rendered to safe HTML.
        # readers render this as HTML; ET escapes it for XML on the way out.
        content = img_html + body_html
        if not content and post.get("link_url"):
            href = html.escape(post["link_url"], quote=True)
            content = f'<p>Link: <a href="{href}">{href}</a></p>'
        if content:
            add(item, f"{{{CONTENT_NS}}}encoded", content)

        # <description>: short teaser — the images plus a plain-text preview of the body.
        preview = text_preview(body_html)
        if not preview and not text and post.get("link_url"):
            preview = f"Link: {post['link_url']}"
        teaser = [p for p in (img_html, preview) if p]
        add(item, "description", "<br/><br/>".join(teaser))

        created = post.get("created_utc")
        if created:
            add(item, "pubDate", formatdate(int(created), usegmt=True))
        if post.get("subreddit"):
            add(item, "category", post["subreddit"])

    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(rss, encoding="unicode")


class FeedHandler(BaseHTTPRequestHandler):
    server_version = "RedditRSS/1.0"

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/":
            self._send(200, "text/html; charset=utf-8", PAGE)
            return
        try:
            kind, name, sort = parse_route(parsed.path)
            limit, t = parse_query(parsed.query)
            posts = fetch_posts(kind, name, sort, limit, t)
            if kind == "subreddit":
                title, link = f"r/{name} \u2014 {sort}", f"https://www.reddit.com/r/{name}/{sort}"
                description = f"{sort} posts from r/{name}"
            else:
                title, link = f"u/{name} \u2014 submitted posts", f"https://www.reddit.com/user/{name}"
                description = f"{name}'s submitted posts ({sort})"
            body = build_feed(title, link, description, posts)
            self._send(200, "application/rss+xml; charset=utf-8", body)
        except ApiError as err:
            self._send(err.status, "text/plain; charset=utf-8", err.message + "\n")
        except ValueError as err:
            self._send(400, "text/plain; charset=utf-8", f"{err}\n")

    def _send(self, status: int, content_type: str, body: str):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", f"max-age={CACHE_TTL}")
        self.end_headers()
        self.wfile.write(data)


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "127.0.0.1")
    if not (os.environ.get("REDDITAPIS_API_KEY") or os.environ.get("REDDITAPIS_KEY")):
        print("warning: REDDITAPIS_API_KEY is not set; feeds will fail until you set it", file=sys.stderr)
    server = ThreadingHTTPServer((host, port), FeedHandler)
    print(f"Reddit RSS feeds on http://{host}:{port}  (e.g. /r/python/new.xml)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
