#!/usr/bin/env python3
"""Historical Wayback Machine backfill and classifier evaluation harness.

Fetches archived snapshots of tracked vendor trust pages via the Wayback CDX API,
runs them through the production normalization, sanity-check, diff, pre-filter,
and LLM classification pipeline, and writes:

1. backfill_results.jsonl  - full structured diff + classification records
2. review_sheet.csv        - hand-labeling spreadsheet (human_verdict, review_minutes)
3. backfill_summary.json   - run telemetry (snapshots, skips, verdicts)

Once you hand-label review_sheet.csv, run `evaluate` to measure precision, recall,
false-negative rate, needs_review workload per vendor-month, and optionally export
human-verified changes in the public site/data/changes.json schema.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import os
import socket
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scraper.classify import (
    DEFAULT_LLM_MODEL,
    DEFAULT_LLM_URL,
    LLM_TIMEOUT_SECONDS,
    build_user_prompt,
    call_llm,
    prefilter_diff,
)
from scraper.watch import (
    DEFAULT_PUBLIC_DELAY_DAYS,
    DISCLAIMER,
    MAX_DIFF_CHARS,
    ExtractionError,
    RateLimiter,
    SupabaseClient,
    UnsafeUrlError,
    _extract_pdf_bytes,
    _extract_vendor_slug,
    compute_diff,
    configure_logging,
    load_sources_from_file,
    normalize_html,
    sha256_text,
    validate_extracted_content,
    validate_url,
)

WAYBACK_CDX_URL = "https://web.archive.org/cdx/search/cdx"
WAYBACK_RAW_PREFIX = "https://web.archive.org/web"
DEFAULT_USER_AGENT = "TrustFeedBackfill/0.1"
DEFAULT_MONTHS = 12
DEFAULT_MAX_SNAPSHOTS = 24
DEFAULT_REQUEST_DELAY = 1.5
WAYBACK_TIMEOUT_SECONDS = 30.0
WAYBACK_MAX_RETRIES = 2
DIFF_PREVIEW_CHARS = 600

VALID_CADENCES = {"monthly", "weekly", "daily", "all"}
VALID_HUMAN_VERDICTS = {"verified", "noise", "unclear"}

REVIEW_CSV_COLUMNS = [
    "record_id",
    "vendor_slug",
    "vendor_name",
    "kind",
    "fetch_method",
    "js_rendered_warning",
    "source_url",
    "prev_timestamp",
    "curr_timestamp",
    "prev_archive_url",
    "curr_archive_url",
    "changed_fraction",
    "is_layout_change",
    "diff_truncated",
    "llm_truncated",
    "verdict",
    "verdict_reason",
    "change_type",
    "confidence",
    "entities",
    "effective_date",
    "summary",
    "evidence",
    "diff_preview",
    "human_verdict",
    "human_change_type",
    "review_minutes",
    "notes",
]

logger = logging.getLogger("trust_feed.backfill")


@dataclass(frozen=True)
class WaybackSnapshot:
    timestamp: str
    original_url: str
    status_code: str
    mimetype: str
    digest: str

    @property
    def raw_url(self) -> str:
        """Wayback id_ URL returns raw archived bytes without toolbar injection."""
        return f"{WAYBACK_RAW_PREFIX}/{self.timestamp}id_/{self.original_url}"

    @property
    def view_url(self) -> str:
        """Human-readable Wayback URL for manual verification."""
        return f"{WAYBACK_RAW_PREFIX}/{self.timestamp}/{self.original_url}"

    @property
    def iso_timestamp(self) -> str:
        return parse_wayback_timestamp(self.timestamp).isoformat()


def parse_wayback_timestamp(ts: str) -> datetime:
    """Parse a 14-digit Wayback timestamp (YYYYMMDDhhmmss) as UTC datetime."""
    cleaned = str(ts or "").strip()
    if len(cleaned) >= 14 and cleaned[:14].isdigit():
        return datetime.strptime(cleaned[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    if len(cleaned) >= 8 and cleaned[:8].isdigit():
        return datetime.strptime(cleaned[:8], "%Y%m%d").replace(tzinfo=timezone.utc)
    raise ValueError(f"Invalid Wayback timestamp: {ts!r}")


def _extract_vendor_name(source: dict[str, Any]) -> str:
    vendor = source.get("vendors")
    if isinstance(vendor, dict) and vendor.get("name"):
        return str(vendor["name"])
    if source.get("vendor_name"):
        return str(source["vendor_name"])
    return _extract_vendor_slug(source)


def _cache_key(prefix: str, parts: list[str]) -> str:
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:24]
    return f"{prefix}_{digest}"


def _wayback_get(
    client: httpx.Client,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    user_agent: str = DEFAULT_USER_AGENT,
    rate_limiter: RateLimiter | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    timeout: float = WAYBACK_TIMEOUT_SECONDS,
    max_retries: int = WAYBACK_MAX_RETRIES,
) -> httpx.Response:
    """Polite GET against web.archive.org with rate limiting and retry on 429/5xx."""
    last_exc: Exception | None = None
    attempts = 1 + max(0, max_retries)
    for attempt in range(attempts):
        if rate_limiter is not None:
            rate_limiter.wait()
        try:
            resp = client.get(
                url,
                params=params,
                headers={"User-Agent": user_agent},
                timeout=timeout,
                follow_redirects=True,
            )
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < attempts - 1:
                logger.warning(
                    "Wayback transient HTTP %s for %s; retrying (%d/%d)",
                    resp.status_code,
                    url,
                    attempt + 1,
                    attempts - 1,
                )
                sleep_fn(2.0 * (attempt + 1))
                continue
            return resp
        except httpx.HTTPError as exc:
            last_exc = exc
            if attempt < attempts - 1:
                logger.warning(
                    "Wayback request error (%s) for %s; retrying (%d/%d)",
                    type(exc).__name__,
                    url,
                    attempt + 1,
                    attempts - 1,
                )
                sleep_fn(2.0 * (attempt + 1))
                continue
            raise
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"Wayback request failed for {url}")


def _downsample_snapshots(snapshots: list[WaybackSnapshot], max_snapshots: int) -> list[WaybackSnapshot]:
    """Keep chronological order, preserving first and last when capping count."""
    if max_snapshots <= 0 or len(snapshots) <= max_snapshots:
        return list(snapshots)
    if max_snapshots == 1:
        return [snapshots[-1]]

    n = len(snapshots)
    indices: list[int] = []
    seen: set[int] = set()
    for i in range(max_snapshots):
        idx = round(i * (n - 1) / (max_snapshots - 1))
        if idx not in seen:
            seen.add(idx)
            indices.append(idx)
    return [snapshots[idx] for idx in indices]


def _collapse_by_week(snapshots: list[WaybackSnapshot]) -> list[WaybackSnapshot]:
    """Keep at most one snapshot per ISO (year, week) bucket."""
    out: list[WaybackSnapshot] = []
    seen_weeks: set[tuple[int, int]] = set()
    for snap in snapshots:
        try:
            dt = parse_wayback_timestamp(snap.timestamp)
        except ValueError:
            continue
        iso = dt.isocalendar()
        key = (iso[0], iso[1])
        if key not in seen_weeks:
            seen_weeks.add(key)
            out.append(snap)
    return out


def _dedupe_consecutive_digests(snapshots: list[WaybackSnapshot]) -> list[WaybackSnapshot]:
    """Drop consecutive snapshots whose CDX digest is identical (unchanged raw bytes)."""
    out: list[WaybackSnapshot] = []
    last_digest: str | None = None
    for snap in snapshots:
        digest = (snap.digest or "").strip()
        if digest and digest != "-" and digest == last_digest:
            continue
        out.append(snap)
        last_digest = digest if (digest and digest != "-") else None
    return out


def fetch_wayback_snapshots(
    client: httpx.Client,
    url: str,
    *,
    from_date: str,
    to_date: str,
    cadence: str = "monthly",
    max_snapshots: int = DEFAULT_MAX_SNAPSHOTS,
    user_agent: str = DEFAULT_USER_AGENT,
    rate_limiter: RateLimiter | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    cache_dir: Path | None = None,
) -> list[WaybackSnapshot]:
    """Discover archived HTTP 200 snapshots for a URL via the Wayback CDX API."""
    if cadence not in VALID_CADENCES:
        raise ValueError(f"Unsupported cadence '{cadence}'. Expected one of {sorted(VALID_CADENCES)}.")

    params: dict[str, Any] = {
        "url": url,
        "from": from_date,
        "to": to_date,
        "output": "json",
        "fl": "timestamp,original,statuscode,mimetype,digest",
        "filter": "statuscode:200",
    }
    if cadence == "monthly":
        params["collapse"] = "timestamp:6"
    elif cadence in ("weekly", "daily"):
        params["collapse"] = "timestamp:8"

    rows: list[list[str]] | None = None
    cdx_cache_path: Path | None = None
    if cache_dir is not None:
        cdx_dir = cache_dir / "cdx"
        cdx_cache_path = cdx_dir / f"{_cache_key('cdx', [url, from_date, to_date, cadence])}.json"
        if cdx_cache_path.exists():
            try:
                rows = json.loads(cdx_cache_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                rows = None

    if rows is None:
        resp = _wayback_get(
            client,
            WAYBACK_CDX_URL,
            params=params,
            user_agent=user_agent,
            rate_limiter=rate_limiter,
            sleep_fn=sleep_fn,
        )
        resp.raise_for_status()
        parsed = resp.json()
        rows = parsed if isinstance(parsed, list) else []
        if cdx_cache_path is not None:
            cdx_cache_path.parent.mkdir(parents=True, exist_ok=True)
            cdx_cache_path.write_text(json.dumps(rows), encoding="utf-8")

    if len(rows) <= 1:
        return []

    header = [str(col).strip().lower() for col in rows[0]]
    col_idx = {name: i for i, name in enumerate(header)}
    required = ("timestamp", "original", "statuscode", "mimetype", "digest")
    if any(name not in col_idx for name in required):
        return []

    snapshots: list[WaybackSnapshot] = []
    for row in rows[1:]:
        if len(row) < len(header):
            continue
        ts = str(row[col_idx["timestamp"]]).strip()
        orig = str(row[col_idx["original"]]).strip()
        status = str(row[col_idx["statuscode"]]).strip()
        mime = str(row[col_idx["mimetype"]]).strip()
        digest = str(row[col_idx["digest"]]).strip()
        if not ts or not orig or status != "200":
            continue
        snapshots.append(
            WaybackSnapshot(
                timestamp=ts,
                original_url=orig,
                status_code=status,
                mimetype=mime,
                digest=digest,
            )
        )

    snapshots.sort(key=lambda s: s.timestamp)
    if cadence == "weekly":
        snapshots = _collapse_by_week(snapshots)
    snapshots = _dedupe_consecutive_digests(snapshots)
    snapshots = _downsample_snapshots(snapshots, max_snapshots)
    return snapshots


def fetch_snapshot_text(
    client: httpx.Client,
    snapshot: WaybackSnapshot,
    *,
    css_selector: str | None = None,
    user_agent: str = DEFAULT_USER_AGENT,
    rate_limiter: RateLimiter | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    cache_dir: Path | None = None,
) -> str:
    """Download a raw Wayback capture and extract normalized text (HTML or PDF)."""
    raw_bytes: bytes | None = None
    content_type = snapshot.mimetype or ""

    meta_path: Path | None = None
    body_path: Path | None = None
    if cache_dir is not None:
        snap_dir = cache_dir / "snapshots"
        key = _cache_key("snap", [snapshot.timestamp, snapshot.original_url])
        meta_path = snap_dir / f"{key}.meta.json"
        body_path = snap_dir / f"{key}.bin"
        if meta_path.exists() and body_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                content_type = str(meta.get("content_type") or content_type)
                raw_bytes = body_path.read_bytes()
            except (OSError, ValueError):
                raw_bytes = None

    if raw_bytes is None:
        resp = _wayback_get(
            client,
            snapshot.raw_url,
            user_agent=user_agent,
            rate_limiter=rate_limiter,
            sleep_fn=sleep_fn,
        )
        resp.raise_for_status()
        raw_bytes = resp.content
        content_type = resp.headers.get("content-type") or content_type
        if meta_path is not None and body_path is not None:
            meta_path.parent.mkdir(parents=True, exist_ok=True)
            body_path.write_bytes(raw_bytes)
            meta_path.write_text(
                json.dumps(
                    {
                        "timestamp": snapshot.timestamp,
                        "original_url": snapshot.original_url,
                        "content_type": content_type,
                    }
                ),
                encoding="utf-8",
            )

    clean_ct = content_type.split(";", 1)[0].strip().lower()
    if clean_ct == "application/pdf" or raw_bytes.lstrip()[:5] == b"%PDF-":
        return _extract_pdf_bytes(raw_bytes)

    if clean_ct and not (
        clean_ct.startswith("text/")
        or clean_ct in ("application/xhtml+xml", "application/xml", "application/json")
        or clean_ct.endswith("+xml")
    ):
        raise ExtractionError(f"Unsupported archived content-type '{clean_ct}' for {snapshot.raw_url}")
    if b"\x00" in raw_bytes[:8192]:
        raise ExtractionError(f"Unexpected binary/NUL payload in archived capture {snapshot.raw_url}")

    html = raw_bytes.decode("utf-8", errors="replace")
    return normalize_html(html, css_selector=css_selector)


def _excel_safe_cell(value: str) -> str:
    """Flatten newlines and prevent Excel from interpreting +/-/=/@ as formulas."""
    text = " ".join(str(value or "").splitlines()).strip()
    if text and text[0] in ("=", "+", "-", "@"):
        return " " + text
    return text


def _format_diff_preview(raw_diff: str, max_chars: int = DIFF_PREVIEW_CHARS) -> str:
    """Build a compact single-cell preview of changed lines for CSV review."""
    lines = [
        line
        for line in raw_diff.splitlines()
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
    ]
    preview = " \\n ".join(lines)
    if len(preview) > max_chars:
        preview = preview[: max_chars - 3] + "..."
    return _excel_safe_cell(preview)


def run_backfill(
    *,
    sources_file: Path | None = None,
    vendors: set[str] | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    months: int = DEFAULT_MONTHS,
    cadence: str = "monthly",
    max_snapshots: int = DEFAULT_MAX_SNAPSHOTS,
    include_playwright: bool = False,
    classify: bool = True,
    cache_dir: Path | None = Path(".backfill_cache"),
    output_dir: Path = Path("backfill_out"),
    request_delay: float = DEFAULT_REQUEST_DELAY,
    user_agent: str | None = None,
    db: SupabaseClient | None = None,
    wayback_client: httpx.Client | None = None,
    llm_client: httpx.Client | None = None,
    api_key: str | None = None,
    llm_url: str | None = None,
    llm_model: str | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    resolver: Callable[..., list[Any]] = socket.getaddrinfo,
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> tuple[int, dict[str, Any]]:
    """Run historical Wayback backfill and write JSONL, review CSV, and summary JSON."""
    now = now_fn()
    resolved_to = to_date or now.strftime("%Y%m%d")
    resolved_from = from_date or (now - timedelta(days=max(1, months) * 30)).strftime("%Y%m%d")

    resolved_ua = (
        user_agent if user_agent is not None else os.environ.get("SCRAPER_USER_AGENT", "")
    ).strip() or DEFAULT_USER_AGENT

    resolved_api_key = (
        api_key
        if api_key is not None
        else (os.environ.get("LLM_API_KEY") or os.environ.get("GEMINI_API_KEY") or "")
    ).strip() or None
    resolved_llm_url = (
        llm_url if llm_url is not None else os.environ.get("LLM_URL", DEFAULT_LLM_URL)
    ).strip() or DEFAULT_LLM_URL
    resolved_llm_model = (
        llm_model if llm_model is not None else os.environ.get("LLM_MODEL", DEFAULT_LLM_MODEL)
    ).strip() or DEFAULT_LLM_MODEL

    effective_classify = bool(classify and resolved_api_key)
    if classify and not resolved_api_key:
        logger.warning(
            "No GEMINI_API_KEY or LLM_API_KEY set; collecting diffs without LLM classification (verdict='unclassified')."
        )

    owns_db = False
    if db is None and sources_file is None:
        supabase_url = os.environ.get("SUPABASE_URL", "").strip()
        supabase_secret = os.environ.get("SUPABASE_SECRET_KEY", "").strip()
        if not supabase_url or not supabase_secret:
            raise RuntimeError(
                "Provide --sources-file or set SUPABASE_URL and SUPABASE_SECRET_KEY."
            )
        db = SupabaseClient(supabase_url, supabase_secret)
        owns_db = True

    owns_wb = wayback_client is None
    wb_http = wayback_client if wayback_client is not None else httpx.Client(timeout=WAYBACK_TIMEOUT_SECONDS)
    owns_llm = llm_client is None
    llm_http = llm_client if llm_client is not None else httpx.Client(timeout=LLM_TIMEOUT_SECONDS)

    rate_limiter = RateLimiter(
        min_interval=max(0.0, request_delay),
        sleep_fn=sleep_fn,
        clock_fn=clock_fn,
    )

    summary: dict[str, Any] = {
        "generated_at": now.isoformat(),
        "from_date": resolved_from,
        "to_date": resolved_to,
        "cadence": cadence,
        "max_snapshots": max_snapshots,
        "include_playwright": include_playwright,
        "classify_enabled": effective_classify,
        "llm_model": resolved_llm_model if effective_classify else None,
        "sources_total": 0,
        "sources_processed": 0,
        "sources_skipped": [],
        "snapshots_discovered": 0,
        "snapshots_valid": 0,
        "snapshots_invalid": 0,
        "diffs_detected": 0,
        "layout_changes": 0,
        "prefilter_noise": 0,
        "llm_calls": 0,
        "verdicts": {
            "verified": 0,
            "needs_review": 0,
            "noise": 0,
            "unclassified": 0,
        },
        "per_vendor": {},
        "errors": [],
    }

    records: list[dict[str, Any]] = []
    allowed_methods = {"http", "pdf", "playwright"} if include_playwright else {"http", "pdf"}

    try:
        if sources_file is not None:
            sources = load_sources_from_file(sources_file)
        else:
            assert db is not None
            sources = db.load_active_sources()

        summary["sources_total"] = len(sources)
        seen_urls: set[str] = set()
        record_counter = 0

        for source in sources:
            url = str(source.get("url") or "").strip()
            vendor_slug = _extract_vendor_slug(source)
            vendor_name = _extract_vendor_name(source)
            kind = str(source.get("kind") or "subprocessors")
            fetch_method = str(source.get("fetch_method") or "http").lower()
            css_selector = source.get("css_selector") or None

            if vendors and vendor_slug not in vendors:
                continue
            if source.get("is_gated"):
                summary["sources_skipped"].append({"vendor_slug": vendor_slug, "url": url, "reason": "gated"})
                continue
            if source.get("is_active") is False:
                summary["sources_skipped"].append({"vendor_slug": vendor_slug, "url": url, "reason": "inactive"})
                continue
            if fetch_method not in allowed_methods:
                reason = (
                    "playwright_excluded"
                    if fetch_method == "playwright"
                    else f"unsupported_method:{fetch_method}"
                )
                summary["sources_skipped"].append({"vendor_slug": vendor_slug, "url": url, "reason": reason})
                continue
            if url in seen_urls:
                summary["sources_skipped"].append({"vendor_slug": vendor_slug, "url": url, "reason": "duplicate_url"})
                continue
            seen_urls.add(url)

            try:
                validate_url(url, resolver=resolver)
            except UnsafeUrlError as exc:
                summary["sources_skipped"].append({"vendor_slug": vendor_slug, "url": url, "reason": f"unsafe_url:{exc}"})
                continue

            summary["sources_processed"] += 1
            js_warning = fetch_method == "playwright"
            vendor_stats = summary["per_vendor"].setdefault(
                vendor_slug,
                {
                    "vendor_name": vendor_name,
                    "snapshots_discovered": 0,
                    "snapshots_valid": 0,
                    "snapshots_invalid": 0,
                    "diffs_detected": 0,
                    "verified": 0,
                    "needs_review": 0,
                    "noise": 0,
                    "unclassified": 0,
                },
            )

            try:
                snapshots = fetch_wayback_snapshots(
                    wb_http,
                    url,
                    from_date=resolved_from,
                    to_date=resolved_to,
                    cadence=cadence,
                    max_snapshots=max_snapshots,
                    user_agent=resolved_ua,
                    rate_limiter=rate_limiter,
                    sleep_fn=sleep_fn,
                    cache_dir=cache_dir,
                )
            except Exception as exc:
                logger.error("Wayback CDX failed for %s (%s): %s: %s", vendor_slug, url, type(exc).__name__, exc)
                summary["errors"].append(
                    {"vendor_slug": vendor_slug, "url": url, "stage": "cdx", "error": f"{type(exc).__name__}: {exc}"}
                )
                continue

            summary["snapshots_discovered"] += len(snapshots)
            vendor_stats["snapshots_discovered"] += len(snapshots)
            logger.info(
                "Backfill %s (%s): discovered %d Wayback snapshots [%s..%s]",
                vendor_slug,
                url,
                len(snapshots),
                resolved_from,
                resolved_to,
            )

            prev_snap: WaybackSnapshot | None = None
            prev_text: str | None = None
            prev_hash: str | None = None

            for snap in snapshots:
                try:
                    text = fetch_snapshot_text(
                        wb_http,
                        snap,
                        css_selector=css_selector,
                        user_agent=resolved_ua,
                        rate_limiter=rate_limiter,
                        sleep_fn=sleep_fn,
                        cache_dir=cache_dir,
                    )
                    validate_extracted_content(text, kind=kind)
                except Exception as exc:
                    summary["snapshots_invalid"] += 1
                    vendor_stats["snapshots_invalid"] += 1
                    logger.warning(
                        "Skipping invalid snapshot %s @ %s: %s: %s",
                        vendor_slug,
                        snap.timestamp,
                        type(exc).__name__,
                        exc,
                    )
                    continue

                summary["snapshots_valid"] += 1
                vendor_stats["snapshots_valid"] += 1
                curr_hash = sha256_text(text)

                if prev_snap is None or prev_text is None or prev_hash is None:
                    prev_snap = snap
                    prev_text = text
                    prev_hash = curr_hash
                    continue

                if curr_hash == prev_hash:
                    prev_snap = snap
                    prev_text = text
                    continue

                full_diff, changed_fraction, is_layout_change = compute_diff(
                    prev_text,
                    text,
                    max_chars=sys.maxsize,
                )
                raw_diff_full_chars = len(full_diff)
                diff_truncated = raw_diff_full_chars > MAX_DIFF_CHARS
                diff_text = full_diff[:MAX_DIFF_CHARS]
                summary["diffs_detected"] += 1
                vendor_stats["diffs_detected"] += 1

                used_model: str | None = None
                llm_truncated = False
                truncated = diff_truncated
                verdict_reason = ""

                if is_layout_change:
                    summary["layout_changes"] += 1
                    verdict_reason = "probable_layout_change"
                    result: dict[str, Any] = {
                        "verdict": "needs_review",
                        "change_type": "other",
                        "confidence": 0.0,
                        "entities": [],
                        "effective_date": None,
                        "summary": (
                            f"Probable layout change ({changed_fraction:.0%} of lines changed). "
                            "Review manually."
                        ),
                        "evidence": "",
                    }
                else:
                    diff_for_llm, skip_llm, llm_truncated = prefilter_diff(diff_text)
                    truncated = diff_truncated or llm_truncated
                    if skip_llm:
                        summary["prefilter_noise"] += 1
                        verdict_reason = "prefilter_noise"
                        result = {
                            "verdict": "noise",
                            "change_type": "other",
                            "confidence": 1.0,
                            "entities": [],
                            "effective_date": None,
                            "summary": "only_whitespace_or_timestamp_lines",
                            "evidence": "",
                        }
                    elif effective_classify and resolved_api_key:
                        prompt = build_user_prompt(vendor_slug, url, diff_for_llm, truncated)
                        result = call_llm(
                            llm_http,
                            llm_url=resolved_llm_url,
                            llm_model=resolved_llm_model,
                            api_key=resolved_api_key,
                            user_prompt=prompt,
                            sleep_fn=sleep_fn,
                        )
                        summary["llm_calls"] += 1
                        used_model = resolved_llm_model
                        verdict_reason = "llm"
                    else:
                        verdict_reason = "classify_disabled"
                        result = {
                            "verdict": "unclassified",
                            "change_type": "other",
                            "confidence": 0.0,
                            "entities": [],
                            "effective_date": None,
                            "summary": "Classification skipped; inspect diff manually.",
                            "evidence": "",
                        }

                verdict = result["verdict"]
                summary["verdicts"][verdict] = summary["verdicts"].get(verdict, 0) + 1
                vendor_stats[verdict] = vendor_stats.get(verdict, 0) + 1

                record_counter += 1
                record = {
                    "record_id": f"{vendor_slug}-{prev_snap.timestamp}-{snap.timestamp}-{record_counter}",
                    "vendor_slug": vendor_slug,
                    "vendor_name": vendor_name,
                    "source_url": url,
                    "kind": kind,
                    "fetch_method": fetch_method,
                    "css_selector": css_selector,
                    "js_rendered_warning": js_warning,
                    "prev_timestamp": prev_snap.iso_timestamp,
                    "curr_timestamp": snap.iso_timestamp,
                    "prev_archive_url": prev_snap.view_url,
                    "curr_archive_url": snap.view_url,
                    "old_hash": prev_hash,
                    "new_hash": curr_hash,
                    "changed_fraction": round(changed_fraction, 4),
                    "is_layout_change": is_layout_change,
                    "raw_diff_full_chars": raw_diff_full_chars,
                    "diff_truncated": diff_truncated,
                    "llm_truncated": llm_truncated,
                    "truncated": truncated,
                    "verdict": verdict,
                    "verdict_reason": verdict_reason,
                    "change_type": result["change_type"],
                    "confidence": result["confidence"],
                    "entities": result["entities"],
                    "effective_date": result["effective_date"],
                    "summary": result["summary"],
                    "evidence": result["evidence"],
                    "llm_model": used_model,
                    "raw_diff": diff_text,
                }
                records.append(record)

                prev_snap = snap
                prev_text = text
                prev_hash = curr_hash

        output_dir.mkdir(parents=True, exist_ok=True)
        jsonl_path = output_dir / "backfill_results.jsonl"
        csv_path = output_dir / "review_sheet.csv"
        summary_path = output_dir / "backfill_summary.json"

        with jsonl_path.open("w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

        with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=REVIEW_CSV_COLUMNS)
            writer.writeheader()
            for rec in records:
                writer.writerow(
                    {
                        "record_id": rec["record_id"],
                        "vendor_slug": rec["vendor_slug"],
                        "vendor_name": rec["vendor_name"],
                        "kind": rec["kind"],
                        "fetch_method": rec["fetch_method"],
                        "js_rendered_warning": rec["js_rendered_warning"],
                        "source_url": rec["source_url"],
                        "prev_timestamp": rec["prev_timestamp"],
                        "curr_timestamp": rec["curr_timestamp"],
                        "prev_archive_url": rec["prev_archive_url"],
                        "curr_archive_url": rec["curr_archive_url"],
                        "changed_fraction": rec["changed_fraction"],
                        "is_layout_change": rec["is_layout_change"],
                        "diff_truncated": rec["diff_truncated"],
                        "llm_truncated": rec["llm_truncated"],
                        "verdict": rec["verdict"],
                        "verdict_reason": rec["verdict_reason"],
                        "change_type": rec["change_type"],
                        "confidence": rec["confidence"],
                        "entities": ", ".join(rec["entities"]),
                        "effective_date": rec["effective_date"] or "",
                        "summary": _excel_safe_cell(rec["summary"]),
                        "evidence": _excel_safe_cell(rec["evidence"]),
                        "diff_preview": _format_diff_preview(rec["raw_diff"]),
                        "human_verdict": "",
                        "human_change_type": "",
                        "review_minutes": "",
                        "notes": "",
                    }
                )

        summary["output_files"] = {
            "jsonl": str(jsonl_path),
            "review_csv": str(csv_path),
            "summary_json": str(summary_path),
        }
        summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        logger.info(
            "Backfill complete: sources=%d snapshots_valid=%d diffs=%d verified=%d needs_review=%d noise=%d unclassified=%d",
            summary["sources_processed"],
            summary["snapshots_valid"],
            summary["diffs_detected"],
            summary["verdicts"]["verified"],
            summary["verdicts"]["needs_review"],
            summary["verdicts"]["noise"],
            summary["verdicts"]["unclassified"],
        )
        return 0, summary
    finally:
        if owns_wb:
            wb_http.close()
        if owns_llm:
            llm_http.close()
        if owns_db and db is not None:
            db.close()


def _parse_iso_dt(value: str) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _estimate_vendor_months(
    rows: list[dict[str, str]],
    summary_path: Path | None = None,
) -> float:
    """Estimate total vendor-months covered (prefers backfill_summary.json when present)."""
    if summary_path is not None and summary_path.exists():
        try:
            summary_data = json.loads(summary_path.read_text(encoding="utf-8"))
            from_dt = parse_wayback_timestamp(str(summary_data.get("from_date") or ""))
            to_dt = parse_wayback_timestamp(str(summary_data.get("to_date") or ""))
            per_vendor = summary_data.get("per_vendor")
            if isinstance(per_vendor, dict) and per_vendor:
                months_span = max(1.0, (to_dt - from_dt).total_seconds() / (86400.0 * 30.0))
                return round(len(per_vendor) * months_span, 2)
        except (OSError, ValueError):
            pass

    spans: dict[str, list[datetime]] = {}
    for row in rows:
        slug = (row.get("vendor_slug") or "").strip()
        if not slug:
            continue
        bucket = spans.setdefault(slug, [])
        for key in ("prev_timestamp", "curr_timestamp"):
            dt = _parse_iso_dt(row.get(key, ""))
            if dt is not None:
                bucket.append(dt)

    total = 0.0
    for dates in spans.values():
        if len(dates) >= 2:
            days = max(0.0, (max(dates) - min(dates)).total_seconds() / 86400.0)
            total += max(1.0, days / 30.0)
        else:
            total += 1.0
    return round(total, 2)


def evaluate_review_csv(
    csv_path: Path,
    *,
    jsonl_path: Path | None = None,
    vendor_months: float | None = None,
    export_verified_json: Path | None = None,
    public_delay_days: int = DEFAULT_PUBLIC_DELAY_DAYS,
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> dict[str, Any]:
    """Compute precision, recall, fail-open capture rate, and needs_review workload."""
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))

    jsonl_by_id: dict[str, dict[str, Any]] = {}
    resolved_jsonl = jsonl_path if jsonl_path is not None else (csv_path.parent / "backfill_results.jsonl")
    if resolved_jsonl.exists():
        for line in resolved_jsonl.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                if isinstance(rec, dict) and rec.get("record_id"):
                    jsonl_by_id[str(rec["record_id"])] = rec
            except ValueError:
                continue

    total_rows = len(rows)
    labeled_rows = 0
    unlabeled_rows = 0
    unclear_rows = 0

    tp = 0  # predicted verified & human verified
    fp = 0  # predicted verified & human noise
    fn_noise = 0  # predicted noise & human verified (missed change)
    tn = 0  # predicted noise & human noise
    nr_true = 0  # predicted needs_review & human verified
    nr_noise = 0  # predicted needs_review & human noise
    nr_total = 0  # all predicted needs_review (labeled or not)
    nr_layout = 0

    review_minutes_all: list[float] = []
    review_minutes_nr: list[float] = []
    human_verified_rows: list[dict[str, str]] = []

    for row in rows:
        pred = (row.get("verdict") or "").strip().lower()
        human = (row.get("human_verdict") or "").strip().lower()
        if pred == "needs_review":
            nr_total += 1
            if str(row.get("is_layout_change") or "").strip().lower() == "true":
                nr_layout += 1

        raw_mins = (row.get("review_minutes") or "").strip()
        if raw_mins:
            try:
                mins = float(raw_mins)
                if mins >= 0:
                    review_minutes_all.append(mins)
                    if pred == "needs_review":
                        review_minutes_nr.append(mins)
            except ValueError:
                pass

        if not human:
            unlabeled_rows += 1
            continue
        if human == "unclear":
            unclear_rows += 1
            labeled_rows += 1
            continue
        if human not in VALID_HUMAN_VERDICTS:
            raise ValueError(
                f"Invalid human_verdict {human!r} for record_id={row.get('record_id')!r}; "
                f"expected one of {sorted(VALID_HUMAN_VERDICTS)} or blank."
            )

        labeled_rows += 1
        if human == "verified":
            human_verified_rows.append(row)
            if pred == "verified":
                tp += 1
            elif pred == "needs_review":
                nr_true += 1
            elif pred == "noise":
                fn_noise += 1
        elif human == "noise":
            if pred == "verified":
                fp += 1
            elif pred == "needs_review":
                nr_noise += 1
            elif pred == "noise":
                tn += 1

    human_pos_total = tp + nr_true + fn_noise
    precision = (tp / (tp + fp)) if (tp + fp) > 0 else None
    recall_strict = (tp / human_pos_total) if human_pos_total > 0 else None
    recall_with_review = ((tp + nr_true) / human_pos_total) if human_pos_total > 0 else None
    false_negative_rate = (fn_noise / human_pos_total) if human_pos_total > 0 else None

    summary_sibling = csv_path.parent / "backfill_summary.json"
    effective_vendor_months = (
        float(vendor_months)
        if vendor_months is not None and vendor_months > 0
        else _estimate_vendor_months(rows, summary_path=summary_sibling)
    )
    nr_rate_raw = (nr_total / effective_vendor_months) if effective_vendor_months > 0 else None
    avg_nr_minutes_raw = (
        (sum(review_minutes_nr) / len(review_minutes_nr)) if review_minutes_nr else None
    )
    nr_per_vendor_month = round(nr_rate_raw, 3) if nr_rate_raw is not None else None
    avg_nr_minutes = round(avg_nr_minutes_raw, 2) if avg_nr_minutes_raw is not None else None
    est_nr_minutes_per_vendor_month = (
        round(nr_rate_raw * avg_nr_minutes_raw, 2)
        if (nr_rate_raw is not None and avg_nr_minutes_raw is not None)
        else None
    )

    report: dict[str, Any] = {
        "csv_path": str(csv_path),
        "total_diffs": total_rows,
        "labeled_rows": labeled_rows,
        "unlabeled_rows": unlabeled_rows,
        "unclear_rows": unclear_rows,
        "confusion": {
            "tp_verified": tp,
            "fp_verified": fp,
            "nr_real_change": nr_true,
            "nr_noise": nr_noise,
            "fn_missed_as_noise": fn_noise,
            "tn_noise": tn,
        },
        "metrics": {
            "precision": round(precision, 4) if precision is not None else None,
            "recall_auto_verified": round(recall_strict, 4) if recall_strict is not None else None,
            "recall_including_needs_review": (
                round(recall_with_review, 4) if recall_with_review is not None else None
            ),
            "false_negative_rate": (
                round(false_negative_rate, 4) if false_negative_rate is not None else None
            ),
        },
        "operator_workload": {
            "vendor_months_estimated": effective_vendor_months,
            "needs_review_total": nr_total,
            "needs_review_layout_changes": nr_layout,
            "needs_review_per_vendor_month": nr_per_vendor_month,
            "avg_minutes_per_needs_review": avg_nr_minutes,
            "est_needs_review_minutes_per_vendor_month": est_nr_minutes_per_vendor_month,
            "total_logged_review_minutes": round(sum(review_minutes_all), 2),
        },
    }

    if export_verified_json is not None:
        exported_changes: list[dict[str, Any]] = []
        for idx, row in enumerate(human_verified_rows, start=1):
            rec_id = (row.get("record_id") or "").strip()
            full = jsonl_by_id.get(rec_id, {})

            entities = full.get("entities")
            if not isinstance(entities, list):
                raw_ent = (row.get("entities") or "").strip()
                entities = [e.strip() for e in raw_ent.split(",") if e.strip()] if raw_ent else []

            change_type = (
                (row.get("human_change_type") or "").strip()
                or str(full.get("change_type") or "").strip()
                or (row.get("change_type") or "").strip()
                or "other"
            )
            try:
                conf = float(full.get("confidence") if full.get("confidence") is not None else (row.get("confidence") or 1.0))
            except ValueError:
                conf = 1.0

            exported_changes.append(
                {
                    "id": idx,
                    "vendor_slug": (str(full.get("vendor_slug") or "") or row.get("vendor_slug") or "").strip(),
                    "vendor_name": (str(full.get("vendor_name") or "") or row.get("vendor_name") or "").strip(),
                    "source_url": (str(full.get("source_url") or "") or row.get("source_url") or "").strip(),
                    "detected_at": (str(full.get("curr_timestamp") or "") or row.get("curr_timestamp") or "").strip(),
                    "change_type": change_type,
                    "confidence": round(conf, 2),
                    "summary": (str(full.get("summary") or "") or row.get("summary") or "").strip(),
                    "evidence": (str(full.get("evidence") or "") or row.get("evidence") or "").strip(),
                    "entities": entities,
                    "effective_date": (full.get("effective_date") or row.get("effective_date") or None) or None,
                }
            )

        exported_changes.sort(key=lambda c: c["detected_at"], reverse=True)
        payload = {
            "generated_at": now_fn().isoformat(),
            "disclaimer": DISCLAIMER,
            "public_delay_days": max(0, public_delay_days),
            "changes": exported_changes,
        }
        export_verified_json.parent.mkdir(parents=True, exist_ok=True)
        export_verified_json.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        report["exported_verified_count"] = len(exported_changes)
        report["exported_verified_json"] = str(export_verified_json)

    return report


def _format_pct(value: float | None) -> str:
    return f"{value * 100:.1f}%" if value is not None else "n/a"


def format_evaluation_report(report: dict[str, Any]) -> str:
    c = report["confusion"]
    m = report["metrics"]
    w = report["operator_workload"]
    lines = [
        f"Backfill Evaluation: {report['csv_path']}",
        f"  Diffs total: {report['total_diffs']} (labeled={report['labeled_rows']}, unlabeled={report['unlabeled_rows']}, unclear={report['unclear_rows']})",
        "  Confusion:",
        f"    verified -> real={c['tp_verified']} | false_positive={c['fp_verified']}",
        f"    needs_review -> real={c['nr_real_change']} | noise={c['nr_noise']}",
        f"    noise -> missed_real={c['fn_missed_as_noise']} | true_noise={c['tn_noise']}",
        "  Accuracy:",
        f"    Precision (auto-verified alerts):      {_format_pct(m['precision'])}",
        f"    Recall (auto-verified only):           {_format_pct(m['recall_auto_verified'])}",
        f"    Recall (verified + needs_review):      {_format_pct(m['recall_including_needs_review'])}",
        f"    False-negative rate (missed as noise): {_format_pct(m['false_negative_rate'])}",
        "  Operator Workload:",
        f"    Estimated vendor-months:               {w['vendor_months_estimated']}",
        f"    needs_review total (layout changes):   {w['needs_review_total']} ({w['needs_review_layout_changes']})",
        f"    needs_review / vendor-month:           {w['needs_review_per_vendor_month']}",
        f"    Avg minutes / needs_review:            {w['avg_minutes_per_needs_review'] if w['avg_minutes_per_needs_review'] is not None else 'n/a (fill review_minutes)'}",
        f"    Est. review minutes / vendor-month:    {w['est_needs_review_minutes_per_vendor_month'] if w['est_needs_review_minutes_per_vendor_month'] is not None else 'n/a'}",
    ]
    if "exported_verified_json" in report:
        lines.append(
            f"  Exported {report['exported_verified_count']} human-verified changes -> {report['exported_verified_json']}"
        )
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Backfill historical vendor trust-page changes via Wayback Machine and evaluate classifier accuracy."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Fetch Wayback snapshots, diff, classify, and emit review_sheet.csv.")
    run_p.add_argument(
        "--sources-file",
        type=Path,
        default=None,
        help="Optional JSON file of vendor sources (same schema as sources.example.json). Omit to load from Supabase.",
    )
    run_p.add_argument(
        "--vendors",
        type=str,
        default="",
        help="Optional comma-separated vendor slugs to backfill (e.g. stripe,cloudflare).",
    )
    run_p.add_argument(
        "--months",
        type=int,
        default=DEFAULT_MONTHS,
        help=f"Months of Wayback history to pull when --from-date is omitted (default: {DEFAULT_MONTHS}).",
    )
    run_p.add_argument(
        "--from-date",
        type=str,
        default=None,
        help="Start date YYYYMMDD for Wayback CDX query.",
    )
    run_p.add_argument(
        "--to-date",
        type=str,
        default=None,
        help="End date YYYYMMDD for Wayback CDX query.",
    )
    run_p.add_argument(
        "--cadence",
        choices=sorted(VALID_CADENCES),
        default="monthly",
        help="Snapshot sampling cadence (default: monthly).",
    )
    run_p.add_argument(
        "--max-snapshots",
        type=int,
        default=DEFAULT_MAX_SNAPSHOTS,
        help=f"Maximum snapshots to fetch per source after digest dedup (default: {DEFAULT_MAX_SNAPSHOTS}).",
    )
    run_p.add_argument(
        "--include-playwright",
        action="store_true",
        default=False,
        help="Also query Wayback for fetch_method=playwright sources (note: archived JS pages may be incomplete).",
    )
    run_p.add_argument(
        "--classify",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Run LLM classification on non-noise diffs when GEMINI_API_KEY/LLM_API_KEY is set (default: enabled).",
    )
    run_p.add_argument(
        "--cache-dir",
        type=Path,
        default=Path(".backfill_cache"),
        help="Local cache directory for Wayback CDX and raw captures (default: .backfill_cache).",
    )
    run_p.add_argument(
        "--no-cache",
        action="store_true",
        default=False,
        help="Disable local Wayback response caching.",
    )
    run_p.add_argument(
        "--output-dir",
        type=Path,
        default=Path("backfill_out"),
        help="Directory for backfill_results.jsonl, review_sheet.csv, and backfill_summary.json.",
    )
    run_p.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_REQUEST_DELAY,
        help=f"Minimum seconds between Wayback requests (default: {DEFAULT_REQUEST_DELAY}).",
    )

    eval_p = sub.add_parser("evaluate", help="Compute precision, recall, and review cost from hand-labeled CSV.")
    eval_p.add_argument("csv_path", type=Path, help="Path to hand-labeled review_sheet.csv.")
    eval_p.add_argument(
        "--jsonl",
        type=Path,
        default=None,
        help="Optional backfill_results.jsonl path (defaults to sibling of csv_path).",
    )
    eval_p.add_argument(
        "--vendor-months",
        type=float,
        default=None,
        help="Optional manual vendor-months denominator for operator workload metrics.",
    )
    eval_p.add_argument(
        "--export-verified-json",
        type=Path,
        default=None,
        help="Optional path to export human-verified changes in site/data/changes.json format.",
    )
    eval_p.add_argument(
        "--json-report",
        type=Path,
        default=None,
        help="Optional path to write evaluation metrics as JSON.",
    )

    inspect_p = sub.add_parser(
        "inspect",
        help="Inspect the uncapped normalized diff and unique added/removed lines for a record from cache/Wayback.",
    )
    inspect_p.add_argument("jsonl_path", type=Path, help="Path to backfill_results.jsonl.")
    inspect_p.add_argument(
        "record_id",
        type=str,
        help="Exact record_id (or unique substring, e.g. google-cloud-20261001).",
    )
    inspect_p.add_argument(
        "--cache-dir",
        type=Path,
        default=Path(".backfill_cache"),
        help="Local Wayback cache directory (default: .backfill_cache).",
    )
    inspect_p.add_argument(
        "--css-selector",
        type=str,
        default=None,
        help="Optional CSS selector override (defaults to record's css_selector).",
    )
    inspect_p.add_argument(
        "--full-diff",
        action="store_true",
        default=False,
        help="Print the complete uncapped unified diff after the unique-line summary.",
    )

    return parser.parse_args(argv)


def _snapshot_from_archive_url(archive_url: str) -> WaybackSnapshot:
    prefix = f"{WAYBACK_RAW_PREFIX}/"
    if not archive_url.startswith(prefix):
        raise ValueError(f"Unrecognized Wayback archive URL: {archive_url!r}")
    rest = archive_url[len(prefix) :]
    ts_part, sep, original_url = rest.partition("/")
    if not sep or not original_url:
        raise ValueError(f"Malformed Wayback archive URL: {archive_url!r}")
    timestamp = ts_part[:-3] if ts_part.endswith("id_") else ts_part
    return WaybackSnapshot(
        timestamp=timestamp,
        original_url=original_url,
        status_code="200",
        mimetype="",
        digest="",
    )


def inspect_backfill_record(
    jsonl_path: Path,
    record_query: str,
    *,
    cache_dir: Path | None = Path(".backfill_cache"),
    css_selector: str | None = None,
    wayback_client: httpx.Client | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Load a record's before/after snapshots (preferring cache) and compute uncapped & set diffs."""
    matches: list[dict[str, Any]] = []
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        rec_id = str(rec.get("record_id") or "")
        if rec_id == record_query:
            matches = [rec]
            break
        if record_query in rec_id:
            matches.append(rec)

    if not matches:
        raise ValueError(f"No record matching {record_query!r} found in {jsonl_path}")
    if len(matches) > 1:
        ids = ", ".join(str(m.get("record_id")) for m in matches[:5])
        raise ValueError(f"Ambiguous record_id {record_query!r}; matched {len(matches)} records ({ids})")

    rec = matches[0]
    prev_snap = _snapshot_from_archive_url(str(rec["prev_archive_url"]))
    curr_snap = _snapshot_from_archive_url(str(rec["curr_archive_url"]))
    selector = css_selector if css_selector is not None else rec.get("css_selector")

    owns_wb = wayback_client is None
    wb_http = wayback_client if wayback_client is not None else httpx.Client(timeout=WAYBACK_TIMEOUT_SECONDS)
    try:
        prev_text = fetch_snapshot_text(
            wb_http,
            prev_snap,
            css_selector=selector,
            sleep_fn=sleep_fn,
            cache_dir=cache_dir,
        )
        curr_text = fetch_snapshot_text(
            wb_http,
            curr_snap,
            css_selector=selector,
            sleep_fn=sleep_fn,
            cache_dir=cache_dir,
        )
    finally:
        if owns_wb:
            wb_http.close()

    full_diff, changed_fraction, is_layout_change = compute_diff(
        prev_text,
        curr_text,
        max_chars=sys.maxsize,
    )
    prev_lines = prev_text.splitlines()
    curr_lines = curr_text.splitlines()
    prev_set = set(prev_lines)
    curr_set = set(curr_lines)

    # Order-preserving unique lines that truly disappeared or appeared anywhere on the page.
    removed_unique: list[str] = []
    seen_rem: set[str] = set()
    for line in prev_lines:
        if line not in curr_set and line not in seen_rem:
            seen_rem.add(line)
            removed_unique.append(line)

    added_unique: list[str] = []
    seen_add: set[str] = set()
    for line in curr_lines:
        if line not in prev_set and line not in seen_add:
            seen_add.add(line)
            added_unique.append(line)

    return {
        "record_id": rec["record_id"],
        "vendor_slug": rec.get("vendor_slug"),
        "prev_archive_url": rec.get("prev_archive_url"),
        "curr_archive_url": rec.get("curr_archive_url"),
        "changed_fraction": round(changed_fraction, 4),
        "is_layout_change": is_layout_change,
        "prev_line_count": len(prev_lines),
        "curr_line_count": len(curr_lines),
        "full_diff_chars": len(full_diff),
        "diff_truncated": len(full_diff) > MAX_DIFF_CHARS,
        "removed_unique": removed_unique,
        "added_unique": added_unique,
        "full_diff": full_diff,
    }


def format_inspect_output(info: dict[str, Any], *, include_full_diff: bool = False) -> str:
    lines = [
        f"Inspect: {info['record_id']} ({info['vendor_slug']})",
        f"  Prev archive: {info['prev_archive_url']}",
        f"  Curr archive: {info['curr_archive_url']}",
        f"  Lines: prev={info['prev_line_count']} curr={info['curr_line_count']} | "
        f"changed={info['changed_fraction']:.1%} layout={info['is_layout_change']} | "
        f"full_diff_chars={info['full_diff_chars']} (truncated_at_12k={info['diff_truncated']})",
        f"\n--- Unique REMOVED lines ({len(info['removed_unique'])}) ---",
        *(f"- {line}" for line in info["removed_unique"]),
        f"\n+++ Unique ADDED lines ({len(info['added_unique'])}) +++",
        *(f"+ {line}" for line in info["added_unique"]),
    ]
    if include_full_diff:
        lines.append("\n=== FULL UNCAPPED UNIFIED DIFF ===")
        lines.append(info["full_diff"])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    args = parse_args(argv)

    if args.command == "run":
        vendor_set = {v.strip() for v in args.vendors.split(",") if v.strip()} or None
        exit_code, _ = run_backfill(
            sources_file=args.sources_file,
            vendors=vendor_set,
            from_date=args.from_date,
            to_date=args.to_date,
            months=args.months,
            cadence=args.cadence,
            max_snapshots=args.max_snapshots,
            include_playwright=args.include_playwright,
            classify=args.classify,
            cache_dir=None if args.no_cache else args.cache_dir,
            output_dir=args.output_dir,
            request_delay=args.delay,
        )
        return exit_code

    if args.command == "evaluate":
        report = evaluate_review_csv(
            args.csv_path,
            jsonl_path=args.jsonl,
            vendor_months=args.vendor_months,
            export_verified_json=args.export_verified_json,
        )
        print(format_evaluation_report(report))
        if args.json_report is not None:
            args.json_report.parent.mkdir(parents=True, exist_ok=True)
            args.json_report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        return 0

    if args.command == "inspect":
        info = inspect_backfill_record(
            args.jsonl_path,
            args.record_id,
            cache_dir=args.cache_dir,
            css_selector=args.css_selector,
        )
        print(format_inspect_output(info, include_full_diff=args.full_diff))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
