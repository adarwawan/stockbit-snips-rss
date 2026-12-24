# stockbit-snips-rss

Zero-dependency Python 3 (stdlib only, Python 3.9+) RSS 2.0 feed generator and optional HTTP server for [Stockbit Snips](https://snips.stockbit.com), with **multi-collection merging** and **stock ticker/tag filtering**.

## Why this exists

Stockbit Snips runs on Squarespace, which does expose hidden native feeds at `https://snips.stockbit.com/<collection>?format=rss`, including:

- `snips-terbaru` (daily market news)
- `stockbit-research`
- `unboxing`
- `unboxing-ipo`
- `ai-reports-stockbit`
- `investasi`, `edukasi`, `event`, `fitur-stockbit`

However, Squarespace's native `?format=rss` has several quirks:
- Strips emojis from titles (leaving leading spaces).
- Serves a stale `<lastBuildDate>` even when new articles are published.
- Omits cover image thumbnails (`<enclosure>` / `<media:content>`) and `<category>` tags.
- Only covers one collection per feed URL.
- Stockbit stopped adding ticker tags to `snips-terbaru` after November 2025, so `?tag=BBRI` alone misses recent daily Snips posts.
- Squarespace's `?tag=` filter is case-sensitive (`?tag=BBRI` ≠ `?tag=bbri`).

`generate_rss.py` fetches Squarespace's `?format=json` endpoint instead and outputs a clean, valid RSS 2.0 feed.

## Quick start

```bash
# Default: snips-terbaru (latest 20 items)
python3 generate_rss.py --output stockbit-snips.xml

# Combine multiple collections
python3 generate_rss.py \
  --collections snips-terbaru,stockbit-research,unboxing,unboxing-ipo,ai-reports-stockbit \
  --limit 20 \
  --output stockbit-snips.xml
```

## Filter by stock tickers or tags

### `--tickers` (recommended for your portfolio)

Queries Squarespace's native `?tag=TICKER` for historical tagged articles (`stockbit-research`, `unboxing`, `unboxing-ipo`, `ai-reports-stockbit`) **and** scans the latest `--scan-limit` (default `40`) posts per collection for ticker tags (case-insensitive), title mentions, `$TICKER`, and `stockbit.com/symbol/TICKER` links — so recent `snips-terbaru` posts are caught too:

```bash
python3 generate_rss.py \
  --collections snips-terbaru,stockbit-research,unboxing,unboxing-ipo,ai-reports-stockbit \
  --tickers BBRI,BBCA,BMRI \
  --scan-limit 40 \
  --output portfolio.xml
```

### `--tags` (strict Squarespace tag filter, case-sensitive)

```bash
python3 generate_rss.py \
  --collections stockbit-research,unboxing,ai-reports-stockbit \
  --tags BBRI,BBCA \
  --output tagged.xml
```

*(You can also combine `--tags` and `--tickers` together.)*

## VPS setup

### Option A: Docker + Tailscale (recommended — zero public exposure)

Runs only the RSS container bound to `127.0.0.1:7862` — no open ports, no domain, no public internet exposure — while still giving RSS readers on your devices valid HTTPS inside your tailnet.

```bash
cp .env.example .env
# Edit .env, e.g. TICKERS=BBRI,BBCA,BMRI
docker compose up -d --build
tailscale serve --bg 7862
```

Verify it's healthy:
```bash
curl http://127.0.0.1:7862/health
tailscale serve status
```

The container writes `./data/feed.xml` on startup and again daily at `STATIC_SCHEDULE` (default `17:00` in `TZ`, default `Asia/Jakarta`). `/feed.xml` without query parameters serves that file; URLs with query parameters are fetched live and cached for `CACHE_SECONDS`.

On Linux, make the data directory writable by the container user first: `mkdir -p data && sudo chown 10001 data`.

Subscribe in your RSS reader:
- `https://<your-vps>.<tailnet>.ts.net/feed.xml` — uses your `.env` defaults
- `https://<your-vps>.<tailnet>.ts.net/feed.xml?tickers=BBRI,BBCA,TLKM` — override tickers without restarting
- `https://<your-vps>.<tailnet>.ts.net/unboxing-ipo.xml?tags=IPO` — single collection feed

*(Want a public domain with automatic HTTPS later? Set `DOMAIN=rss.example.com` in `.env` and run `docker compose --profile public up -d --build` to include [Caddyfile](Caddyfile).)*

You can also use the exact same image in one-shot static file mode (e.g. from cron):
```bash
docker run --rm -v /var/www/feeds:/out stockbit-snips-rss-stockbit-snips-rss \
  --collections snips-terbaru,stockbit-research,unboxing \
  --tickers BBRI,BBCA \
  --output /out/portfolio.xml
```

### Option B: Cron + Caddy (no Docker, lowest RAM)

Static XML over HTTPS is instant, uses zero idle RAM, survives temporary upstream hiccups (atomic temp-file + rename writes), and works reliably with RSS readers.

1. Copy the script to your VPS:
   ```bash
   sudo mkdir -p /opt/stockbit-snips-rss /var/www/feeds
   sudo cp generate_rss.py /opt/stockbit-snips-rss/
   ```
2. Install the cron job from [deploy/stockbit-snips-rss.cron.example](deploy/stockbit-snips-rss.cron.example) via `crontab -e`. Use a random filename suffix (e.g. `portfolio-abc123.xml`) if you want to keep your watchlist private without HTTP auth.
3. Serve `/var/www/feeds/` over HTTPS using [deploy/Caddyfile.example](deploy/Caddyfile.example).
4. In your RSS reader, add `https://YOUR-DOMAIN/feeds/portfolio-abc123.xml`.

### Option C: Built-in HTTP server (`--serve`, no Docker)

Useful if you prefer changing tickers via URL query parameters without editing cron:

```bash
python3 generate_rss.py \
  --serve \
  --host 127.0.0.1 \
  --port 8080 \
  --cache-seconds 900 \
  --collections snips-terbaru,stockbit-research,unboxing,unboxing-ipo,ai-reports-stockbit
```

Endpoints:
- `/feed.xml` (or `/rss.xml`, `/`) — default collections; accepts `?collections=a,b&tags=x,y&tickers=BBRI,BBCA&limit=20&scan_limit=40`
- `/<collection>.xml` — single collection on demand (e.g. `/unboxing-ipo.xml?tags=IPO` or `/snips-terbaru.xml?tickers=BBRI,BBCA`)
- `/health` — returns `ok`

See [deploy/stockbit-snips-rss.service.example](deploy/stockbit-snips-rss.service.example) for a sample `systemd` unit.

## Development & tests

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
