# Subprocessor and Vendor Trust-Change Feed

Automated watcher for vendor subprocessor and compliance pages. Runs on free tiers (GitHub Actions, Supabase free, Cloudflare Pages).

> Detected automatically. Verify at the source. Not legal advice.

## Local Dry Run (Windows PowerShell)

No Supabase secret key or n8n webhook is required for local dry runs. Pass `--sources-file` and `--state-file` (`.local_state.json` is gitignored) so baselines persist between runs.

### 1. First run (records baselines, raises no diffs)

```powershell
$env:SCRAPER_USER_AGENT = "TrustFeedBot/0.1 (+mailto:you@yourdomain.com)"
.\.venv\Scripts\python.exe scraper\watch.py --sources-file sources.example.json --state-file .local_state.json
```

`--dry-run` is enabled by default. The first run fetches each page, normalizes it, and saves `last_hash` and `last_text` to `.local_state.json` without raising any change.

### 2. Second run (compares against `.local_state.json`)

```powershell
.\.venv\Scripts\python.exe scraper\watch.py --sources-file sources.example.json --state-file .local_state.json
```

If none of the pages changed, the summary reports `changes=0`.

### 3. Simulate a change by editing `.local_state.json`

Edit the saved baseline for one source (for example, alter `last_hash` and drop the last line of `last_text` for `local-stripe-subprocessors`), then run the watcher again to see the unified diff:

```powershell
$state = Get-Content .local_state.json -Raw | ConvertFrom-Json
$entry = $state.'local-stripe-subprocessors'
$entry.last_hash = "0000000000000000000000000000000000000000000000000000000000000000"
$lines = $entry.last_text -split "`n"
$entry.last_text = ($lines[0..($lines.Length - 2)] -join "`n")
$state | ConvertTo-Json -Depth 5 | Set-Content .local_state.json -Encoding utf8

.\.venv\Scripts\python.exe scraper\watch.py --sources-file sources.example.json --state-file .local_state.json
```

### Sources to skip locally

- `fetch_method = "pdf"`: requires `pdftotext` (Poppler) installed and on your `PATH`. Skip these locally unless Poppler is installed.
- `fetch_method = "playwright"`: requires the Playwright package and Chromium browser (`.\.venv\Scripts\python.exe -m pip install playwright` and `.\.venv\Scripts\python.exe -m playwright install chromium`). Skip these locally if you have not installed the browser.
- `is_gated = true`, `fetch_method = "manual"`, and `fetch_method = "rss"` are always skipped automatically by `scraper/watch.py`.

## Offline Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

## Public Static Site (Cloudflare Pages)

The `site/` folder is a plain HTML/CSS/JS frontend with zero build step and zero browser secrets. It reads only `./data/vendors.json` and `./data/changes.json` exported by GitHub Actions.

### Local preview

```powershell
.\.venv\Scripts\python.exe -m http.server 8000 --directory site
```

Open `http://localhost:8000` in your browser.

### Cloudflare deployment (free tier)

`wrangler.jsonc` configures Cloudflare Workers Static Assets to serve `./site` directly with zero JavaScript worker code and zero build step.

1. In the Cloudflare dashboard, go to **Workers & Pages** -> **Create application** -> connect `anyvcwork/trust-feed`.
2. Leave **Build command** blank, keep **Deploy command** as `npx wrangler deploy`, and click **Deploy**.
3. Every time `watch.yml` commits updated `site/data/*.json` files to `main`, Cloudflare automatically republishes the static site.

