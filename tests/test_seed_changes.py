import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx

from scraper.seed_changes import SeedSupabaseClient, run_seed


def test_run_seed_idempotent_apikey_header_notified_at_and_export(tmp_path: Path) -> None:
    seed_json = tmp_path / "changes_seed.json"
    seed_json.write_text(
        json.dumps(
            {
                "changes": [
                    {
                        "id": 1,
                        "vendor_slug": "stripe",
                        "vendor_name": "Stripe",
                        "source_url": "https://stripe.com/legal/service-providers",
                        "detected_at": "2026-11-03T07:22:46+00:00",
                        "change_type": "subprocessor_updated",
                        "confidence": 1.0,
                        "summary": "Stripe added Microsoft and Snowflake.",
                        "evidence": "+Microsoft Corporation",
                        "entities": ["Microsoft Corporation", "Snowflake, Inc."],
                        "effective_date": None,
                    },
                    {
                        "id": 2,
                        "vendor_slug": "stripe",
                        "vendor_name": "Stripe",
                        "source_url": "https://stripe.com/legal/service-providers",
                        "detected_at": "2026-09-01T00:00:00+00:00",
                        "change_type": "subprocessor_added",
                        "confidence": 0.95,
                        "summary": "Already seeded earlier.",
                        "evidence": "+Old Corp",
                        "entities": ["Old Corp"],
                        "effective_date": None,
                    },
                    {
                        "id": 3,
                        "vendor_slug": "unknown-vendor",
                        "vendor_name": "Unknown",
                        "source_url": "https://unknown.example.com/sub",
                        "detected_at": "2026-10-01T00:00:00+00:00",
                        "change_type": "subprocessor_added",
                        "confidence": 1.0,
                        "summary": "Missing vendor row.",
                        "evidence": "",
                        "entities": [],
                        "effective_date": None,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    (tmp_path / "backfill_results.jsonl").write_text(
        json.dumps(
            {
                "vendor_slug": "stripe",
                "curr_timestamp": "2026-11-03T07:22:46+00:00",
                "old_hash": "old_hash_real",
                "new_hash": "new_hash_real",
                "llm_model": "gemini-3.5-flash-lite",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    inserted_rows: list[dict[str, Any]] = []
    vendor_patches: list[dict[str, Any]] = []

    def sb_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("apikey") == "sb_secret_seed_test"
        assert "authorization" not in {k.lower() for k in request.headers.keys()}

        path = request.url.path
        if request.method == "GET" and path == "/rest/v1/vendors":
            if "is_active" in request.url.params:
                return httpx.Response(200, json=[{"slug": "stripe", "name": "Stripe", "category": "payments"}])
            return httpx.Response(
                200,
                json=[{"id": "v-stripe", "slug": "stripe", "name": "Stripe", "last_change_at": None}],
            )
        if request.method == "GET" and path == "/rest/v1/vendor_sources":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "src-stripe",
                        "vendor_id": "v-stripe",
                        "url": "https://stripe.com/legal/service-providers",
                        "kind": "subprocessors",
                    }
                ],
            )
        if request.method == "GET" and path == "/rest/v1/change_logs":
            if request.url.params.get("verdict") == "eq.verified":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": 100,
                            "source_url": "https://stripe.com/legal/service-providers",
                            "detected_at": "2026-11-03T07:22:46+00:00",
                            "change_type": "subprocessor_updated",
                            "confidence": 1.0,
                            "summary": "Stripe added Microsoft and Snowflake.",
                            "evidence": "+Microsoft Corporation",
                            "entities": ["Microsoft Corporation", "Snowflake, Inc."],
                            "effective_date": None,
                            "vendors": {"slug": "stripe", "name": "Stripe"},
                        }
                    ],
                )
            return httpx.Response(
                200,
                json=[
                    {
                        "vendor_id": "v-stripe",
                        "detected_at": "2026-09-01T00:00:00+00:00",
                        "source_url": "https://stripe.com/legal/service-providers",
                    }
                ],
            )
        if request.method == "POST" and path == "/rest/v1/change_logs":
            body = json.loads(request.content.decode("utf-8"))
            inserted_rows.append(body)
            return httpx.Response(201, json=[{"id": 100}])
        if request.method == "PATCH" and path == "/rest/v1/vendors":
            vendor_patches.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(204)
        return httpx.Response(404)

    sb_http = httpx.Client(transport=httpx.MockTransport(sb_handler))
    db = SeedSupabaseClient("https://proj.supabase.co", "sb_secret_seed_test", client=sb_http)
    try:
        # Dry run must not write anything.
        code_dry, summary_dry = run_seed(seed_json, dry_run=True, db=db)
        assert code_dry == 0
        assert summary_dry["inserted"] == 1
        assert summary_dry["skipped_existing"] == 1
        assert summary_dry["skipped_missing_vendor"] == 1
        assert inserted_rows == []
        assert vendor_patches == []

        # Live run inserts new row, updates vendor.last_change_at, and exports public JSON.
        export_dir = tmp_path / "site" / "data"
        code_live, summary_live = run_seed(
            seed_json,
            dry_run=False,
            export_dir=export_dir,
            db=db,
        )
        assert code_live == 0
        assert summary_live["inserted"] == 1
        assert summary_live["skipped_existing"] == 1
        assert summary_live["skipped_missing_vendor"] == 1
        assert summary_live["vendors_updated"] == 1

        assert len(inserted_rows) == 1
        row = inserted_rows[0]
        assert row["vendor_id"] == "v-stripe"
        assert row["source_id"] == "src-stripe"
        assert row["verdict"] == "verified"
        assert row["raw_diff"] == ""
        assert row["old_hash"] == "old_hash_real"
        assert row["new_hash"] == "new_hash_real"
        assert row["notified_at"] == "2026-11-03T07:22:46+00:00"

        assert vendor_patches == [{"last_change_at": "2026-11-03T07:22:46+00:00"}]
        assert (export_dir / "changes.json").exists()
        assert (export_dir / "vendors.json").exists()
    finally:
        sb_http.close()


def test_seed_changes_script_runs_directly_by_file_path() -> None:
    root = Path(__file__).parent.parent
    res = subprocess.run(
        [sys.executable, str(root / "scraper" / "seed_changes.py"), "--help"],
        cwd=str(root),
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0
    assert "--export-dir" in res.stdout
