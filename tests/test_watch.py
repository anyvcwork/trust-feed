import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from scraper.watch import (
    DISCLAIMER,
    ExtractionError,
    RateLimiter,
    RobotsCache,
    SupabaseClient,
    UnsafeUrlError,
    compute_diff,
    export_public_data,
    normalize_html,
    run_watch,
    sha256_text,
    validate_url,
)

FIXTURES = Path(__file__).parent / "fixtures"
PUBLIC_IP_RESOLVER = lambda host, port: [(2, 1, 6, "", ("93.184.216.34", 0))]
NOOP_SLEEP = lambda _seconds: None


def _read_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_normalize_html_tables_and_timestamp_rules() -> None:
    html = _read_fixture("subprocessors_v1.html")
    text = normalize_html(html)
    lines = text.splitlines()

    # Table rows are rendered as one line joined by " | ".
    assert "Subprocessor | Purpose | Location" in lines
    assert "Amazon Web Services, Inc. | Cloud infrastructure | US, EU" in lines
    assert "Stripe, Inc. | Payment processing | US" in lines

    # Effective date announcement must survive normalization.
    assert "Effective December 1: Acme Cloud Inc. added" in lines

    # Short boilerplate stamps, nav, script, footer are stripped.
    assert all("Last updated" not in line for line in lines)
    assert all("Version 2.1" not in line for line in lines)
    assert all("Copyright" not in line for line in lines)
    assert all("Sign in" not in line for line in lines)
    assert all("window.__build" not in line for line in lines)

    # Long lines (>=80 chars) are never dropped by timestamp stripping.
    long_line = (
        "Last updated: December 1, 2026 - this notice explains that Acme Cloud Inc. "
        "will begin processing EU customer telemetry next quarter."
    )
    assert len(long_line) >= 80
    assert long_line in normalize_html(f"<html><body><p>{long_line}</p></body></html>")


def test_noise_only_changes_produce_identical_hash() -> None:
    v1 = normalize_html(_read_fixture("subprocessors_v1.html"))
    v1_noise = normalize_html(_read_fixture("subprocessors_v1_noise.html"))
    assert v1 == v1_noise
    assert sha256_text(v1) == sha256_text(v1_noise)


def test_css_selector_scoping_and_missing_selector() -> None:
    html = _read_fixture("subprocessors_v1.html")
    scoped = normalize_html(html, css_selector="#subprocessor-table")
    assert "Effective December 1" not in scoped
    assert "Amazon Web Services, Inc. | Cloud infrastructure | US, EU" in scoped

    with pytest.raises(ExtractionError):
        normalize_html(html, css_selector="#does-not-exist")


def test_diff_single_table_row_and_12000_cap() -> None:
    v1 = normalize_html(_read_fixture("subprocessors_v1.html"))
    v2 = normalize_html(_read_fixture("subprocessors_v2_added.html"))
    diff_text, changed_fraction, is_layout_change = compute_diff(v1, v2)

    assert "+Acme Cloud Inc. | Cloud hosting | US" in diff_text
    assert not is_layout_change
    assert changed_fraction < 0.50

    # Context n=1 should keep diff compact and cap at 12,000 chars.
    big_old = "\n".join(f"Vendor {i} | Hosting | US" for i in range(600))
    big_new = "\n".join(f"Vendor {i} | Hosting | EU" for i in range(600))
    capped_diff, _, big_layout = compute_diff(big_old, big_new)
    assert len(capped_diff) == 12_000
    assert big_layout


def test_validate_url_https_and_private_ip_rejection() -> None:
    assert validate_url("https://vendor.example.com/subprocessors", resolver=PUBLIC_IP_RESOLVER)

    with pytest.raises(UnsafeUrlError):
        validate_url("http://vendor.example.com/subprocessors", resolver=PUBLIC_IP_RESOLVER)

    for bad_url in (
        "https://localhost/subprocessors",
        "https://sub.localhost/subprocessors",
        "https://127.0.0.1/subprocessors",
        "https://10.0.0.5/subprocessors",
        "https://100.64.0.1/subprocessors",
        "https://169.254.169.254/latest/meta-data/",
        "https://[::1]/subprocessors",
        "https://[::ffff:127.0.0.1]/subprocessors",
        "https://2130706433/subprocessors",
    ):
        with pytest.raises(UnsafeUrlError):
            validate_url(bad_url, resolver=PUBLIC_IP_RESOLVER)

    private_resolver = lambda host, port: [(2, 1, 6, "", ("192.168.1.10", 0))]
    with pytest.raises(UnsafeUrlError):
        validate_url("https://internal.example.com/subprocessors", resolver=private_resolver)

    # Redirect from a public URL to a private address must be blocked.
    def redirect_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "public.example.com":
            return httpx.Response(302, headers={"Location": "https://100.64.0.1/internal"})
        return httpx.Response(200, text="should never reach")

    client = httpx.Client(transport=httpx.MockTransport(redirect_handler))
    try:
        from scraper.watch import safe_http_get

        with pytest.raises(UnsafeUrlError):
            safe_http_get(
                client,
                "https://public.example.com/subprocessors",
                user_agent="TrustFeedBot/1.0",
                timeout=10.0,
                retries=0,
                resolver=PUBLIC_IP_RESOLVER,
            )
    finally:
        client.close()


def test_robots_txt_disallow_and_error_handling() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "disallowed.example.com" and request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /legal/\n")
        if request.url.host == "broken-robots.example.com" and request.url.path == "/robots.txt":
            return httpx.Response(503, text="Service Unavailable")
        if request.url.host == "forbidden-robots.example.com" and request.url.path == "/robots.txt":
            return httpx.Response(403, text="Forbidden")
        return httpx.Response(404, text="Not Found")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    robots = RobotsCache(client, "TrustFeedBot/1.0 (+mailto:ops@real.example)", resolver=PUBLIC_IP_RESOLVER)
    try:
        assert not robots.is_allowed("https://disallowed.example.com/legal/subprocessors")
        assert robots.is_allowed("https://disallowed.example.com/public/subprocessors")
        assert robots.is_allowed("https://broken-robots.example.com/subprocessors")
        assert robots.is_allowed("https://forbidden-robots.example.com/subprocessors")
    finally:
        client.close()


def test_dry_run_with_local_state_file_persists_baseline_and_diffs(tmp_path: Path, capsys: Any) -> None:
    sources_file = tmp_path / "sources.json"
    state_file = tmp_path / ".local_state.json"
    sources_file.write_text(
        json.dumps(
            [
                {
                    "id": "src-1",
                    "vendor_id": "v-1",
                    "vendor_slug": "example",
                    "url": "https://vendor.example.com/subprocessors",
                    "fetch_method": "http",
                    "is_gated": False,
                    "is_active": True,
                }
            ]
        ),
        encoding="utf-8",
    )

    current_html = {"body": _read_fixture("subprocessors_v1.html")}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text=current_html["body"])

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        # Run 1: first sight -> baseline recorded, no diff.
        code1, summary1 = run_watch(
            dry_run=True,
            sources_file=sources_file,
            state_file=state_file,
            http_client=client,
            sleep_fn=NOOP_SLEEP,
            resolver=PUBLIC_IP_RESOLVER,
        )
        assert code1 == 0
        assert summary1["baselines"] == 1
        assert summary1["changes"] == 0
        assert state_file.exists()

        # Run 2: new subprocessor added -> diff shown against persisted local state.
        current_html["body"] = _read_fixture("subprocessors_v2_added.html")
        code2, summary2 = run_watch(
            dry_run=True,
            sources_file=sources_file,
            state_file=state_file,
            http_client=client,
            sleep_fn=NOOP_SLEEP,
            resolver=PUBLIC_IP_RESOLVER,
        )
        assert code2 == 0
        assert summary2["changes"] == 1
        out = capsys.readouterr().out
        assert "+Acme Cloud Inc. | Cloud hosting | US" in out
    finally:
        client.close()


def test_live_run_write_order_apikey_header_and_webhook(tmp_path: Path) -> None:
    v1_text = normalize_html(_read_fixture("subprocessors_v1.html"))
    v1_hash = sha256_text(v1_text)
    v2_html = _read_fixture("subprocessors_v2_added.html")

    events: list[str] = []
    webhook_calls: list[dict[str, Any]] = []

    def sb_handler(request: httpx.Request) -> httpx.Response:
        # Supabase secret key must ONLY be in apikey header, never Authorization.
        assert request.headers.get("apikey") == "sb_secret_test_key"
        assert "authorization" not in {k.lower() for k in request.headers.keys()}

        path = request.url.path
        if request.method == "GET" and path == "/rest/v1/change_logs":
            if request.url.params.get("verdict") == "eq.pending":
                return httpx.Response(200, json=[])
            return httpx.Response(200, json=[])
        if request.method == "GET" and path == "/rest/v1/vendor_sources":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "src-1",
                        "vendor_id": "v-1",
                        "kind": "subprocessors",
                        "url": "https://vendor.example.com/subprocessors",
                        "fetch_method": "http",
                        "css_selector": None,
                        "is_gated": False,
                        "is_active": True,
                        "last_hash": v1_hash,
                        "last_text": v1_text,
                        "consecutive_failures": 0,
                        "vendors": {"id": "v-1", "slug": "example", "name": "Example", "is_active": True},
                    }
                ],
            )
        if request.method == "POST" and path == "/rest/v1/change_logs":
            events.append("insert_change_log")
            body = json.loads(request.content.decode("utf-8"))
            assert body["verdict"] == "pending"
            assert body["old_hash"] == v1_hash
            return httpx.Response(201, json=[{"id": 42}])
        if request.method == "PATCH" and path == "/rest/v1/vendor_sources":
            events.append("update_vendor_source")
            return httpx.Response(204)
        if request.method == "GET" and path == "/rest/v1/vendors":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    def site_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text=v2_html)

    def hook_handler(request: httpx.Request) -> httpx.Response:
        events.append("post_webhook")
        assert request.headers.get("X-Webhook-Secret") == "hook-secret-123"
        webhook_calls.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True})

    sb_http = httpx.Client(transport=httpx.MockTransport(sb_handler))
    site_http = httpx.Client(transport=httpx.MockTransport(site_handler))
    hook_http = httpx.Client(transport=httpx.MockTransport(hook_handler))
    db = SupabaseClient("https://proj.supabase.co", "sb_secret_test_key", client=sb_http)

    try:
        code, summary = run_watch(
            dry_run=False,
            output_dir=tmp_path / "data",
            user_agent="TrustFeedBot/1.0 (+mailto:ops@real.example)",
            db=db,
            http_client=site_http,
            webhook_client=hook_http,
            webhook_url="https://n8n.example.com/webhook/trust-change",
            webhook_secret="hook-secret-123",
            sleep_fn=NOOP_SLEEP,
            resolver=PUBLIC_IP_RESOLVER,
        )
        assert code == 0
        assert summary["changes"] == 1
        # Write order: insert change_logs MUST precede vendor_sources update.
        assert events == ["insert_change_log", "update_vendor_source", "post_webhook"]
        assert len(webhook_calls) == 1
        assert webhook_calls[0]["change_log_id"] == 42
        assert webhook_calls[0]["vendor_slug"] == "example"
        assert webhook_calls[0]["source_url"] == "https://vendor.example.com/subprocessors"
        assert "+Acme Cloud Inc. | Cloud hosting | US" in webhook_calls[0]["diff"]
    finally:
        sb_http.close()
        site_http.close()
        hook_http.close()


def test_failed_insert_does_not_update_vendor_source(tmp_path: Path) -> None:
    v1_text = normalize_html(_read_fixture("subprocessors_v1.html"))
    v1_hash = sha256_text(v1_text)
    v2_html = _read_fixture("subprocessors_v2_added.html")

    patched_bodies: list[dict[str, Any]] = []

    def sb_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/rest/v1/change_logs":
            return httpx.Response(200, json=[])
        if request.method == "GET" and path == "/rest/v1/vendor_sources":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "src-1",
                        "vendor_id": "v-1",
                        "kind": "subprocessors",
                        "url": "https://vendor.example.com/subprocessors",
                        "fetch_method": "http",
                        "is_gated": False,
                        "is_active": True,
                        "last_hash": v1_hash,
                        "last_text": v1_text,
                        "consecutive_failures": 0,
                        "vendors": {"id": "v-1", "slug": "example", "name": "Example", "is_active": True},
                    }
                ],
            )
        if request.method == "POST" and path == "/rest/v1/change_logs":
            return httpx.Response(500, text="DB error")
        if request.method == "PATCH" and path == "/rest/v1/vendor_sources":
            patched_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(204)
        if request.method == "GET" and path == "/rest/v1/vendors":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    def site_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text=v2_html)

    sb_http = httpx.Client(transport=httpx.MockTransport(sb_handler))
    site_http = httpx.Client(transport=httpx.MockTransport(site_handler))
    db = SupabaseClient("https://proj.supabase.co", "sb_secret_test_key", client=sb_http)

    try:
        code, summary = run_watch(
            dry_run=False,
            output_dir=tmp_path / "data",
            user_agent="TrustFeedBot/1.0 (+mailto:ops@real.example)",
            db=db,
            http_client=site_http,
            sleep_fn=NOOP_SLEEP,
            resolver=PUBLIC_IP_RESOLVER,
        )
        assert code == 1
        assert summary["failed"] == 1
        # Only consecutive_failures was patched; last_hash and last_text were NOT overwritten.
        assert len(patched_bodies) == 1
        assert "last_hash" not in patched_bodies[0]
        assert patched_bodies[0]["consecutive_failures"] == 1
    finally:
        sb_http.close()
        site_http.close()


def test_probable_layout_change_records_needs_review_and_skips_webhook(tmp_path: Path) -> None:
    v1_text = normalize_html(_read_fixture("subprocessors_v1.html"))
    v1_hash = sha256_text(v1_text)
    layout_html = _read_fixture("subprocessors_layout_change.html")

    inserted: list[dict[str, Any]] = []
    webhook_called = False

    def sb_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/rest/v1/change_logs":
            return httpx.Response(200, json=[])
        if request.method == "GET" and path == "/rest/v1/vendor_sources":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "src-1",
                        "vendor_id": "v-1",
                        "kind": "subprocessors",
                        "url": "https://vendor.example.com/subprocessors",
                        "fetch_method": "http",
                        "is_gated": False,
                        "is_active": True,
                        "last_hash": v1_hash,
                        "last_text": v1_text,
                        "consecutive_failures": 0,
                        "vendors": {"id": "v-1", "slug": "example", "name": "Example", "is_active": True},
                    }
                ],
            )
        if request.method == "POST" and path == "/rest/v1/change_logs":
            inserted.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=[{"id": 99}])
        if request.method == "PATCH" and path == "/rest/v1/vendor_sources":
            return httpx.Response(204)
        if request.method == "GET" and path == "/rest/v1/vendors":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    def site_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text=layout_html)

    def hook_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal webhook_called
        webhook_called = True
        return httpx.Response(200)

    sb_http = httpx.Client(transport=httpx.MockTransport(sb_handler))
    site_http = httpx.Client(transport=httpx.MockTransport(site_handler))
    hook_http = httpx.Client(transport=httpx.MockTransport(hook_handler))
    db = SupabaseClient("https://proj.supabase.co", "sb_secret_test_key", client=sb_http)

    try:
        code, summary = run_watch(
            dry_run=False,
            output_dir=tmp_path / "data",
            user_agent="TrustFeedBot/1.0 (+mailto:ops@real.example)",
            db=db,
            http_client=site_http,
            webhook_client=hook_http,
            webhook_url="https://n8n.example.com/webhook/trust-change",
            webhook_secret="secret",
            sleep_fn=NOOP_SLEEP,
            resolver=PUBLIC_IP_RESOLVER,
        )
        assert code == 0
        assert summary["layout_changes"] == 1
        assert not webhook_called
        assert len(inserted) == 1
        assert inserted[0]["verdict"] == "needs_review"
        assert "probable layout change" in inserted[0]["summary"].lower()
    finally:
        sb_http.close()
        site_http.close()
        hook_http.close()


def test_stale_pending_retry_and_webhook_failure_never_fails_run(tmp_path: Path) -> None:
    retried_ids: list[int] = []

    def sb_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/rest/v1/change_logs":
            if request.url.params.get("verdict") == "eq.pending":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": 7,
                            "source_url": "https://vendor.example.com/subprocessors",
                            "raw_diff": "+New Corp | AI | US",
                            "detected_at": "2026-12-01T00:00:00+00:00",
                            "vendors": {"slug": "example"},
                        },
                        {
                            "id": 8,
                            "source_url": "https://vendor2.example.com/subprocessors",
                            "raw_diff": "+Other Corp | DB | EU",
                            "detected_at": "2026-12-01T00:05:00+00:00",
                            "vendors": {"slug": "example2"},
                        },
                    ],
                )
            return httpx.Response(200, json=[])
        if request.method == "GET" and path == "/rest/v1/vendor_sources":
            return httpx.Response(200, json=[])
        if request.method == "GET" and path == "/rest/v1/vendors":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    def hook_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        retried_ids.append(body["change_log_id"])
        # Simulate webhook failure on row 8; run must still succeed.
        if body["change_log_id"] == 8:
            return httpx.Response(502, text="Bad Gateway")
        return httpx.Response(200, json={"ok": True})

    sb_http = httpx.Client(transport=httpx.MockTransport(sb_handler))
    hook_http = httpx.Client(transport=httpx.MockTransport(hook_handler))
    db = SupabaseClient("https://proj.supabase.co", "sb_secret_test_key", client=sb_http)

    try:
        code, summary = run_watch(
            dry_run=False,
            output_dir=tmp_path / "data",
            user_agent="TrustFeedBot/1.0 (+mailto:ops@real.example)",
            db=db,
            webhook_client=hook_http,
            webhook_url="https://n8n.example.com/webhook/trust-change",
            webhook_secret="secret",
            sleep_fn=NOOP_SLEEP,
            resolver=PUBLIC_IP_RESOLVER,
        )
        assert code == 0
        assert retried_ids == [7, 8]
        assert summary["stale_retried"] == 1
    finally:
        sb_http.close()
        hook_http.close()


def test_failure_threshold_and_robots_skip_not_counted(tmp_path: Path) -> None:
    sources_file = tmp_path / "sources.json"
    sources_file.write_text(
        json.dumps(
            [
                {"id": "1", "vendor_slug": "ok1", "url": "https://ok1.example.com/sub", "fetch_method": "http"},
                {"id": "2", "vendor_slug": "ok2", "url": "https://ok2.example.com/sub", "fetch_method": "http"},
                {"id": "3", "vendor_slug": "ok3", "url": "https://ok3.example.com/sub", "fetch_method": "http"},
                {"id": "4", "vendor_slug": "fail1", "url": "https://fail1.example.com/sub", "fetch_method": "http"},
                {"id": "5", "vendor_slug": "dis", "url": "https://dis.example.com/sub", "fetch_method": "http"},
                {"id": "6", "vendor_slug": "gated", "url": "https://gated.example.com/sub", "fetch_method": "http", "is_gated": True},
            ]
        ),
        encoding="utf-8",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            if request.url.host == "dis.example.com":
                return httpx.Response(200, text="User-agent: *\nDisallow: /sub\n")
            return httpx.Response(404)
        if request.url.host.startswith("fail"):
            return httpx.Response(500, text="Error")
        return httpx.Response(
            200,
            text=(
                "<html><body>"
                "<h1>Subprocessors</h1>"
                "<p>Line 2</p><p>Line 3</p><p>Line 4</p><p>Line 5</p>"
                "</body></html>"
            ),
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        # 1 failed out of 4 attempted = 25% <= 30% -> exit 0.
        code, summary = run_watch(
            dry_run=True,
            sources_file=sources_file,
            http_client=client,
            sleep_fn=NOOP_SLEEP,
            resolver=PUBLIC_IP_RESOLVER,
        )
        assert code == 0
        assert summary["attempted"] == 4
        assert summary["failed"] == 1
        reasons = {item["vendor_slug"]: item["reason"] for item in summary["skipped"]}
        assert reasons["dis"] == "robots_disallowed"
        assert reasons["gated"] == "gated"

        # Now 2 failed out of 4 attempted = 50% > 30% -> exit 1.
        sources_file.write_text(
            json.dumps(
                [
                    {"id": "1", "vendor_slug": "ok1", "url": "https://ok1.example.com/sub", "fetch_method": "http"},
                    {"id": "2", "vendor_slug": "ok2", "url": "https://ok2.example.com/sub", "fetch_method": "http"},
                    {"id": "3", "vendor_slug": "fail1", "url": "https://fail1.example.com/sub", "fetch_method": "http"},
                    {"id": "4", "vendor_slug": "fail2", "url": "https://fail2.example.com/sub", "fetch_method": "http"},
                ]
            ),
            encoding="utf-8",
        )
        code2, summary2 = run_watch(
            dry_run=True,
            sources_file=sources_file,
            http_client=client,
            sleep_fn=NOOP_SLEEP,
            resolver=PUBLIC_IP_RESOLVER,
        )
        assert code2 == 1
        assert summary2["failed"] == 2
    finally:
        client.close()


def test_export_public_data_delay_no_raw_diff_and_ignores_generated_at(tmp_path: Path) -> None:
    captured_params: dict[str, str] = {}

    def sb_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/v1/vendors":
            return httpx.Response(
                200,
                json=[{"slug": "stripe", "name": "Stripe", "category": "payments"}],
            )
        if request.url.path == "/rest/v1/change_logs":
            captured_params.update(dict(request.url.params))
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 10,
                        "source_url": "https://stripe.com/legal/service-providers",
                        "detected_at": "2026-11-20T00:00:00+00:00",
                        "change_type": "subprocessor_added",
                        "confidence": 0.95,
                        "summary": "Added Acme Cloud.",
                        "evidence": "+ Acme Cloud",
                        "entities": ["Acme Cloud"],
                        "effective_date": "2026-12-01",
                        "raw_diff": "SHOULD_NEVER_LEAK",
                        "vendors": {"slug": "stripe", "name": "Stripe"},
                    }
                ],
            )
        return httpx.Response(404)

    sb_http = httpx.Client(transport=httpx.MockTransport(sb_handler))
    db = SupabaseClient("https://proj.supabase.co", "sb_secret_test_key", client=sb_http)
    out_dir = tmp_path / "site" / "data"

    try:
        t1 = datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc)
        res1 = export_public_data(db, out_dir, public_delay_days=7, now=t1)
        assert res1 == {"vendors_written": True, "changes_written": True}
        assert captured_params["verdict"] == "eq.verified"
        assert captured_params["detected_at"] == "lte.2026-11-26T09:00:00+00:00"

        changes_json = json.loads((out_dir / "changes.json").read_text(encoding="utf-8"))
        assert changes_json["disclaimer"] == DISCLAIMER
        assert changes_json["public_delay_days"] == 7
        assert "raw_diff" not in changes_json["changes"][0]
        assert changes_json["changes"][0]["source_url"] == "https://stripe.com/legal/service-providers"

        # Re-exporting later with identical data must NOT rewrite files (ignores generated_at).
        t2 = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)
        res2 = export_public_data(db, out_dir, public_delay_days=7, now=t2)
        assert res2 == {"vendors_written": False, "changes_written": False}
    finally:
        sb_http.close()


def test_rate_limiter_enforces_one_second_delay() -> None:
    slept: list[float] = []
    now = [100.0]

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(min_interval=1.0, sleep_fn=fake_sleep, clock_fn=fake_clock)
    limiter.wait()
    now[0] += 0.25
    limiter.wait()

    assert len(slept) == 1
    assert slept[0] == pytest.approx(0.75)


def test_empty_webhook_env_vars_treated_as_unset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    v1_text = normalize_html(_read_fixture("subprocessors_v1.html"))
    v1_hash = sha256_text(v1_text)
    v2_html = _read_fixture("subprocessors_v2_added.html")

    def sb_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/rest/v1/change_logs":
            return httpx.Response(200, json=[])
        if request.method == "GET" and path == "/rest/v1/vendor_sources":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "src-1",
                        "vendor_id": "v-1",
                        "kind": "subprocessors",
                        "url": "https://vendor.example.com/subprocessors",
                        "fetch_method": "http",
                        "is_gated": False,
                        "is_active": True,
                        "last_hash": v1_hash,
                        "last_text": v1_text,
                        "consecutive_failures": 0,
                        "vendors": {"id": "v-1", "slug": "example", "name": "Example", "is_active": True},
                    }
                ],
            )
        if request.method == "POST" and path == "/rest/v1/change_logs":
            return httpx.Response(201, json=[{"id": 55}])
        if request.method == "PATCH" and path == "/rest/v1/vendor_sources":
            return httpx.Response(204)
        if request.method == "GET" and path == "/rest/v1/vendors":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    def site_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text=v2_html)

    # Case A: empty N8N_WEBHOOK_URL and N8N_WEBHOOK_SECRET (as GitHub Actions passes for missing secrets).
    monkeypatch.setenv("N8N_WEBHOOK_URL", "")
    monkeypatch.setenv("N8N_WEBHOOK_SECRET", "")

    webhook_called = False

    def fail_if_called(_request: httpx.Request) -> httpx.Response:
        nonlocal webhook_called
        webhook_called = True
        return httpx.Response(200)

    sb_http = httpx.Client(transport=httpx.MockTransport(sb_handler))
    site_http = httpx.Client(transport=httpx.MockTransport(site_handler))
    hook_http = httpx.Client(transport=httpx.MockTransport(fail_if_called))
    db = SupabaseClient("https://proj.supabase.co", "sb_secret_test_key", client=sb_http)

    try:
        code, summary = run_watch(
            dry_run=False,
            output_dir=tmp_path / "data_a",
            user_agent="TrustFeedBot/1.0 (+mailto:ops@real.example)",
            db=db,
            http_client=site_http,
            webhook_client=hook_http,
            sleep_fn=NOOP_SLEEP,
            resolver=PUBLIC_IP_RESOLVER,
        )
        assert code == 0
        assert summary["changes"] == 1
        assert not webhook_called
        out = capsys.readouterr().out
        assert "+Acme Cloud Inc. | Cloud hosting | US" in out
    finally:
        hook_http.close()

    # Case B: N8N_WEBHOOK_URL set, but N8N_WEBHOOK_SECRET is empty/whitespace -> no X-Webhook-Secret header sent.
    monkeypatch.setenv("N8N_WEBHOOK_URL", "https://n8n.example.com/webhook/trust-change")
    monkeypatch.setenv("N8N_WEBHOOK_SECRET", "   ")

    seen_headers: list[dict[str, str]] = []

    def capture_hook(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        return httpx.Response(200, json={"ok": True})

    hook_http2 = httpx.Client(transport=httpx.MockTransport(capture_hook))
    try:
        code2, _ = run_watch(
            dry_run=False,
            output_dir=tmp_path / "data_b",
            user_agent="TrustFeedBot/1.0 (+mailto:ops@real.example)",
            db=db,
            http_client=site_http,
            webhook_client=hook_http2,
            sleep_fn=NOOP_SLEEP,
            resolver=PUBLIC_IP_RESOLVER,
        )
        assert code2 == 0
        assert len(seen_headers) == 1
        assert "x-webhook-secret" not in {k.lower() for k in seen_headers[0]}
    finally:
        sb_http.close()
        site_http.close()
        hook_http2.close()


def test_content_sanity_check_blocks_error_challenge_short_missing_keywords_and_status_codes(
    tmp_path: Path,
) -> None:
    error_html = _read_fixture("error_page.html")
    challenge_html = _read_fixture("challenge_page.html")
    short_html = "<html><body><h1>Subprocessors</h1><p>Only two lines.</p></body></html>"
    wrong_page_html = (
        "<html><body>"
        "<h1>Careers</h1><p>Join our team</p><p>Engineering roles</p>"
        "<p>Remote friendly</p><p>Apply today</p>"
        "</body></html>"
    )

    patched_sources: list[dict[str, Any]] = []

    def sb_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/rest/v1/change_logs":
            return httpx.Response(200, json=[])
        if request.method == "GET" and path == "/rest/v1/vendor_sources":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "src-error",
                        "vendor_id": "v-1",
                        "kind": "subprocessors",
                        "url": "https://err.example.com/sub",
                        "fetch_method": "http",
                        "is_gated": False,
                        "is_active": True,
                        "last_hash": None,
                        "last_text": None,
                        "consecutive_failures": 0,
                        "vendors": {"id": "v-1", "slug": "err", "name": "Err", "is_active": True},
                    },
                    {
                        "id": "src-challenge",
                        "vendor_id": "v-2",
                        "kind": "subprocessors",
                        "url": "https://chal.example.com/sub",
                        "fetch_method": "http",
                        "is_gated": False,
                        "is_active": True,
                        "last_hash": None,
                        "last_text": None,
                        "consecutive_failures": 0,
                        "vendors": {"id": "v-2", "slug": "chal", "name": "Chal", "is_active": True},
                    },
                    {
                        "id": "src-short",
                        "vendor_id": "v-3",
                        "kind": "subprocessors",
                        "url": "https://short.example.com/sub",
                        "fetch_method": "http",
                        "is_gated": False,
                        "is_active": True,
                        "last_hash": None,
                        "last_text": None,
                        "consecutive_failures": 0,
                        "vendors": {"id": "v-3", "slug": "short", "name": "Short", "is_active": True},
                    },
                    {
                        "id": "src-nokw",
                        "vendor_id": "v-4",
                        "kind": "subprocessors",
                        "url": "https://nokw.example.com/sub",
                        "fetch_method": "http",
                        "is_gated": False,
                        "is_active": True,
                        "last_hash": None,
                        "last_text": None,
                        "consecutive_failures": 0,
                        "vendors": {"id": "v-4", "slug": "nokw", "name": "NoKw", "is_active": True},
                    },
                    {
                        "id": "src-403",
                        "vendor_id": "v-5",
                        "kind": "subprocessors",
                        "url": "https://s403.example.com/sub",
                        "fetch_method": "http",
                        "is_gated": False,
                        "is_active": True,
                        "last_hash": None,
                        "last_text": None,
                        "consecutive_failures": 0,
                        "vendors": {"id": "v-5", "slug": "s403", "name": "S403", "is_active": True},
                    },
                    {
                        "id": "src-429",
                        "vendor_id": "v-6",
                        "kind": "subprocessors",
                        "url": "https://s429.example.com/sub",
                        "fetch_method": "http",
                        "is_gated": False,
                        "is_active": True,
                        "last_hash": None,
                        "last_text": None,
                        "consecutive_failures": 0,
                        "vendors": {"id": "v-6", "slug": "s429", "name": "S429", "is_active": True},
                    },
                    {
                        "id": "src-503",
                        "vendor_id": "v-7",
                        "kind": "subprocessors",
                        "url": "https://s503.example.com/sub",
                        "fetch_method": "http",
                        "is_gated": False,
                        "is_active": True,
                        "last_hash": None,
                        "last_text": None,
                        "consecutive_failures": 0,
                        "vendors": {"id": "v-7", "slug": "s503", "name": "S503", "is_active": True},
                    },
                ],
            )
        if request.method == "PATCH" and path == "/rest/v1/vendor_sources":
            patched_sources.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(204)
        if request.method == "GET" and path == "/rest/v1/vendors":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    def site_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        host = request.url.host
        if host == "err.example.com":
            return httpx.Response(200, text=error_html)
        if host == "chal.example.com":
            return httpx.Response(200, text=challenge_html)
        if host == "short.example.com":
            return httpx.Response(200, text=short_html)
        if host == "nokw.example.com":
            return httpx.Response(200, text=wrong_page_html)
        if host == "s403.example.com":
            return httpx.Response(403, text="Forbidden")
        if host == "s429.example.com":
            return httpx.Response(429, text="Too Many Requests")
        if host == "s503.example.com":
            return httpx.Response(503, text="Service Unavailable")
        return httpx.Response(404)

    sb_http = httpx.Client(transport=httpx.MockTransport(sb_handler))
    site_http = httpx.Client(transport=httpx.MockTransport(site_handler))
    db = SupabaseClient("https://proj.supabase.co", "sb_secret_test_key", client=sb_http)

    try:
        code, summary = run_watch(
            dry_run=False,
            output_dir=tmp_path / "data",
            user_agent="TrustFeedBot/1.0 (+mailto:ops@real.example)",
            db=db,
            http_client=site_http,
            sleep_fn=NOOP_SLEEP,
            resolver=PUBLIC_IP_RESOLVER,
        )
        assert code == 1
        assert summary["attempted"] == 7
        assert summary["failed"] == 7
        assert summary["baselines"] == 0
        # Every failure incremented consecutive_failures and stored NO baseline.
        assert len(patched_sources) == 7
        for patch in patched_sources:
            assert patch["consecutive_failures"] == 1
            assert "last_hash" not in patch
            assert "last_text" not in patch
    finally:
        sb_http.close()
        site_http.close()


def test_negative_sources_file_stores_no_baselines_and_reports_failed_2(tmp_path: Path) -> None:
    neg_sources = Path(__file__).parent.parent / "sources.negative.json"
    state_file = tmp_path / ".local_state_negative.json"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.host == "stripe.com":
            return httpx.Response(404, text="Not Found")
        if request.url.host == "example.com":
            return httpx.Response(
                200,
                text=(
                    "<html><body>"
                    "<h1>Example Domain</h1>"
                    "<p>This domain is for use in illustrative examples.</p>"
                    "<p>You may use this domain in literature without prior coordination.</p>"
                    "<p>More information is available from IANA.</p>"
                    "<p>No compliance register appears here.</p>"
                    "</body></html>"
                ),
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        code, summary = run_watch(
            dry_run=True,
            sources_file=neg_sources,
            state_file=state_file,
            http_client=client,
            sleep_fn=NOOP_SLEEP,
            resolver=PUBLIC_IP_RESOLVER,
        )
        assert code == 1
        assert summary["attempted"] == 2
        assert summary["failed"] == 2
        assert summary["baselines"] == 0
        assert json.loads(state_file.read_text(encoding="utf-8")) == {}
    finally:
        client.close()


def test_per_source_timing_logged_and_slow_source_warns(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sources_file = tmp_path / "sources.json"
    sources_file.write_text(
        json.dumps(
            [
                {
                    "id": "fast-1",
                    "vendor_slug": "fastvendor",
                    "kind": "subprocessors",
                    "url": "https://fast.example.com/sub",
                    "fetch_method": "http",
                },
                {
                    "id": "slow-1",
                    "vendor_slug": "slowvendor",
                    "kind": "subprocessors",
                    "url": "https://slow.example.com/sub",
                    "fetch_method": "http",
                },
            ]
        ),
        encoding="utf-8",
    )

    valid_html = _read_fixture("subprocessors_v1.html")
    now = [0.0]

    def fake_clock() -> float:
        return now[0]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.host == "fast.example.com":
            now[0] += 0.5
        elif request.url.host == "slow.example.com":
            now[0] += 12.5
        return httpx.Response(200, text=valid_html)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        with caplog.at_level("INFO", logger="trust_feed.watch"):
            code, summary = run_watch(
                dry_run=True,
                sources_file=sources_file,
                http_client=client,
                sleep_fn=NOOP_SLEEP,
                clock_fn=fake_clock,
                resolver=PUBLIC_IP_RESOLVER,
            )

        assert code == 0
        timings = {t["vendor_slug"]: t for t in summary["timings"]}
        assert timings["fastvendor"]["duration_s"] == pytest.approx(0.5)
        assert timings["slowvendor"]["duration_s"] == pytest.approx(12.5)

        warnings = [r.message for r in caplog.records if r.levelname == "WARNING"]
        assert any("Slow source slowvendor" in msg for msg in warnings)
        assert not any("Slow source fastvendor" in msg for msg in warnings)

        infos = [r.message for r in caplog.records if r.levelname == "INFO"]
        assert any("timings=[" in msg and "fastvendor=0.50s(ok)" in msg and "slowvendor=12.50s(ok)" in msg for msg in infos)
    finally:
        client.close()


def test_fetch_http_auto_detects_pdf_and_rejects_binary_and_strips_nul(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scraper import watch as watch_mod

    assert "\x00" not in watch_mod.normalize_lines("Hello\x00World\x07\nSubprocessor list")
    assert watch_mod.normalize_lines("Hello\x00World\x07\nSubprocessor list") == "HelloWorld\nSubprocessor list"

    extracted_calls: list[bytes] = []

    def fake_extract_pdf(pdf_bytes: bytes) -> str:
        extracted_calls.append(pdf_bytes)
        return "Subprocessor List\nAWS | Hosting | US\nStripe | Payments | US\nCloudflare | CDN | Global\nSlack | Comms | US"

    monkeypatch.setattr(watch_mod, "_extract_pdf_bytes", fake_extract_pdf)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/pdf-page":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/pdf"},
                content=b"%PDF-1.4\n\x00\x01binary",
            )
        if request.url.path == "/binary-blob":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/octet-stream"},
                content=b"\x89PNG\r\n\x1a\n\x00\x00",
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        text = watch_mod.fetch_http(
            client,
            "https://vendor.example.com/pdf-page",
            user_agent="TrustFeedBot/1.0",
            resolver=PUBLIC_IP_RESOLVER,
        )
        assert "Subprocessor List" in text
        assert len(extracted_calls) == 1

        with pytest.raises(ExtractionError):
            watch_mod.fetch_http(
                client,
                "https://vendor.example.com/binary-blob",
                user_agent="TrustFeedBot/1.0",
                resolver=PUBLIC_IP_RESOLVER,
            )
    finally:
        client.close()


def test_flapping_change_rejected_by_second_fetch(tmp_path: Path) -> None:
    v1_html = _read_fixture("subprocessors_v1.html")
    v1_text = normalize_html(v1_html)
    v1_hash = sha256_text(v1_text)
    v2_html = _read_fixture("subprocessors_v2_added.html")
    v3_html = v2_html.replace("Acme Cloud Inc.", "Transient Edge Corp.")

    inserted_logs: list[dict[str, Any]] = []
    patched_sources: list[dict[str, Any]] = []
    webhook_called = False

    def sb_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/rest/v1/change_logs":
            return httpx.Response(200, json=[])
        if request.method == "GET" and path == "/rest/v1/vendor_sources":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "src-revert",
                        "vendor_id": "v-1",
                        "kind": "subprocessors",
                        "url": "https://revert.example.com/subprocessors",
                        "fetch_method": "http",
                        "is_gated": False,
                        "is_active": True,
                        "last_hash": v1_hash,
                        "last_text": v1_text,
                        "consecutive_failures": 0,
                        "vendors": {"id": "v-1", "slug": "revert", "name": "Revert", "is_active": True},
                    },
                    {
                        "id": "src-unstable",
                        "vendor_id": "v-2",
                        "kind": "subprocessors",
                        "url": "https://unstable.example.com/subprocessors",
                        "fetch_method": "http",
                        "is_gated": False,
                        "is_active": True,
                        "last_hash": v1_hash,
                        "last_text": v1_text,
                        "consecutive_failures": 0,
                        "vendors": {"id": "v-2", "slug": "unstable", "name": "Unstable", "is_active": True},
                    },
                ],
            )
        if request.method == "POST" and path == "/rest/v1/change_logs":
            inserted_logs.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=[{"id": 1}])
        if request.method == "PATCH" and path == "/rest/v1/vendor_sources":
            patched_sources.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(204)
        if request.method == "GET" and path == "/rest/v1/vendors":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    fetch_counts = {"revert.example.com": 0, "unstable.example.com": 0}

    def site_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        host = request.url.host
        fetch_counts[host] += 1
        if host == "revert.example.com":
            # Fetch 1 sees v2, confirmation fetch reverts to v1.
            return httpx.Response(200, text=v2_html if fetch_counts[host] == 1 else v1_html)
        if host == "unstable.example.com":
            # Fetch 1 sees v2, confirmation fetch sees v3 (different hash).
            return httpx.Response(200, text=v2_html if fetch_counts[host] == 1 else v3_html)
        return httpx.Response(404)

    def hook_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal webhook_called
        webhook_called = True
        return httpx.Response(200)

    sb_http = httpx.Client(transport=httpx.MockTransport(sb_handler))
    site_http = httpx.Client(transport=httpx.MockTransport(site_handler))
    hook_http = httpx.Client(transport=httpx.MockTransport(hook_handler))
    db = SupabaseClient("https://proj.supabase.co", "sb_secret_test_key", client=sb_http)

    try:
        code, summary = run_watch(
            dry_run=False,
            output_dir=tmp_path / "data",
            user_agent="TrustFeedBot/1.0 (+mailto:ops@real.example)",
            db=db,
            http_client=site_http,
            webhook_client=hook_http,
            webhook_url="https://n8n.example.com/webhook/trust-change",
            webhook_secret="secret",
            sleep_fn=NOOP_SLEEP,
            resolver=PUBLIC_IP_RESOLVER,
        )
        assert code == 0
        assert summary["attempted"] == 2
        assert summary["succeeded"] == 2
        assert summary["failed"] == 0
        assert summary["changes"] == 0
        assert summary["flaps"] == 2
        assert fetch_counts == {"revert.example.com": 2, "unstable.example.com": 2}
        assert inserted_logs == []
        assert not webhook_called
        assert len(patched_sources) == 2
        for patch in patched_sources:
            assert "last_hash" not in patch
            assert "last_text" not in patch
    finally:
        sb_http.close()
        site_http.close()
        hook_http.close()
