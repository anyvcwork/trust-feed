#!/usr/bin/env python3
"""Subprocessor and Vendor Trust-Change Feed watcher.

Fetches active, non-gated vendor trust pages, normalizes text, detects diffs,
persists pending changes to Supabase, triggers the n8n classification webhook,
and exports delayed public JSON files for Cloudflare Pages.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup, Comment, NavigableString

DISCLAIMER = "Detected automatically. Verify at the source. Not legal advice."
MAX_DIFF_CHARS = 12_000
LAYOUT_CHANGE_THRESHOLD = 0.50
FAILURE_EXIT_THRESHOLD = 0.30
HTTP_TIMEOUT_SECONDS = 20.0
SLOW_SOURCE_SECONDS = 10.0
ROBOTS_TIMEOUT_SECONDS = 10.0
REQUEST_DELAY_SECONDS = 1.0
CONFIRM_FETCH_DELAY_SECONDS = 5.0
MAX_REDIRECTS = 5
STALE_PENDING_MINUTES = 30
STALE_PENDING_LIMIT = 20
DEFAULT_PUBLIC_DELAY_DAYS = 7
DRY_RUN_USER_AGENT = "TrustFeedDryRun/0.1"

FETCHABLE_METHODS = {"http", "playwright", "pdf"}
MIN_CONTENT_LINES = 5
BOT_CHALLENGE_MARKERS = (
    "just a moment",
    "checking your browser",
    "enable javascript and cookies to continue",
    "access denied",
)
SUBPROCESSOR_KEYWORDS = (
    "subprocessor",
    "sub-processor",
    "service provider",
)
STRIP_TAGS = (
    "script",
    "style",
    "noscript",
    "nav",
    "header",
    "footer",
    "svg",
    "template",
    "iframe",
)

# Short (<80 chars) lines consisting solely of a timestamp, copyright, or version stamp.
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_DATE_BODY = (
    rf"(?:\d{{4}}[-/.]\d{{1,2}}[-/.]\d{{1,2}}"
    rf"|\d{{1,2}}[-/.]\d{{1,2}}[-/.]\d{{2,4}}"
    rf"|{_MONTH}\s+\d{{1,2}},?\s+\d{{2,4}}"
    rf"|\d{{1,2}}\s+{_MONTH}\s+\d{{2,4}})"
    r"(?:\s+(?:at\s+)?\d{1,2}:\d{2}(?::\d{2})?(?:\s*(?:utc|gmt|[a-z]{2,4}))?)?"
)
_TIMESTAMP_ONLY_RE = re.compile(
    rf"^(?:last\s+(?:updated|modified|reviewed)|updated|modified|page\s+updated)"
    rf"\s*[:\-]?\s*(?:on\s+)?{_DATE_BODY}\.?$",
    re.IGNORECASE,
)
_COPYRIGHT_ONLY_RE = re.compile(
    r"^(?:copyright|\u00a9|\(c\))\b.*$",
    re.IGNORECASE,
)
_VERSION_ONLY_RE = re.compile(
    r"^(?:version|ver\.?|v)\s*\d+(?:\.\d+)*(?:[-+a-z0-9.]*)?$",
    re.IGNORECASE,
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

logger = logging.getLogger("trust_feed.watch")


class UnsafeUrlError(ValueError):
    """Raised when a URL fails HTTPS-only or private-network checks."""


class ExtractionError(RuntimeError):
    """Raised when page content cannot be extracted safely."""


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    # Prevent HTTP libraries from logging request headers or URLs with sensitive context.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def _is_disallowed_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        (not ip.is_global)
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_url(
    url: str,
    resolver: Callable[..., list[Any]] = socket.getaddrinfo,
) -> str:
    """Accept https URLs only and reject private or loopback destinations.

    Note: resolve-then-connect does not stop DNS rebinding, so this validator
    is for operator-controlled URLs only.
    """
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise UnsafeUrlError(f"Only https URLs are allowed (got scheme '{parsed.scheme}')")
    hostname = parsed.hostname
    if not hostname:
        raise UnsafeUrlError("URL is missing a hostname")

    host_lower = hostname.lower().rstrip(".")
    if host_lower == "localhost" or host_lower.endswith(".localhost") or host_lower.endswith(".local"):
        raise UnsafeUrlError(f"Blocked local hostname: {hostname}")

    # Reject decimal/hex integer IPv4 literals such as 2130706433 (127.0.0.1).
    if host_lower.isdigit() or (host_lower.startswith("0x") and all(c in "0123456789abcdef" for c in host_lower[2:])):
        try:
            int_val = int(host_lower, 0)
            if 0 <= int_val <= 0xFFFFFFFF:
                ip_from_int = str(ipaddress.IPv4Address(int_val))
                if _is_disallowed_ip(ip_from_int):
                    raise UnsafeUrlError(f"Blocked numeric IP literal: {hostname}")
        except ValueError:
            pass
        raise UnsafeUrlError(f"Blocked non-standard numeric hostname: {hostname}")

    # Direct IP literal check.
    parsed_ip = None
    try:
        parsed_ip = ipaddress.ip_address(host_lower)
    except ValueError:
        parsed_ip = None

    if parsed_ip is not None:
        if _is_disallowed_ip(str(parsed_ip)):
            raise UnsafeUrlError(f"Blocked private or non-public IP: {hostname}")
        return url

    try:
        infos = resolver(hostname, None)
    except OSError as exc:
        raise UnsafeUrlError(f"DNS resolution failed for {hostname}: {exc}") from exc

    if not infos:
        raise UnsafeUrlError(f"DNS resolution returned no addresses for {hostname}")

    for info in infos:
        ip_str = info[4][0]
        if _is_disallowed_ip(ip_str):
            raise UnsafeUrlError(f"Blocked private or non-public IP resolved for {hostname}")

    return url


class RateLimiter:
    """Enforces a minimum delay between outbound network requests."""

    def __init__(
        self,
        min_interval: float = REQUEST_DELAY_SECONDS,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.min_interval = min_interval
        self.sleep_fn = sleep_fn
        self.clock_fn = clock_fn
        self._last_request_at: float | None = None

    def wait(self) -> None:
        if self._last_request_at is not None and self.min_interval > 0:
            elapsed = self.clock_fn() - self._last_request_at
            remaining = self.min_interval - elapsed
            if remaining > 0:
                self.sleep_fn(remaining)
        self._last_request_at = self.clock_fn()


def safe_http_get(
    client: httpx.Client,
    url: str,
    *,
    user_agent: str,
    timeout: float,
    retries: int = 1,
    rate_limiter: RateLimiter | None = None,
    resolver: Callable[..., list[Any]] = socket.getaddrinfo,
) -> httpx.Response:
    """Perform a safe HTTPS GET validating every redirect hop, with optional retry."""
    last_exc: Exception | None = None
    attempts = 1 + max(0, retries)

    for attempt in range(attempts):
        current_url = url
        try:
            for _ in range(MAX_REDIRECTS + 1):
                validate_url(current_url, resolver=resolver)
                if rate_limiter is not None:
                    rate_limiter.wait()
                response = client.get(
                    current_url,
                    headers={"User-Agent": user_agent},
                    timeout=timeout,
                    follow_redirects=False,
                )
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        break
                    current_url = urljoin(current_url, location)
                    continue
                if response.status_code >= 500 and attempt < attempts - 1:
                    logger.warning(
                        "Transient HTTP %s for %s; retrying once",
                        response.status_code,
                        url,
                    )
                    break
                return response
            else:
                raise httpx.TooManyRedirects(f"Exceeded {MAX_REDIRECTS} redirects for {url}")
        except UnsafeUrlError:
            raise
        except httpx.HTTPError as exc:
            last_exc = exc
            if attempt < attempts - 1:
                logger.warning("Transient HTTP error for %s (%s); retrying once", url, type(exc).__name__)
                continue
            raise

    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"Failed to fetch {url}")


class RobotsCache:
    """Fetches and caches robots.txt per origin using httpx + RobotFileParser.parse."""

    def __init__(
        self,
        client: httpx.Client,
        user_agent: str,
        *,
        rate_limiter: RateLimiter | None = None,
        resolver: Callable[..., list[Any]] = socket.getaddrinfo,
    ) -> None:
        self.client = client
        self.user_agent = user_agent
        self.rate_limiter = rate_limiter
        self.resolver = resolver
        self._cache: dict[str, RobotFileParser | None] = {}

    def _load_origin(self, origin: str) -> RobotFileParser | None:
        if origin in self._cache:
            return self._cache[origin]

        robots_url = f"{origin}/robots.txt"
        try:
            resp = safe_http_get(
                self.client,
                robots_url,
                user_agent=self.user_agent,
                timeout=ROBOTS_TIMEOUT_SECONDS,
                retries=0,
                rate_limiter=self.rate_limiter,
                resolver=self.resolver,
            )
        except UnsafeUrlError:
            raise
        except Exception as exc:
            logger.warning("robots.txt fetch failed for %s (%s); allowing fetch", origin, type(exc).__name__)
            self._cache[origin] = None
            return None

        if resp.status_code == 200:
            parser = RobotFileParser()
            parser.parse(resp.text.splitlines())
            self._cache[origin] = parser
            return parser

        if resp.status_code == 404:
            self._cache[origin] = None
            return None

        logger.warning(
            "robots.txt returned HTTP %s for %s; allowing fetch",
            resp.status_code,
            origin,
        )
        self._cache[origin] = None
        return None

    def is_allowed(self, url: str) -> bool:
        validate_url(url, resolver=self.resolver)
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        parser = self._load_origin(origin)
        if parser is None:
            return True
        return parser.can_fetch(self.user_agent, url)


def _is_boilerplate_stamp(line: str) -> bool:
    """Return True only for short (<80 chars) lines that are purely a stamp."""
    if len(line) >= 80:
        return False
    return bool(
        _TIMESTAMP_ONLY_RE.match(line)
        or _COPYRIGHT_ONLY_RE.match(line)
        or _VERSION_ONLY_RE.match(line)
    )


def normalize_lines(raw_text: str) -> str:
    """Strip control chars, collapse whitespace per line, and drop stamp-only short lines."""
    cleaned_text = _CONTROL_CHARS_RE.sub("", raw_text)
    out: list[str] = []
    for raw_line in cleaned_text.splitlines():
        line = " ".join(raw_line.split()).strip()
        if not line:
            continue
        if _is_boilerplate_stamp(line):
            continue
        out.append(line)
    return "\n".join(out)


def _collapse_inline(text: str) -> str:
    return " ".join(text.split()).strip()


def normalize_html(html: str, css_selector: str | None = None) -> str:
    """Strip noise tags, render table rows as ' | '-joined lines, and normalize text."""
    soup = BeautifulSoup(html, "html.parser")

    if css_selector:
        matched = soup.select(css_selector)
        if not matched:
            raise ExtractionError(f"css_selector matched no elements: {css_selector}")
        container = BeautifulSoup("<div></div>", "html.parser").div
        assert container is not None
        for node in matched:
            container.append(node)
        root = container
    else:
        root = soup.body if soup.body is not None else soup

    for comment in root.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()

    for tag in root.find_all(STRIP_TAGS):
        tag.decompose()

    # Render each <tr> as a single line with cells joined by " | ".
    # Process in reverse document order so nested tables resolve cleanly.
    rows = list(root.find_all("tr"))
    for tr in reversed(rows):
        cells = tr.find_all(["th", "td"], recursive=False)
        if not cells:
            cells = tr.find_all(["th", "td"])
        cell_texts = [_collapse_inline(cell.get_text(" ", strip=True)) for cell in cells]
        cell_texts = [c for c in cell_texts if c]
        if cell_texts:
            tr.replace_with(NavigableString("\n" + " | ".join(cell_texts) + "\n"))
        else:
            tr.decompose()

    # Insert line breaks around block elements so non-table content keeps clean line boundaries.
    block_tags = ("p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "br", "section", "article", "dt", "dd")
    for tag in root.find_all(block_tags):
        if tag.name == "br":
            tag.replace_with(NavigableString("\n"))
        else:
            tag.insert_before(NavigableString("\n"))
            tag.insert_after(NavigableString("\n"))

    raw_text = root.get_text(" ")
    return normalize_lines(raw_text)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validate_extracted_content(text: str, kind: str | None = None) -> None:
    """Sanity-check extracted text before storing a baseline or computing a diff."""
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) < MIN_CONTENT_LINES:
        raise ExtractionError(
            f"Extracted content failed sanity check: only {len(lines)} lines (minimum {MIN_CONTENT_LINES})"
        )

    lowered = text.lower()
    for marker in BOT_CHALLENGE_MARKERS:
        if marker in lowered:
            raise ExtractionError(
                f"Extracted content failed sanity check: detected bot-challenge/block marker '{marker}'"
            )

    if (kind or "").lower() == "subprocessors":
        if not any(kw in lowered for kw in SUBPROCESSOR_KEYWORDS):
            raise ExtractionError(
                "Extracted content failed sanity check: subprocessor page missing expected keywords"
            )


def compute_diff(old_text: str, new_text: str, max_chars: int = MAX_DIFF_CHARS) -> tuple[str, float, bool]:
    """Build a unified diff (context n=1) capped at max_chars and detect layout changes."""
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()

    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile="previous",
            tofile="current",
            lineterm="",
            n=1,
        )
    )
    diff_text = "\n".join(diff_lines)
    if len(diff_text) > max_chars:
        diff_text = diff_text[:max_chars]

    ratio = difflib.SequenceMatcher(None, old_lines, new_lines).ratio()
    changed_fraction = 1.0 - ratio
    is_layout_change = changed_fraction > LAYOUT_CHANGE_THRESHOLD
    return diff_text, changed_fraction, is_layout_change


def _extract_pdf_bytes(pdf_bytes: bytes) -> str:
    """Extract normalized text from PDF bytes using pdftotext."""
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp.write(pdf_bytes)
            tmp_path = tmp.name

        try:
            result = subprocess.run(
                ["pdftotext", "-layout", tmp_path, "-"],
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
        except FileNotFoundError as exc:
            raise ExtractionError(
                "pdftotext is not installed on PATH (required for PDF sources)"
            ) from exc
        return normalize_lines(result.stdout)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _is_pdf_response(resp: httpx.Response) -> bool:
    content_type = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type == "application/pdf":
        return True
    return resp.content.lstrip()[:5] == b"%PDF-"


def fetch_http(
    client: httpx.Client,
    url: str,
    *,
    user_agent: str,
    css_selector: str | None = None,
    rate_limiter: RateLimiter | None = None,
    resolver: Callable[..., list[Any]] = socket.getaddrinfo,
) -> str:
    resp = safe_http_get(
        client,
        url,
        user_agent=user_agent,
        timeout=HTTP_TIMEOUT_SECONDS,
        retries=1,
        rate_limiter=rate_limiter,
        resolver=resolver,
    )
    resp.raise_for_status()

    if _is_pdf_response(resp):
        logger.warning(
            "URL %s returned a PDF under fetch_method=http; extracting via pdftotext (consider setting fetch_method='pdf')",
            url,
        )
        return _extract_pdf_bytes(resp.content)

    content_type = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type and not (
        content_type.startswith("text/")
        or content_type in ("application/xhtml+xml", "application/xml", "application/json")
        or content_type.endswith("+xml")
    ):
        raise ExtractionError(f"Unsupported binary content-type '{content_type}' for {url}")
    if b"\x00" in resp.content[:8192]:
        raise ExtractionError(f"Unexpected binary/NUL payload returned by {url}")

    return normalize_html(resp.text, css_selector=css_selector)


def fetch_playwright(
    url: str,
    *,
    user_agent: str,
    css_selector: str | None = None,
    rate_limiter: RateLimiter | None = None,
    resolver: Callable[..., list[Any]] = socket.getaddrinfo,
) -> str:
    validate_url(url, resolver=resolver)
    if rate_limiter is not None:
        rate_limiter.wait()

    # Lazy import so Playwright is only required when fetch_method == 'playwright'.
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(user_agent=user_agent)
            page = context.new_page()
            response = page.goto(url, wait_until="domcontentloaded", timeout=int(HTTP_TIMEOUT_SECONDS * 1000))
            if response is not None and response.status in (403, 429, 503):
                raise ExtractionError(f"Playwright received HTTP {response.status} for {url}")
            if response is not None and response.status >= 400:
                raise ExtractionError(f"Playwright received HTTP {response.status} for {url}")
            try:
                page.wait_for_load_state("networkidle", timeout=5000)
            except PlaywrightTimeoutError:
                pass
            validate_url(page.url, resolver=resolver)
            html = page.content()
        finally:
            browser.close()

    return normalize_html(html, css_selector=css_selector)


def fetch_pdf(
    client: httpx.Client,
    url: str,
    *,
    user_agent: str,
    rate_limiter: RateLimiter | None = None,
    resolver: Callable[..., list[Any]] = socket.getaddrinfo,
) -> str:
    resp = safe_http_get(
        client,
        url,
        user_agent=user_agent,
        timeout=HTTP_TIMEOUT_SECONDS,
        retries=1,
        rate_limiter=rate_limiter,
        resolver=resolver,
    )
    resp.raise_for_status()
    return _extract_pdf_bytes(resp.content)


class SupabaseClient:
    """Thin REST client for Supabase using only the apikey header (no Authorization)."""

    def __init__(self, base_url: str, secret_key: str, client: httpx.Client | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self._secret_key = secret_key
        self._owns_client = client is None
        self.client = client if client is not None else httpx.Client(timeout=20.0)

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        # Rule: Supabase secret key goes ONLY in the apikey header, never Authorization.
        headers = {
            "apikey": self._secret_key,
            "Content-Type": "application/json",
        }
        if extra:
            headers.update(extra)
        return headers

    def _raise_for_status(self, resp: httpx.Response) -> None:
        if resp.is_error:
            detail = ""
            try:
                body = resp.json()
                if isinstance(body, dict):
                    code = body.get("code") or ""
                    msg = body.get("message") or ""
                    detail = f" code={code} message={str(msg)[:200]}"
            except ValueError:
                detail = f" body={resp.text[:200]}"
            logger.error("Supabase HTTP %s on %s%s", resp.status_code, resp.request.url.path, detail)
            resp.raise_for_status()

    def load_active_sources(self) -> list[dict[str, Any]]:
        url = f"{self.base_url}/rest/v1/vendor_sources"
        params = {
            "select": (
                "id,vendor_id,kind,url,fetch_method,css_selector,is_gated,is_active,"
                "last_hash,last_text,last_checked_at,consecutive_failures,"
                "vendors!inner(id,slug,name,is_active)"
            ),
            "is_active": "eq.true",
            "is_gated": "eq.false",
            "vendors.is_active": "eq.true",
            "order": "last_checked_at.asc.nullsfirst",
        }
        resp = self.client.get(url, headers=self._headers(), params=params)
        self._raise_for_status(resp)
        return resp.json()

    def has_playwright_sources(self) -> bool:
        url = f"{self.base_url}/rest/v1/vendor_sources"
        params = {
            "select": "id,vendors!inner(id)",
            "is_active": "eq.true",
            "is_gated": "eq.false",
            "fetch_method": "eq.playwright",
            "vendors.is_active": "eq.true",
            "limit": "1",
        }
        resp = self.client.get(url, headers=self._headers(), params=params)
        self._raise_for_status(resp)
        return len(resp.json()) > 0

    def get_stale_pending_changes(
        self,
        older_than_iso: str,
        limit: int = STALE_PENDING_LIMIT,
    ) -> list[dict[str, Any]]:
        url = f"{self.base_url}/rest/v1/change_logs"
        params = {
            "select": "id,source_url,raw_diff,detected_at,vendors!inner(slug)",
            "verdict": "eq.pending",
            "detected_at": f"lt.{older_than_iso}",
            "order": "detected_at.asc",
            "limit": str(limit),
        }
        resp = self.client.get(url, headers=self._headers(), params=params)
        self._raise_for_status(resp)
        return resp.json()

    def insert_change_log(self, payload: dict[str, Any]) -> tuple[int | None, bool]:
        """Insert a change_logs row. Returns (change_log_id, already_existed)."""
        url = f"{self.base_url}/rest/v1/change_logs"
        resp = self.client.post(
            url,
            headers=self._headers({"Prefer": "return=representation"}),
            json=payload,
        )
        if resp.status_code == 409:
            return None, True
        self._raise_for_status(resp)
        rows = resp.json()
        if isinstance(rows, list) and rows:
            return int(rows[0]["id"]), False
        if isinstance(rows, dict) and "id" in rows:
            return int(rows["id"]), False
        raise RuntimeError("Supabase insert_change_log returned no row id")

    def update_vendor_source(self, source_id: str, fields: dict[str, Any]) -> None:
        url = f"{self.base_url}/rest/v1/vendor_sources"
        resp = self.client.patch(
            url,
            headers=self._headers({"Prefer": "return=minimal"}),
            params={"id": f"eq.{source_id}"},
            json=fields,
        )
        self._raise_for_status(resp)

    def load_public_vendors(self) -> list[dict[str, Any]]:
        url = f"{self.base_url}/rest/v1/vendors"
        params = {
            "select": "slug,name,category,website,seed_rank,subprocessors,certifications,data_regions,last_change_at",
            "is_active": "eq.true",
            "order": "seed_rank.asc.nullslast,name.asc",
        }
        resp = self.client.get(url, headers=self._headers(), params=params)
        resp.raise_for_status()
        return resp.json()

    def load_public_changes(self, cutoff_iso: str) -> list[dict[str, Any]]:
        url = f"{self.base_url}/rest/v1/change_logs"
        params = {
            "select": (
                "id,source_url,detected_at,change_type,confidence,summary,"
                "evidence,entities,effective_date,vendors!inner(slug,name)"
            ),
            "verdict": "eq.verified",
            "detected_at": f"lte.{cutoff_iso}",
            "order": "detected_at.desc",
            "limit": "200",
        }
        resp = self.client.get(url, headers=self._headers(), params=params)
        resp.raise_for_status()
        rows = resp.json()
        out: list[dict[str, Any]] = []
        for row in rows:
            vendor = row.get("vendors") or {}
            out.append(
                {
                    "id": row["id"],
                    "vendor_slug": vendor.get("slug"),
                    "vendor_name": vendor.get("name"),
                    "source_url": row.get("source_url"),
                    "detected_at": row.get("detected_at"),
                    "change_type": row.get("change_type"),
                    "confidence": row.get("confidence"),
                    "summary": row.get("summary"),
                    "evidence": row.get("evidence"),
                    "entities": row.get("entities") or [],
                    "effective_date": row.get("effective_date"),
                }
            )
        return out


def post_n8n_webhook(
    client: httpx.Client,
    webhook_url: str,
    webhook_secret: str | None,
    payload: dict[str, Any],
) -> bool:
    """POST change payload to n8n webhook. Never raises; returns True on 2xx."""
    headers = {"Content-Type": "application/json"}
    if webhook_secret:
        headers["X-Webhook-Secret"] = webhook_secret
    try:
        resp = client.post(webhook_url, headers=headers, json=payload, timeout=20.0)
        resp.raise_for_status()
        return True
    except Exception as exc:
        logger.warning(
            "Webhook POST failed for vendor=%s change_log_id=%s (%s)",
            payload.get("vendor_slug"),
            payload.get("change_log_id"),
            type(exc).__name__,
        )
        return False


def retry_stale_pending(
    db: SupabaseClient,
    webhook_client: httpx.Client,
    webhook_url: str | None,
    webhook_secret: str | None,
    *,
    now: datetime | None = None,
) -> int:
    """Re-POST pending change_logs older than 30 minutes (max 20). Never fails the run."""
    if not webhook_url:
        return 0

    current_time = now or datetime.now(timezone.utc)
    cutoff = (current_time - timedelta(minutes=STALE_PENDING_MINUTES)).isoformat()

    try:
        stale_rows = db.get_stale_pending_changes(cutoff, limit=STALE_PENDING_LIMIT)
    except Exception as exc:
        logger.warning("Could not query stale pending rows (%s); continuing", type(exc).__name__)
        return 0

    retried = 0
    for row in stale_rows:
        vendor = row.get("vendors") or {}
        payload = {
            "change_log_id": row["id"],
            "vendor_slug": vendor.get("slug", ""),
            "source_url": row.get("source_url") or "",
            "diff": row.get("raw_diff") or "",
        }
        if post_n8n_webhook(webhook_client, webhook_url, webhook_secret, payload):
            retried += 1

    if stale_rows:
        logger.info("Retried %d/%d stale pending change_logs", retried, len(stale_rows))
    return retried


def load_local_state(state_path: Path | None) -> dict[str, dict[str, Any]]:
    if state_path is None or not state_path.exists():
        return {}
    with state_path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        return {}
    return data


def save_local_state(state_path: Path | None, state: dict[str, dict[str, Any]]) -> None:
    if state_path is None:
        return
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(state_path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
        fh.write("\n")
    tmp_path.replace(state_path)


def _write_json_if_changed(path: Path, payload: dict[str, Any]) -> bool:
    """Write JSON only when data differs, ignoring generated_at."""
    path.parent.mkdir(parents=True, exist_ok=True)
    new_comparable = {k: v for k, v in payload.items() if k != "generated_at"}

    if path.exists():
        try:
            with path.open("r", encoding="utf-8") as fh:
                existing = json.load(fh)
            existing_comparable = {k: v for k, v in existing.items() if k != "generated_at"}
            if existing_comparable == new_comparable:
                return False
        except (OSError, ValueError):
            pass

    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    tmp_path.replace(path)
    return True


def export_public_data(
    db: SupabaseClient,
    output_dir: Path,
    *,
    public_delay_days: int = DEFAULT_PUBLIC_DELAY_DAYS,
    now: datetime | None = None,
) -> dict[str, bool]:
    """Export delayed public JSON files for Cloudflare Pages."""
    current_time = now or datetime.now(timezone.utc)
    cutoff_iso = (current_time - timedelta(days=max(0, public_delay_days))).isoformat()
    generated_at = current_time.isoformat()

    vendors = db.load_public_vendors()
    changes = db.load_public_changes(cutoff_iso)

    # Guarantee raw_diff is never present in public exports.
    for change in changes:
        change.pop("raw_diff", None)

    vendors_payload = {
        "generated_at": generated_at,
        "disclaimer": DISCLAIMER,
        "vendors": vendors,
    }
    changes_payload = {
        "generated_at": generated_at,
        "disclaimer": DISCLAIMER,
        "public_delay_days": max(0, public_delay_days),
        "changes": changes,
    }

    vendors_written = _write_json_if_changed(output_dir / "vendors.json", vendors_payload)
    changes_written = _write_json_if_changed(output_dir / "changes.json", changes_payload)
    return {"vendors_written": vendors_written, "changes_written": changes_written}


def load_sources_from_file(path: Path) -> list[dict[str, Any]]:
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict) and "sources" in data:
        return list(data["sources"])
    if isinstance(data, list):
        return data
    raise ValueError("sources file must contain a JSON list or an object with a 'sources' key")


def _extract_vendor_slug(source: dict[str, Any]) -> str:
    vendor = source.get("vendors")
    if isinstance(vendor, dict) and vendor.get("slug"):
        return str(vendor["slug"])
    if source.get("vendor_slug"):
        return str(source["vendor_slug"])
    return "unknown"


def run_watch(
    *,
    dry_run: bool = True,
    sources_file: Path | None = None,
    state_file: Path | None = None,
    output_dir: Path = Path("site/data"),
    user_agent: str | None = None,
    public_delay_days: int | None = None,
    db: SupabaseClient | None = None,
    http_client: httpx.Client | None = None,
    webhook_client: httpx.Client | None = None,
    webhook_url: str | None = None,
    webhook_secret: str | None = None,
    playwright_fetcher: Callable[..., str] | None = None,
    pdf_fetcher: Callable[..., str] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    resolver: Callable[..., list[Any]] = socket.getaddrinfo,
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> tuple[int, dict[str, Any]]:
    """Execute one watcher pass. Returns (exit_code, run_summary)."""
    resolved_ua = (user_agent if user_agent is not None else os.environ.get("SCRAPER_USER_AGENT", "")).strip()
    if not resolved_ua:
        if not dry_run:
            raise RuntimeError(
                "SCRAPER_USER_AGENT must be set with a real contact address for live runs."
            )
        resolved_ua = DRY_RUN_USER_AGENT

    if public_delay_days is None:
        raw_delay = os.environ.get("PUBLIC_DELAY_DAYS", str(DEFAULT_PUBLIC_DELAY_DAYS))
        public_delay_days = int(raw_delay)

    resolved_webhook_url = (
        webhook_url if webhook_url is not None else os.environ.get("N8N_WEBHOOK_URL", "")
    ).strip() or None
    resolved_webhook_secret = (
        webhook_secret if webhook_secret is not None else os.environ.get("N8N_WEBHOOK_SECRET", "")
    ).strip() or None

    owns_db = False
    if db is None and sources_file is None:
        supabase_url = os.environ.get("SUPABASE_URL", "").strip()
        supabase_secret = os.environ.get("SUPABASE_SECRET_KEY", "").strip()
        if not supabase_url or not supabase_secret:
            raise RuntimeError(
                "SUPABASE_URL and SUPABASE_SECRET_KEY must be set when --sources-file is not provided."
            )
        db = SupabaseClient(supabase_url, supabase_secret)
        owns_db = True

    owns_http = http_client is None
    fetch_client = http_client if http_client is not None else httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)
    owns_webhook = webhook_client is None
    hook_client = webhook_client if webhook_client is not None else httpx.Client(timeout=20.0)

    pw_fetch = playwright_fetcher or fetch_playwright
    pdf_fetch = pdf_fetcher or fetch_pdf

    rate_limiter = RateLimiter(
        min_interval=REQUEST_DELAY_SECONDS,
        sleep_fn=sleep_fn,
        clock_fn=clock_fn,
    )
    robots = RobotsCache(
        fetch_client,
        resolved_ua,
        rate_limiter=rate_limiter,
        resolver=resolver,
    )

    summary: dict[str, Any] = {
        "dry_run": dry_run,
        "attempted": 0,
        "succeeded": 0,
        "failed": 0,
        "baselines": 0,
        "unchanged": 0,
        "flaps": 0,
        "flap_details": [],
        "changes": 0,
        "layout_changes": 0,
        "stale_retried": 0,
        "timings": [],
        "skipped": [],
        "errors": [],
    }

    try:
        # 1. Retry stale pending rows at the start of every live run.
        if not dry_run and db is not None:
            summary["stale_retried"] = retry_stale_pending(
                db,
                hook_client,
                resolved_webhook_url,
                resolved_webhook_secret,
                now=now_fn(),
            )

        # 2. Load sources.
        if sources_file is not None:
            sources = load_sources_from_file(sources_file)
        else:
            assert db is not None
            sources = db.load_active_sources()

        local_state = load_local_state(state_file)
        seen_urls: set[str] = set()

        for source in sources:
            url = str(source.get("url") or "").strip()
            vendor_slug = _extract_vendor_slug(source)
            source_id = source.get("id")
            state_key = str(source_id or url)
            fetch_method = str(source.get("fetch_method") or "http").lower()

            if source.get("is_gated"):
                summary["skipped"].append({"url": url, "vendor_slug": vendor_slug, "reason": "gated"})
                continue

            if source.get("is_active") is False:
                summary["skipped"].append({"url": url, "vendor_slug": vendor_slug, "reason": "inactive"})
                continue

            if fetch_method not in FETCHABLE_METHODS:
                summary["skipped"].append(
                    {"url": url, "vendor_slug": vendor_slug, "reason": f"unsupported_method:{fetch_method}"}
                )
                continue

            if url in seen_urls:
                summary["skipped"].append({"url": url, "vendor_slug": vendor_slug, "reason": "duplicate_url"})
                continue
            seen_urls.add(url)

            # URL safety check before robots.txt or fetch.
            try:
                validate_url(url, resolver=resolver)
            except UnsafeUrlError as exc:
                logger.warning("Skipping unsafe URL %s: %s", url, exc)
                summary["skipped"].append({"url": url, "vendor_slug": vendor_slug, "reason": "unsafe_url"})
                continue

            # Polite robots.txt check. Disallowed URLs are skipped and do not count as failures.
            if not robots.is_allowed(url):
                logger.info("Skipping %s (%s): disallowed by robots.txt", vendor_slug, url)
                summary["skipped"].append({"url": url, "vendor_slug": vendor_slug, "reason": "robots_disallowed"})
                continue

            summary["attempted"] += 1
            now_iso = now_fn().isoformat()

            # Fill missing baseline from --state-file when provided.
            last_hash = source.get("last_hash")
            last_text = source.get("last_text")
            if not last_hash and state_key in local_state:
                last_hash = local_state[state_key].get("last_hash")
                last_text = local_state[state_key].get("last_text")

            fetch_start = clock_fn()
            fetch_duration_s: float | None = None
            try:
                css_selector = source.get("css_selector") or None

                def _fetch_once() -> str:
                    if fetch_method == "http":
                        return fetch_http(
                            fetch_client,
                            url,
                            user_agent=resolved_ua,
                            css_selector=css_selector,
                            rate_limiter=rate_limiter,
                            resolver=resolver,
                        )
                    if fetch_method == "playwright":
                        return pw_fetch(
                            url,
                            user_agent=resolved_ua,
                            css_selector=css_selector,
                            rate_limiter=rate_limiter,
                            resolver=resolver,
                        )
                    if fetch_method == "pdf":
                        return pdf_fetch(
                            fetch_client,
                            url,
                            user_agent=resolved_ua,
                            rate_limiter=rate_limiter,
                            resolver=resolver,
                        )
                    raise ExtractionError(f"Unsupported fetch_method: {fetch_method}")

                normalized_text = _fetch_once()

                fetch_duration_s = round(max(0.0, clock_fn() - fetch_start), 3)
                if fetch_duration_s > SLOW_SOURCE_SECONDS:
                    logger.warning(
                        "Slow source %s (%s): fetch took %.2fs (> %.0fs)",
                        vendor_slug,
                        url,
                        fetch_duration_s,
                        SLOW_SOURCE_SECONDS,
                    )

                validate_extracted_content(normalized_text, kind=source.get("kind"))

                new_hash = sha256_text(normalized_text)

                if not last_hash:
                    # First sight: store baseline and raise NO change.
                    summary["baselines"] += 1
                    logger.info("Baseline recorded for %s (%s)", vendor_slug, url)
                    if not dry_run and db is not None and source_id:
                        db.update_vendor_source(
                            str(source_id),
                            {
                                "last_hash": new_hash,
                                "last_text": normalized_text,
                                "last_checked_at": now_iso,
                                "consecutive_failures": 0,
                            },
                        )
                    local_state[state_key] = {
                        "url": url,
                        "vendor_slug": vendor_slug,
                        "last_hash": new_hash,
                        "last_text": normalized_text,
                        "last_checked_at": now_iso,
                    }
                elif new_hash == last_hash:
                    summary["unchanged"] += 1
                    if not dry_run and db is not None and source_id:
                        db.update_vendor_source(
                            str(source_id),
                            {
                                "last_checked_at": now_iso,
                                "consecutive_failures": 0,
                            },
                        )
                    if state_key in local_state:
                        local_state[state_key]["last_checked_at"] = now_iso
                else:
                    # Two-fetch confirmation to filter transient CDN variants and partial deploys.
                    if CONFIRM_FETCH_DELAY_SECONDS > 0:
                        sleep_fn(CONFIRM_FETCH_DELAY_SECONDS)
                    confirm_text = _fetch_once()
                    validate_extracted_content(confirm_text, kind=source.get("kind"))
                    confirm_hash = sha256_text(confirm_text)

                    if confirm_hash != new_hash:
                        reverted = confirm_hash == last_hash
                        summary["flaps"] += 1
                        summary["flap_details"].append(
                            {
                                "url": url,
                                "vendor_slug": vendor_slug,
                                "reverted_to_baseline": reverted,
                            }
                        )
                        logger.warning(
                            "Flap detected for %s (%s): %s; skipping change log",
                            vendor_slug,
                            url,
                            "reverted to baseline on second fetch"
                            if reverted
                            else "unstable hash across two consecutive fetches",
                        )
                        if not dry_run and db is not None and source_id:
                            db.update_vendor_source(
                                str(source_id),
                                {
                                    "last_checked_at": now_iso,
                                    "consecutive_failures": 0,
                                },
                            )
                        if state_key in local_state:
                            local_state[state_key]["last_checked_at"] = now_iso
                        summary["succeeded"] += 1
                        summary["timings"].append(
                            {
                                "vendor_slug": vendor_slug,
                                "url": url,
                                "duration_s": fetch_duration_s,
                                "status": "flap",
                            }
                        )
                        continue

                    diff_text, changed_fraction, is_layout_change = compute_diff(
                        last_text or "",
                        normalized_text,
                        max_chars=MAX_DIFF_CHARS,
                    )
                    summary["changes"] += 1
                    if is_layout_change:
                        summary["layout_changes"] += 1

                    if dry_run:
                        tag = " [probable layout change]" if is_layout_change else ""
                        print(f"\n=== DRY-RUN DIFF: {vendor_slug} ({url}){tag} ===")
                        print(diff_text)
                    else:
                        if db is not None and source_id:
                            if is_layout_change:
                                log_payload: dict[str, Any] = {
                                    "vendor_id": source["vendor_id"],
                                    "source_id": source_id,
                                    "source_url": url,
                                    "verdict": "needs_review",
                                    "change_type": "other",
                                    "summary": (
                                        f"Probable layout change ({changed_fraction:.0%} of lines changed). "
                                        "Review manually."
                                    ),
                                    "old_hash": last_hash,
                                    "new_hash": new_hash,
                                    "raw_diff": diff_text,
                                }
                            else:
                                log_payload = {
                                    "vendor_id": source["vendor_id"],
                                    "source_id": source_id,
                                    "source_url": url,
                                    "verdict": "pending",
                                    "old_hash": last_hash,
                                    "new_hash": new_hash,
                                    "raw_diff": diff_text,
                                }

                            # Write order: insert change_logs FIRST, then update vendor_sources.
                            change_log_id, already_existed = db.insert_change_log(log_payload)
                            db.update_vendor_source(
                                str(source_id),
                                {
                                    "last_hash": new_hash,
                                    "last_text": normalized_text,
                                    "last_checked_at": now_iso,
                                    "last_changed_at": now_iso,
                                    "consecutive_failures": 0,
                                },
                            )

                            if is_layout_change:
                                logger.warning(
                                    "Probable layout change for %s (%s); recorded as needs_review and skipped webhook",
                                    vendor_slug,
                                    url,
                                )
                            elif not already_existed and change_log_id is not None:
                                if resolved_webhook_url:
                                    post_n8n_webhook(
                                        hook_client,
                                        resolved_webhook_url,
                                        resolved_webhook_secret,
                                        {
                                            "change_log_id": change_log_id,
                                            "vendor_slug": vendor_slug,
                                            "source_url": url,
                                            "diff": diff_text,
                                        },
                                    )
                                else:
                                    print(f"\n=== DIFF (no webhook configured): {vendor_slug} ({url}) ===")
                                    print(diff_text)
                        else:
                            print(f"\n=== DIFF: {vendor_slug} ({url}) ===")
                            print(diff_text)

                    local_state[state_key] = {
                        "url": url,
                        "vendor_slug": vendor_slug,
                        "last_hash": new_hash,
                        "last_text": normalized_text,
                        "last_checked_at": now_iso,
                    }

                summary["succeeded"] += 1
                summary["timings"].append(
                    {
                        "vendor_slug": vendor_slug,
                        "url": url,
                        "duration_s": fetch_duration_s,
                        "status": "ok",
                    }
                )
            except Exception as exc:
                if fetch_duration_s is None:
                    fetch_duration_s = round(max(0.0, clock_fn() - fetch_start), 3)
                    if fetch_duration_s > SLOW_SOURCE_SECONDS:
                        logger.warning(
                            "Slow source %s (%s): fetch took %.2fs (> %.0fs)",
                            vendor_slug,
                            url,
                            fetch_duration_s,
                            SLOW_SOURCE_SECONDS,
                        )
                summary["timings"].append(
                    {
                        "vendor_slug": vendor_slug,
                        "url": url,
                        "duration_s": fetch_duration_s,
                        "status": "failed",
                    }
                )
                summary["failed"] += 1
                summary["errors"].append(
                    {"url": url, "vendor_slug": vendor_slug, "error": f"{type(exc).__name__}: {exc}"}
                )
                logger.error("Failed source %s (%s): %s: %s", vendor_slug, url, type(exc).__name__, exc)
                if not dry_run and db is not None and source_id:
                    next_failures = int(source.get("consecutive_failures") or 0) + 1
                    try:
                        db.update_vendor_source(
                            str(source_id),
                            {
                                "consecutive_failures": next_failures,
                                "last_checked_at": now_iso,
                            },
                        )
                    except Exception as update_exc:
                        logger.warning(
                            "Could not increment consecutive_failures for %s (%s)",
                            vendor_slug,
                            type(update_exc).__name__,
                        )

        save_local_state(state_file, local_state)

        # 3. Export delayed public JSON files on live runs with Supabase.
        if not dry_run and db is not None:
            summary["export"] = export_public_data(
                db,
                output_dir,
                public_delay_days=public_delay_days,
                now=now_fn(),
            )

        attempted = summary["attempted"]
        failed = summary["failed"]
        failure_rate = (failed / attempted) if attempted > 0 else 0.0
        summary["failure_rate"] = round(failure_rate, 4)
        exit_code = 1 if (attempted > 0 and failure_rate > FAILURE_EXIT_THRESHOLD) else 0
        timings_str = ", ".join(
            f"{t['vendor_slug']}={t['duration_s']:.2f}s({t['status']})"
            for t in summary["timings"]
        )
        logger.info(
            "Run complete: attempted=%d succeeded=%d failed=%d changes=%d flaps=%d skipped=%d exit=%d%s",
            attempted,
            summary["succeeded"],
            failed,
            summary["changes"],
            summary["flaps"],
            len(summary["skipped"]),
            exit_code,
            f" timings=[{timings_str}]" if timings_str else "",
        )
        return exit_code, summary
    finally:
        if owns_http:
            fetch_client.close()
        if owns_webhook:
            hook_client.close()
        if owns_db and db is not None:
            db.close()


def check_playwright_needed(sources_file: Path | None = None) -> bool:
    """Return True if any active, non-gated source requires fetch_method = playwright."""
    if sources_file is not None:
        sources = load_sources_from_file(sources_file)
        return any(
            not s.get("is_gated")
            and s.get("is_active", True)
            and str(s.get("fetch_method") or "").lower() == "playwright"
            for s in sources
        )

    supabase_url = os.environ.get("SUPABASE_URL", "").strip()
    supabase_secret = os.environ.get("SUPABASE_SECRET_KEY", "").strip()
    if not supabase_url or not supabase_secret:
        return False
    db = SupabaseClient(supabase_url, supabase_secret)
    try:
        return db.has_playwright_sources()
    finally:
        db.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Watch vendor trust pages for subprocessor and compliance changes."
    )
    parser.add_argument(
        "--dry-run",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Run without writing to Supabase or posting webhooks (default: enabled). Use --no-dry-run for live runs.",
    )
    parser.add_argument(
        "--sources-file",
        type=Path,
        default=None,
        help="Path to a local JSON file of sources (no Supabase secret key needed).",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=None,
        help="Path to a local JSON file to persist baselines across dry runs.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("site/data"),
        help="Directory for exported public JSON files (default: site/data).",
    )
    parser.add_argument(
        "--check-playwright",
        action="store_true",
        help="Print 'true' if any active non-gated source uses fetch_method=playwright, else 'false'.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    args = parse_args(argv)

    if args.check_playwright:
        needed = check_playwright_needed(sources_file=args.sources_file)
        print("true" if needed else "false")
        return 0

    exit_code, _ = run_watch(
        dry_run=args.dry_run,
        sources_file=args.sources_file,
        state_file=args.state_file,
        output_dir=args.output_dir,
    )
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
