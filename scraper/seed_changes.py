#!/usr/bin/env python3
"""Idempotently seed human-verified historical backfill changes into Supabase.

Loads exported changes from backfill.py evaluate (--export-verified-json),
resolves vendor_id and source_id in Supabase, skips any row already present
(matching on vendor_id + detected_at + source_url or HTTP 409 unique conflict),
inserts verified change_logs rows with notified_at already set (so live alerts
never re-fire on historical backfill), updates vendors.last_change_at when
newer, and optionally re-exports site/data/*.json.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scraper.watch import (
    DEFAULT_PUBLIC_DELAY_DAYS,
    SupabaseClient,
    configure_logging,
    export_public_data,
)

logger = logging.getLogger("trust_feed.seed_changes")


class SeedSupabaseClient(SupabaseClient):
    """Extends SupabaseClient with idempotent historical seeding helpers."""

    def load_vendors_index(self) -> dict[str, dict[str, Any]]:
        url = f"{self.base_url}/rest/v1/vendors"
        params = {"select": "id,slug,name,last_change_at"}
        resp = self.client.get(url, headers=self._headers(), params=params)
        self._raise_for_status(resp)
        return {str(row["slug"]): row for row in resp.json() if row.get("slug")}

    def load_sources_index(self) -> list[dict[str, Any]]:
        url = f"{self.base_url}/rest/v1/vendor_sources"
        params = {"select": "id,vendor_id,url,kind"}
        resp = self.client.get(url, headers=self._headers(), params=params)
        self._raise_for_status(resp)
        return resp.json()

    def load_existing_change_keys(self) -> set[tuple[str, str, str]]:
        """Fetch existing (vendor_id, detected_at_iso_prefix, source_url) tuples for dedup."""
        url = f"{self.base_url}/rest/v1/change_logs"
        params = {"select": "vendor_id,detected_at,source_url", "limit": "5000"}
        resp = self.client.get(url, headers=self._headers(), params=params)
        self._raise_for_status(resp)
        keys: set[tuple[str, str, str]] = set()
        for row in resp.json():
            vid = str(row.get("vendor_id") or "")
            det = _normalize_iso_key(str(row.get("detected_at") or ""))
            surl = str(row.get("source_url") or "").strip().rstrip("/")
            if vid and det:
                keys.add((vid, det, surl))
        return keys

    def update_vendor_last_change(self, vendor_id: str, last_change_at: str) -> None:
        url = f"{self.base_url}/rest/v1/vendors"
        resp = self.client.patch(
            url,
            headers=self._headers({"Prefer": "return=minimal"}),
            params={"id": f"eq.{vendor_id}"},
            json={"last_change_at": last_change_at},
        )
        self._raise_for_status(resp)


def _normalize_iso_key(ts: str) -> str:
    text = ts.strip()
    if not text:
        return ""
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%S+00:00")
    except ValueError:
        return text


def _deterministic_hash(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _load_jsonl_lookup(jsonl_path: Path | None) -> dict[tuple[str, str], dict[str, Any]]:
    """Index backfill_results.jsonl by (vendor_slug, normalized curr_timestamp)."""
    if jsonl_path is None or not jsonl_path.exists():
        return {}
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        slug = str(rec.get("vendor_slug") or "").strip()
        ts = _normalize_iso_key(str(rec.get("curr_timestamp") or ""))
        if slug and ts:
            out[(slug, ts)] = rec
    return out


def _match_source_id(
    sources: list[dict[str, Any]],
    vendor_id: str,
    source_url: str,
) -> str | None:
    target = source_url.strip().rstrip("/")
    vendor_sources = [s for s in sources if str(s.get("vendor_id")) == str(vendor_id)]
    for src in vendor_sources:
        if str(src.get("url") or "").strip().rstrip("/") == target:
            return str(src["id"])
    if len(vendor_sources) == 1:
        return str(vendor_sources[0]["id"])
    return None


def run_seed(
    seed_json: Path,
    *,
    jsonl_path: Path | None = None,
    dry_run: bool = True,
    export_dir: Path | None = None,
    public_delay_days: int = DEFAULT_PUBLIC_DELAY_DAYS,
    db: SeedSupabaseClient | None = None,
) -> tuple[int, dict[str, Any]]:
    """Import verified historical changes into Supabase change_logs."""
    data = json.loads(seed_json.read_text(encoding="utf-8"))
    changes = data.get("changes") if isinstance(data, dict) else data
    if not isinstance(changes, list):
        raise ValueError(f"{seed_json} must contain a JSON list or an object with a 'changes' list.")

    resolved_jsonl = jsonl_path if jsonl_path is not None else (seed_json.parent / "backfill_results.jsonl")
    jsonl_lookup = _load_jsonl_lookup(resolved_jsonl)

    owns_db = False
    if db is None:
        supabase_url = os.environ.get("SUPABASE_URL", "").strip()
        supabase_secret = os.environ.get("SUPABASE_SECRET_KEY", "").strip()
        if not supabase_url or not supabase_secret:
            raise RuntimeError("SUPABASE_URL and SUPABASE_SECRET_KEY must be set.")
        db = SeedSupabaseClient(supabase_url, supabase_secret)
        owns_db = True

    summary: dict[str, Any] = {
        "dry_run": dry_run,
        "total_input": len(changes),
        "inserted": 0,
        "skipped_existing": 0,
        "skipped_missing_vendor": 0,
        "vendors_updated": 0,
        "exported": None,
    }

    try:
        vendors_by_slug = db.load_vendors_index()
        sources = db.load_sources_index()
        existing_keys = db.load_existing_change_keys()

        newest_by_vendor: dict[str, str] = {}

        for item in changes:
            slug = str(item.get("vendor_slug") or "").strip()
            vendor = vendors_by_slug.get(slug)
            if not vendor:
                logger.warning("Skipping %s: vendor_slug not found in Supabase vendors table.", slug)
                summary["skipped_missing_vendor"] += 1
                continue

            vendor_id = str(vendor["id"])
            source_url = str(item.get("source_url") or "").strip()
            detected_at = str(item.get("detected_at") or "").strip()
            norm_det = _normalize_iso_key(detected_at)
            dedup_key = (vendor_id, norm_det, source_url.rstrip("/"))

            if dedup_key in existing_keys:
                summary["skipped_existing"] += 1
                continue

            source_id = _match_source_id(sources, vendor_id, source_url)
            meta = jsonl_lookup.get((slug, norm_det), {})

            old_hash = str(meta.get("old_hash") or _deterministic_hash(f"seed-old|{slug}|{norm_det}|{source_url}"))
            new_hash = str(meta.get("new_hash") or _deterministic_hash(f"seed-new|{slug}|{norm_det}|{source_url}"))
            llm_model = meta.get("llm_model") or "backfill-human-verified"

            payload: dict[str, Any] = {
                "vendor_id": vendor_id,
                "source_url": source_url,
                "detected_at": detected_at,
                "verdict": "verified",
                "change_type": str(item.get("change_type") or "subprocessor_updated"),
                "confidence": float(item.get("confidence") if item.get("confidence") is not None else 1.0),
                "summary": str(item.get("summary") or "").strip(),
                "evidence": str(item.get("evidence") or "").strip(),
                "entities": item.get("entities") if isinstance(item.get("entities"), list) else [],
                "effective_date": item.get("effective_date") or None,
                "old_hash": old_hash,
                "new_hash": new_hash,
                "raw_diff": "",
                "llm_model": llm_model,
                # Mark historical rows already notified so live alerting never fires on backfill.
                "notified_at": detected_at,
            }
            if source_id is not None:
                payload["source_id"] = source_id

            if dry_run:
                logger.info(
                    "[DRY-RUN] Would seed %s @ %s (%s): %s",
                    slug,
                    detected_at[:10],
                    payload["change_type"],
                    payload["summary"][:90],
                )
                summary["inserted"] += 1
            else:
                _row_id, already_existed = db.insert_change_log(payload)
                if already_existed:
                    summary["skipped_existing"] += 1
                else:
                    summary["inserted"] += 1
                    existing_keys.add(dedup_key)

            prev_newest = newest_by_vendor.get(slug)
            if not prev_newest or norm_det > _normalize_iso_key(prev_newest):
                newest_by_vendor[slug] = detected_at

        for slug, latest_ts in newest_by_vendor.items():
            vendor = vendors_by_slug[slug]
            current_last = str(vendor.get("last_change_at") or "").strip()
            if not current_last or _normalize_iso_key(latest_ts) > _normalize_iso_key(current_last):
                if dry_run:
                    logger.info("[DRY-RUN] Would update %s.last_change_at -> %s", slug, latest_ts)
                else:
                    db.update_vendor_last_change(str(vendor["id"]), latest_ts)
                summary["vendors_updated"] += 1

        if not dry_run and export_dir is not None:
            summary["exported"] = export_public_data(
                db,
                export_dir,
                public_delay_days=public_delay_days,
            )

        logger.info(
            "Seed complete (dry_run=%s): inserted=%d skipped_existing=%d missing_vendor=%d vendors_updated=%d",
            dry_run,
            summary["inserted"],
            summary["skipped_existing"],
            summary["skipped_missing_vendor"],
            summary["vendors_updated"],
        )
        return 0, summary
    finally:
        if owns_db and db is not None:
            db.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Idempotently seed human-verified historical changes into Supabase."
    )
    parser.add_argument(
        "seed_json",
        type=Path,
        help="Path to exported changes JSON (e.g. backfill_out_v2/changes_seed.json).",
    )
    parser.add_argument(
        "--jsonl",
        type=Path,
        default=None,
        help="Optional backfill_results.jsonl path to reuse real old_hash/new_hash values.",
    )
    parser.add_argument(
        "--dry-run",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Preview inserts without writing to Supabase (default: enabled). Pass --no-dry-run to write.",
    )
    parser.add_argument(
        "--export-dir",
        type=Path,
        default=None,
        help="Optional directory (e.g. site/data) to immediately re-export vendors.json and changes.json after seeding.",
    )
    parser.add_argument(
        "--public-delay-days",
        type=int,
        default=DEFAULT_PUBLIC_DELAY_DAYS,
        help=f"Delay window for --export-dir (default: {DEFAULT_PUBLIC_DELAY_DAYS}).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    args = parse_args(argv)
    exit_code, _ = run_seed(
        args.seed_json,
        jsonl_path=args.jsonl,
        dry_run=args.dry_run,
        export_dir=args.export_dir,
        public_delay_days=args.public_delay_days,
    )
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
