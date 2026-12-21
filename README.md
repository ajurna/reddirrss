# reddirrss

RSS feeds for Reddit, powered by [redditapis.com](https://www.redditapis.com) (pay-per-call Reddit API — no OAuth, no API app review). Python 3.15; each post's Markdown is rendered with [markdown-it-py](https://markdown-it-py.readthedocs.io/).

## Feed builder UI

Open `http://localhost:8000/` — pick subreddit or user, sort, timeframe and limit, and it builds the feed link for you (copy button + open-to-test link).

## Endpoints

| Feed | URL |
|---|---|
| Subreddit | `http://localhost:8000/r/<subreddit>/<sort>.xml` |
| User's posts | `http://localhost:8000/u/<username>/<sort>.xml` |

- `sort`: `new` (default) · `hot` · `top` · `rising` · `controversial` · `best`
- Optional query params: `?t=hour|day|week|month|year|all` (for `top`/`controversial`), `?limit=1..100` (default 25)

Examples: `/r/python/new.xml`, `/r/programming/top.xml?t=week&limit=50`, `/u/spez/top.xml`

## Setup

1. Get an API key: https://www.redditapis.com/dashboard/api-keys
2. Set it in the environment:

   ```
   # PowerShell
   $env:REDDITAPIS_API_KEY = "your-key"
   # cmd
   set REDDITAPIS_API_KEY=your-key
   ```

3. Run:

   ```
   uv sync          # creates .venv (Python 3.15)
   uv run python app.py [port]   # default port 8000
   ```

Tests (offline, no key needed): `uv run python test_app.py`

## Docker

With compose — copy `.env.example` to `.env`, paste your key, and optionally set `PORT` there (default `8000`). `.env` is gitignored:

```
docker compose up -d --build   # serves on http://localhost:8000 (or your PORT)
docker compose down
```

Or plain docker:

```
docker build -t reddirrss .
docker run -d -p 8000:8000 -e REDDITAPIS_API_KEY=*** reddirrss
```

`.env` format: see `.env.example` — `REDDITAPIS_API_KEY=***` plus an optional `PORT=`.

## Notes

- **Images**: items embed the post's images as `<img>` tags — a gallery post contributes every one of its images, otherwise a direct `i.redd.it`/image-file link. They appear in both `<description>` and `<content:encoded>`, so most readers show them inline.
- **Post body**: the full selftext — Markdown rendered to safe HTML — lives in `<content:encoded>`; `<description>` carries a short teaser. Raw HTML and `javascript:`/`data:` links in a post are escaped or left inert, so a malicious post can't script your reader.
- **Cost**: each fetch is $0.0015 (first 1,000 reads/month are free). Responses are cached in memory for 5 minutes, so one feed costs at most ~12 calls/hour no matter how many readers poll it. Restarting the server clears the cache.
- Point your RSS reader at any feed URL; it re-fetches on the reader's schedule.
- Bad input returns 400, unknown subreddit/user returns 404 from redditapis, missing key returns 503 with instructions.
