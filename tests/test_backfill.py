import csv
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from scraper.backfill import (
    evaluate_review_csv,
    fetch_wayback_snapshots,
    format_evaluation_report,
    format_inspect_output,
    inspect_backfill_record,
    run_backfill,
)
from scraper.watch import DISCLAIMER

FIXTURES = Path(__file__).parent / "fixtures"
PUBLIC_IP_RESOLVER = lambda host, port: [(2, 1, 6, "", ("93.184.216.34", 0))]
NOOP_SLEEP = lambda _seconds: None


def _read_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_fetch_wayback_snapshots_dedup_weekly_downsample_and_cache(tmp_path: Path) -> None:
    cdx_calls = 0

    def wb_handler(request: httpx.Request) -> httpx.Response:
        nonlocal cdx_calls
        cdx_calls += 1
        assert request.url.host == "web.archive.org"
        assert request.url.path == "/cdx/search/cdx"
        return httpx.Response(
            200,
            json=[
                ["timestamp", "original", "statuscode", "mimetype", "digest"],
                ["20250101120000", "https://stripe.com/legal/service-providers", "200", "text/html", "DIGEST_A"],
                # Same week as above -> collapsed in weekly mode.
                ["20250103120000", "https://stripe.com/legal/service-providers", "200", "text/html", "DIGEST_B"],
                # Next week, identical digest to first kept snapshot -> deduped.
                ["20250110120000", "https://stripe.com/legal/service-providers", "200", "text/html", "DIGEST_A"],
                ["20250201120000", "https://stripe.com/legal/service-providers", "200", "text/html", "DIGEST_C"],
                ["20250301120000", "https://stripe.com/legal/service-providers", "200", "text/html", "DIGEST_D"],
                ["20250401120000", "https://stripe.com/legal/service-providers", "200", "text/html", "DIGEST_E"],
            ],
        )

    client = httpx.Client(transport=httpx.MockTransport(wb_handler))
    cache_dir = tmp_path / "cache"
    try:
        snaps = fetch_wayback_snapshots(
            client,
            "https://stripe.com/legal/service-providers",
            from_date="20250101",
            to_date="20251231",
            cadence="weekly",
            max_snapshots=3,
            sleep_fn=NOOP_SLEEP,
            cache_dir=cache_dir,
        )
        assert cdx_calls == 1
        # After weekly collapse + digest dedupe: [20250101, 20250201, 20250301, 20250401] -> downsampled to 3 keeping first & last.
        assert len(snaps) == 3
        assert snaps[0].timestamp == "20250101120000"
        assert snaps[-1].timestamp == "20250401120000"
        assert snaps[0].raw_url == "https://web.archive.org/web/20250101120000id_/https://stripe.com/legal/service-providers"
        assert snaps[0].view_url == "https://web.archive.org/web/20250101120000/https://stripe.com/legal/service-providers"

        # Second call with same cache_dir must hit disk cache with zero network requests.
        snaps_cached = fetch_wayback_snapshots(
            client,
            "https://stripe.com/legal/service-providers",
            from_date="20250101",
            to_date="20251231",
            cadence="weekly",
            max_snapshots=3,
            sleep_fn=NOOP_SLEEP,
            cache_dir=cache_dir,
        )
        assert cdx_calls == 1
        assert snaps_cached == snaps
    finally:
        client.close()


def test_run_backfill_skips_invalid_captures_classifies_real_diff_and_caches(tmp_path: Path) -> None:
    sources_file = tmp_path / "sources.json"
    sources_file.write_text(
        json.dumps(
            [
                {
                    "id": "src-stripe",
                    "vendor_slug": "stripe",
                    "vendor_name": "Stripe",
                    "kind": "subprocessors",
                    "url": "https://stripe.com/legal/service-providers",
                    "fetch_method": "http",
                    "is_gated": False,
                    "is_active": True,
                },
                {
                    "id": "src-js",
                    "vendor_slug": "jsvendor",
                    "vendor_name": "JS Vendor",
                    "kind": "subprocessors",
                    "url": "https://jsvendor.example.com/subprocessors",
                    "fetch_method": "playwright",
                    "is_gated": False,
                    "is_active": True,
                },
            ]
        ),
        encoding="utf-8",
    )

    v1_html = _read_fixture("subprocessors_v1.html")
    v1_noise = _read_fixture("subprocessors_v1_noise.html")
    challenge_html = _read_fixture("challenge_page.html")
    v2_added = _read_fixture("subprocessors_v2_added.html")
    layout_html = _read_fixture("subprocessors_layout_change.html")

    wb_requests = 0
    llm_requests = 0

    def wb_handler(request: httpx.Request) -> httpx.Response:
        nonlocal wb_requests
        wb_requests += 1
        if request.url.path == "/cdx/search/cdx":
            return httpx.Response(
                200,
                json=[
                    ["timestamp", "original", "statuscode", "mimetype", "digest"],
                    ["20250115100000", "https://stripe.com/legal/service-providers", "200", "text/html", "D1"],
                    ["20250215100000", "https://stripe.com/legal/service-providers", "200", "text/html", "D2"],
                    ["20250315100000", "https://stripe.com/legal/service-providers", "200", "text/html", "D3"],
                    ["20250415100000", "https://stripe.com/legal/service-providers", "200", "text/html", "D4"],
                    ["20250515100000", "https://stripe.com/legal/service-providers", "200", "text/html", "D5"],
                ],
            )
        path = request.url.path
        if "20250115100000id_" in path:
            return httpx.Response(200, text=v1_html, headers={"content-type": "text/html"})
        if "20250215100000id_" in path:
            return httpx.Response(200, text=v1_noise, headers={"content-type": "text/html"})
        if "20250315100000id_" in path:
            # Invalid bot-challenge snapshot must be skipped without breaking baseline chain.
            return httpx.Response(200, text=challenge_html, headers={"content-type": "text/html"})
        if "20250415100000id_" in path:
            return httpx.Response(200, text=v2_added, headers={"content-type": "text/html"})
        if "20250515100000id_" in path:
            return httpx.Response(200, text=layout_html, headers={"content-type": "text/html"})
        return httpx.Response(404)

    def llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal llm_requests
        llm_requests += 1
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        assert "+Acme Cloud Inc. | Cloud hosting | US" in user_msg
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "verdict": "verified",
                                    "change_type": "subprocessor_added",
                                    "confidence": 0.95,
                                    "entities": ["Acme Cloud Inc."],
                                    "effective_date": "2025-05-01",
                                    "summary": "Stripe added Acme Cloud Inc. for US cloud hosting.",
                                    "evidence": "+Acme Cloud Inc. | Cloud hosting | US",
                                }
                            )
                        }
                    }
                ]
            },
        )

    wb_http = httpx.Client(transport=httpx.MockTransport(wb_handler))
    llm_http = httpx.Client(transport=httpx.MockTransport(llm_handler))
    cache_dir = tmp_path / "cache"
    out_dir = tmp_path / "out"

    try:
        code, summary = run_backfill(
            sources_file=sources_file,
            from_date="20250101",
            to_date="20251231",
            cadence="monthly",
            include_playwright=False,
            classify=True,
            cache_dir=cache_dir,
            output_dir=out_dir,
            request_delay=0.0,
            wayback_client=wb_http,
            llm_client=llm_http,
            api_key="test-gemini-key",
            sleep_fn=NOOP_SLEEP,
            resolver=PUBLIC_IP_RESOLVER,
            now_fn=lambda: datetime(2025, 12, 31, 0, 0, tzinfo=timezone.utc),
        )
        assert code == 0
        assert summary["sources_processed"] == 1
        assert any(s["reason"] == "playwright_excluded" for s in summary["sources_skipped"])
        assert summary["snapshots_discovered"] == 5
        assert summary["snapshots_valid"] == 4
        assert summary["snapshots_invalid"] == 1
        # Diff 1: v1_noise -> v2_added (verified via LLM); Diff 2: v2_added -> layout_html (needs_review, skips LLM).
        assert summary["diffs_detected"] == 2
        assert summary["layout_changes"] == 1
        assert summary["llm_calls"] == 1
        assert summary["verdicts"]["verified"] == 1
        assert summary["verdicts"]["needs_review"] == 1

        jsonl_lines = [
            json.loads(line)
            for line in (out_dir / "backfill_results.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(jsonl_lines) == 2
        # Diff 1 prev_timestamp should be 2025-02-15 (the last valid identical snapshot), skipping the March challenge.
        assert jsonl_lines[0]["prev_timestamp"].startswith("2025-02-15")
        assert jsonl_lines[0]["curr_timestamp"].startswith("2025-04-15")
        assert jsonl_lines[0]["verdict"] == "verified"
        assert jsonl_lines[0]["entities"] == ["Acme Cloud Inc."]
        assert jsonl_lines[1]["verdict"] == "needs_review"
        assert jsonl_lines[1]["is_layout_change"] is True

        # Re-running against the same cache_dir must make zero additional Wayback requests.
        wb_count_before = wb_requests
        code2, _ = run_backfill(
            sources_file=sources_file,
            from_date="20250101",
            to_date="20251231",
            cadence="monthly",
            include_playwright=False,
            classify=False,
            cache_dir=cache_dir,
            output_dir=tmp_path / "out2",
            request_delay=0.0,
            wayback_client=wb_http,
            llm_client=llm_http,
            sleep_fn=NOOP_SLEEP,
            resolver=PUBLIC_IP_RESOLVER,
        )
        assert code2 == 0
        assert wb_requests == wb_count_before
    finally:
        wb_http.close()
        llm_http.close()


def test_run_backfill_without_api_key_marks_unclassified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    sources_file = tmp_path / "sources.json"
    sources_file.write_text(
        json.dumps(
            [
                {
                    "id": "src-1",
                    "vendor_slug": "stripe",
                    "kind": "subprocessors",
                    "url": "https://stripe.com/legal/service-providers",
                    "fetch_method": "http",
                }
            ]
        ),
        encoding="utf-8",
    )

    v1 = _read_fixture("subprocessors_v1.html")
    v2 = _read_fixture("subprocessors_v2_added.html")

    def wb_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/cdx/search/cdx":
            return httpx.Response(
                200,
                json=[
                    ["timestamp", "original", "statuscode", "mimetype", "digest"],
                    ["20250101000000", "https://stripe.com/legal/service-providers", "200", "text/html", "A"],
                    ["20250201000000", "https://stripe.com/legal/service-providers", "200", "text/html", "B"],
                ],
            )
        if "20250101000000id_" in request.url.path:
            return httpx.Response(200, text=v1, headers={"content-type": "text/html"})
        return httpx.Response(200, text=v2, headers={"content-type": "text/html"})

    wb_http = httpx.Client(transport=httpx.MockTransport(wb_handler))
    try:
        code, summary = run_backfill(
            sources_file=sources_file,
            from_date="20250101",
            to_date="20250301",
            classify=True,
            cache_dir=None,
            output_dir=tmp_path / "out",
            request_delay=0.0,
            wayback_client=wb_http,
            sleep_fn=NOOP_SLEEP,
            resolver=PUBLIC_IP_RESOLVER,
        )
        assert code == 0
        assert summary["classify_enabled"] is False
        assert summary["verdicts"]["unclassified"] == 1
    finally:
        wb_http.close()


def test_evaluate_review_csv_metrics_and_verified_export(tmp_path: Path) -> None:
    out_dir = tmp_path / "eval_run"
    out_dir.mkdir()

    # Summary covers 2 vendors over ~12 months (360 days -> 24 vendor-months).
    (out_dir / "backfill_summary.json").write_text(
        json.dumps(
            {
                "from_date": "20250101",
                "to_date": "20251227",
                "per_vendor": {"stripe": {}, "cloudflare": {}},
            }
        ),
        encoding="utf-8",
    )

    jsonl_records = [
        {
            "record_id": "r1",
            "vendor_slug": "stripe",
            "vendor_name": "Stripe",
            "source_url": "https://stripe.com/legal/service-providers",
            "curr_timestamp": "2025-04-15T10:00:00+00:00",
            "entities": ["Acme Cloud Inc."],
            "effective_date": "2025-05-01",
            "raw_diff": "SECRET_RAW_DIFF_SHOULD_NOT_EXPORT",
        },
        {
            "record_id": "r3",
            "vendor_slug": "cloudflare",
            "vendor_name": "Cloudflare",
            "source_url": "https://www.cloudflare.com/gdpr/subprocessors/cloudflare-services",
            "curr_timestamp": "2025-06-10T10:00:00+00:00",
            "entities": ["OpenAI, L.L.C."],
            "effective_date": "2025-07-01",
            "raw_diff": "SECRET_RAW_DIFF_2",
        },
    ]
    (out_dir / "backfill_results.jsonl").write_text(
        "\n".join(json.dumps(r) for r in jsonl_records) + "\n",
        encoding="utf-8",
    )

    csv_path = out_dir / "review_sheet.csv"
    fieldnames = [
        "record_id",
        "vendor_slug",
        "vendor_name",
        "source_url",
        "prev_timestamp",
        "curr_timestamp",
        "is_layout_change",
        "verdict",
        "change_type",
        "confidence",
        "entities",
        "effective_date",
        "summary",
        "evidence",
        "human_verdict",
        "human_change_type",
        "review_minutes",
        "notes",
    ]
    rows = [
        # TP: predicted verified, human verified
        {
            "record_id": "r1",
            "vendor_slug": "stripe",
            "vendor_name": "Stripe",
            "source_url": "https://stripe.com/legal/service-providers",
            "prev_timestamp": "2025-03-15T10:00:00+00:00",
            "curr_timestamp": "2025-04-15T10:00:00+00:00",
            "is_layout_change": "False",
            "verdict": "verified",
            "change_type": "subprocessor_added",
            "confidence": "0.95",
            "entities": "Acme Cloud Inc.",
            "effective_date": "2025-05-01",
            "summary": "Added Acme Cloud Inc.",
            "evidence": "+Acme Cloud Inc.",
            "human_verdict": "verified",
            "human_change_type": "",
            "review_minutes": "1.0",
            "notes": "",
        },
        # FP: predicted verified, human noise
        {
            "record_id": "r2",
            "vendor_slug": "stripe",
            "vendor_name": "Stripe",
            "source_url": "https://stripe.com/legal/service-providers",
            "prev_timestamp": "2025-04-15T10:00:00+00:00",
            "curr_timestamp": "2025-05-15T10:00:00+00:00",
            "is_layout_change": "False",
            "verdict": "verified",
            "change_type": "other",
            "confidence": "0.85",
            "entities": "",
            "effective_date": "",
            "summary": "Banner tweak",
            "evidence": "+Banner",
            "human_verdict": "noise",
            "human_change_type": "",
            "review_minutes": "1.0",
            "notes": "",
        },
        # needs_review that was a real change
        {
            "record_id": "r3",
            "vendor_slug": "cloudflare",
            "vendor_name": "Cloudflare",
            "source_url": "https://www.cloudflare.com/gdpr/subprocessors/cloudflare-services",
            "prev_timestamp": "2025-05-10T10:00:00+00:00",
            "curr_timestamp": "2025-06-10T10:00:00+00:00",
            "is_layout_change": "True",
            "verdict": "needs_review",
            "change_type": "other",
            "confidence": "0.0",
            "entities": "OpenAI, L.L.C.",
            "effective_date": "2025-07-01",
            "summary": "Cloudflare added OpenAI, L.L.C. after layout redesign.",
            "evidence": "+OpenAI, L.L.C.",
            "human_verdict": "verified",
            "human_change_type": "subprocessor_added",
            "review_minutes": "4.0",
            "notes": "",
        },
        # needs_review that was noise
        {
            "record_id": "r4",
            "vendor_slug": "cloudflare",
            "vendor_name": "Cloudflare",
            "source_url": "https://www.cloudflare.com/gdpr/subprocessors/cloudflare-services",
            "prev_timestamp": "2025-06-10T10:00:00+00:00",
            "curr_timestamp": "2025-07-10T10:00:00+00:00",
            "is_layout_change": "False",
            "verdict": "needs_review",
            "change_type": "other",
            "confidence": "0.6",
            "entities": "",
            "effective_date": "",
            "summary": "Ambiguous copy edit",
            "evidence": "",
            "human_verdict": "noise",
            "human_change_type": "",
            "review_minutes": "2.0",
            "notes": "",
        },
        # FN: predicted noise, human verified
        {
            "record_id": "r5",
            "vendor_slug": "stripe",
            "vendor_name": "Stripe",
            "source_url": "https://stripe.com/legal/service-providers",
            "prev_timestamp": "2025-07-15T10:00:00+00:00",
            "curr_timestamp": "2025-08-15T10:00:00+00:00",
            "is_layout_change": "False",
            "verdict": "noise",
            "change_type": "other",
            "confidence": "0.9",
            "entities": "",
            "effective_date": "",
            "summary": "Missed removal",
            "evidence": "",
            "human_verdict": "verified",
            "human_change_type": "subprocessor_removed",
            "review_minutes": "",
            "notes": "",
        },
        # TN: predicted noise, human noise
        {
            "record_id": "r6",
            "vendor_slug": "stripe",
            "vendor_name": "Stripe",
            "source_url": "https://stripe.com/legal/service-providers",
            "prev_timestamp": "2025-08-15T10:00:00+00:00",
            "curr_timestamp": "2025-09-15T10:00:00+00:00",
            "is_layout_change": "False",
            "verdict": "noise",
            "change_type": "other",
            "confidence": "1.0",
            "entities": "",
            "effective_date": "",
            "summary": "only_whitespace_or_timestamp_lines",
            "evidence": "",
            "human_verdict": "noise",
            "human_change_type": "",
            "review_minutes": "",
            "notes": "",
        },
    ]
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    exported_path = out_dir / "changes_seed.json"
    report = evaluate_review_csv(csv_path, export_verified_json=exported_path)

    # TP=1, FP=1 -> precision = 0.5
    assert report["metrics"]["precision"] == pytest.approx(0.5)
    # Human positives = 3 (r1, r3, r5): auto-verified recall = 1/3, fail-open recall = 2/3, FN rate = 1/3
    assert report["metrics"]["recall_auto_verified"] == pytest.approx(1 / 3, abs=1e-4)
    assert report["metrics"]["recall_including_needs_review"] == pytest.approx(2 / 3, abs=1e-4)
    assert report["metrics"]["false_negative_rate"] == pytest.approx(1 / 3, abs=1e-4)

    # Operator workload: 2 needs_review across 24 vendor-months, avg 3.0 min each -> 0.25 min/vendor-month
    wl = report["operator_workload"]
    assert wl["vendor_months_estimated"] == pytest.approx(24.0)
    assert wl["needs_review_total"] == 2
    assert wl["needs_review_layout_changes"] == 1
    assert wl["avg_minutes_per_needs_review"] == pytest.approx(3.0)
    assert wl["est_needs_review_minutes_per_vendor_month"] == pytest.approx(0.25)

    # Exported JSON matches public schema and omits raw_diff
    exported = json.loads(exported_path.read_text(encoding="utf-8"))
    assert exported["disclaimer"] == DISCLAIMER
    assert len(exported["changes"]) == 3
    for change in exported["changes"]:
        assert "raw_diff" not in change
    # Sorted descending by detected_at (r5 Aug -> r3 Jun -> r1 Apr)
    assert [c["vendor_slug"] for c in exported["changes"]] == ["stripe", "cloudflare", "stripe"]
    # r3 picked up human_change_type override and full entities from JSONL
    r3_exported = exported["changes"][1]
    assert r3_exported["change_type"] == "subprocessor_added"
    assert r3_exported["entities"] == ["OpenAI, L.L.C."]

    formatted = format_evaluation_report(report)
    assert "Precision (auto-verified alerts):      50.0%" in formatted
    assert "Est. review minutes / vendor-month:" in formatted


def test_evaluate_review_csv_rejects_invalid_human_verdict(tmp_path: Path) -> None:
    csv_path = tmp_path / "bad.csv"
    csv_path.write_text(
        "record_id,vendor_slug,verdict,human_verdict\nr1,stripe,verified,maybe\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Invalid human_verdict"):
        evaluate_review_csv(csv_path)


def test_layout_change_over_12k_sets_truncated_and_inspect_reads_uncapped_from_cache(tmp_path: Path) -> None:
    sources_file = tmp_path / "sources.json"
    sources_file.write_text(
        json.dumps(
            [
                {
                    "id": "src-big",
                    "vendor_slug": "bigvendor",
                    "vendor_name": "Big Vendor",
                    "kind": "subprocessors",
                    "url": "https://big.example.com/subprocessors",
                    "fetch_method": "http",
                }
            ]
        ),
        encoding="utf-8",
    )

    # Construct two large HTML pages (>12k unified diff) where most rows are reformatted
    # and one real subprocessor (Tail Corp) sits past the 12k cutoff.
    rows_v1 = "".join(f"<tr><td>Vendor {i:03d}</td><td>Hosting</td><td>US</td></tr>" for i in range(300))
    rows_v2 = (
        "".join(f"<tr><td>Vendor {i:03d}</td><td>Hosting</td><td>EU</td></tr>" for i in range(300))
        + "<tr><td>Tail Corp</td><td>AI Inference</td><td>US</td></tr>"
    )
    html_v1 = f"<html><body><h1>Subprocessors</h1><table>{rows_v1}</table></body></html>"
    html_v2 = f"<html><body><h1>Subprocessors</h1><table>{rows_v2}</table></body></html>"

    wb_hits = 0

    def wb_handler(request: httpx.Request) -> httpx.Response:
        nonlocal wb_hits
        wb_hits += 1
        if request.url.path == "/cdx/search/cdx":
            return httpx.Response(
                200,
                json=[
                    ["timestamp", "original", "statuscode", "mimetype", "digest"],
                    ["20260101000000", "https://big.example.com/subprocessors", "200", "text/html", "A"],
                    ["20260201000000", "https://big.example.com/subprocessors", "200", "text/html", "B"],
                ],
            )
        if "20260101000000id_" in request.url.path:
            return httpx.Response(200, text=html_v1, headers={"content-type": "text/html"})
        return httpx.Response(200, text=html_v2, headers={"content-type": "text/html"})

    wb_http = httpx.Client(transport=httpx.MockTransport(wb_handler))
    cache_dir = tmp_path / "cache"
    out_dir = tmp_path / "out"
    try:
        code, summary = run_backfill(
            sources_file=sources_file,
            from_date="20260101",
            to_date="20260301",
            classify=False,
            cache_dir=cache_dir,
            output_dir=out_dir,
            request_delay=0.0,
            wayback_client=wb_http,
            sleep_fn=NOOP_SLEEP,
            resolver=PUBLIC_IP_RESOLVER,
        )
        assert code == 0
        assert summary["layout_changes"] == 1

        jsonl_path = out_dir / "backfill_results.jsonl"
        rec = json.loads(jsonl_path.read_text(encoding="utf-8").strip())
        assert rec["is_layout_change"] is True
        assert rec["diff_truncated"] is True
        assert rec["llm_truncated"] is False
        assert rec["truncated"] is True
        assert rec["raw_diff_full_chars"] > 12_000
        assert len(rec["raw_diff"]) == 12_000

        with (out_dir / "review_sheet.csv").open("r", encoding="utf-8", newline="") as fh:
            csv_rows = list(csv.DictReader(fh))
        assert csv_rows[0]["diff_truncated"] == "True"
        assert csv_rows[0]["llm_truncated"] == "False"

        # inspect must read from cache with zero additional network calls and surface Tail Corp past the 12k cut.
        hits_before = wb_hits
        info = inspect_backfill_record(
            jsonl_path,
            rec["record_id"],
            cache_dir=cache_dir,
            wayback_client=wb_http,
            sleep_fn=NOOP_SLEEP,
        )
        assert wb_hits == hits_before
        assert info["diff_truncated"] is True
        assert info["full_diff_chars"] > 12_000
        assert "Tail Corp | AI Inference | US" in info["added_unique"]
        formatted = format_inspect_output(info, include_full_diff=False)
        assert "+ Tail Corp | AI Inference | US" in formatted
    finally:
        wb_http.close()


def test_backfill_script_runs_directly_by_file_path() -> None:
    root = Path(__file__).parent.parent
    res = subprocess.run(
        [sys.executable, str(root / "scraper" / "backfill.py"), "--help"],
        cwd=str(root),
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0
    assert "evaluate" in res.stdout
    assert "inspect" in res.stdout
    assert "run" in res.stdout
