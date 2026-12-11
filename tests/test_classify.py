import json
from typing import Any

import httpx

from scraper.classify import (
    ClassifySupabaseClient,
    build_alert_messages,
    parse_llm_output,
    prefilter_diff,
    run_classify,
)
from scraper.watch import DISCLAIMER

NOOP_SLEEP = lambda _seconds: None


def test_prefilter_diff_noise_only_vs_real_changes_and_cap() -> None:
    noise_diff = "\n".join(
        [
            "--- previous",
            "+++ current",
            "@@ -1,3 +1,3 @@",
            "-Last updated: December 1, 2026",
            "+Last updated: December 3, 2026",
            "-Copyright 2025 Acme",
            "+Copyright 2026 Acme",
            "- ",
            "+ .",
        ]
    )
    filtered, skip_llm, truncated = prefilter_diff(noise_diff)
    assert skip_llm is True
    assert filtered == ""
    assert truncated is False

    real_diff = "\n".join(
        [
            "--- previous",
            "+++ current",
            "@@ -4,2 +4,3 @@",
            " Stripe, Inc. | Payment processing | US",
            "+Acme Cloud Inc. | Cloud hosting | US",
        ]
    )
    filtered2, skip_llm2, truncated2 = prefilter_diff(real_diff)
    assert skip_llm2 is False
    assert truncated2 is False
    assert filtered2 == "+Acme Cloud Inc. | Cloud hosting | US"

    huge_diff = "\n".join(f"+Vendor {i} | Cloud hosting | EU" for i in range(400))
    filtered3, skip_llm3, truncated3 = prefilter_diff(huge_diff)
    assert skip_llm3 is False
    assert truncated3 is True
    assert len(filtered3) == 6_000

    # Raw diff that hit MAX_DIFF_CHARS (12,000) must report truncated=True even if kept lines are < 6,000.
    padded_context = "\n".join(f" Unchanged context line {i:04d} padding text" for i in range(300))
    raw_12k = ("+Real Corp | Cloud | US\n" + padded_context)[:12_000]
    assert len(raw_12k) == 12_000
    filtered4, skip_llm4, truncated4 = prefilter_diff(raw_12k)
    assert skip_llm4 is False
    assert len(filtered4) < 6_000
    assert truncated4 is True


def test_parse_llm_output_confidence_guardrails_and_fail_open() -> None:
    good = parse_llm_output(
        '```json\n{"verdict":"verified","change_type":"subprocessor_added","confidence":0.94,'
        '"entities":["Acme Cloud Inc."],"effective_date":"2026-12-15",'
        '"summary":"Added Acme Cloud Inc. for US cloud hosting.","evidence":"+Acme Cloud Inc. | Cloud hosting | US"}\n```'
    )
    assert good["verdict"] == "verified"
    assert good["change_type"] == "subprocessor_added"
    assert good["confidence"] == 0.94
    assert good["entities"] == ["Acme Cloud Inc."]
    assert good["effective_date"] == "2026-12-15"

    # Low-confidence verified -> downgraded to needs_review.
    low_ver = parse_llm_output(
        '{"verdict":"verified","change_type":"subprocessor_added","confidence":0.72,"summary":"Maybe added"}'
    )
    assert low_ver["verdict"] == "needs_review"

    # High-confidence verified with generic change_type="other" -> downgraded to needs_review.
    other_ver = parse_llm_output(
        '{"verdict":"verified","change_type":"other","confidence":0.95,"summary":"Added legal footer link"}'
    )
    assert other_ver["verdict"] == "needs_review"

    # Low-confidence noise -> upgraded to needs_review.
    low_noise = parse_llm_output(
        '{"verdict":"noise","change_type":"other","confidence":0.65,"summary":"Probably formatting"}'
    )
    assert low_noise["verdict"] == "needs_review"

    # Invalid JSON -> fail open to needs_review.
    broken = parse_llm_output("not valid json at all")
    assert broken["verdict"] == "needs_review"
    assert broken["confidence"] == 0.0


def test_build_alert_messages_includes_source_link_and_disclaimer() -> None:
    msgs = build_alert_messages(
        {
            "vendor_name": "Stripe",
            "vendor_slug": "stripe",
            "change_type": "subprocessor_added",
            "summary": "Added Acme Cloud Inc. for cloud hosting.",
            "evidence": "+Acme Cloud Inc. | Cloud hosting | US",
            "entities": ["Acme Cloud Inc."],
            "effective_date": "2026-12-15",
            "source_url": "https://stripe.com/legal/service-providers",
        }
    )
    assert "https://stripe.com/legal/service-providers" in msgs["slack_payload"]["text"]
    assert DISCLAIMER in msgs["slack_payload"]["text"]
    assert "https://stripe.com/legal/service-providers" in msgs["email_html"]
    assert DISCLAIMER in msgs["email_html"]


def test_classify_live_flow_rpc_slack_ssrf_guard_email_and_notified_at(
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USER", "mailer")
    monkeypatch.setenv("SMTP_PASSWORD", "pass123")
    monkeypatch.setenv("ALERT_FROM_EMAIL", "Trust Feed <alerts@example.com>")

    rpc_calls: list[dict[str, Any]] = []
    notified_patches: list[dict[str, Any]] = []
    slack_urls_posted: list[str] = []
    sent_emails: list[Any] = []

    class FakeSMTP:
        def __init__(self, host: str, port: int, timeout: int = 15) -> None:
            self.host = host
            self.port = port

        def __enter__(self) -> "FakeSMTP":
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def ehlo(self) -> None:
            return None

        def starttls(self) -> None:
            return None

        def login(self, _user: str, _pw: str) -> None:
            return None

        def send_message(self, msg: Any) -> None:
            sent_emails.append(msg)

    def sb_handler(request: httpx.Request) -> httpx.Response:
        # Supabase secret key ONLY in apikey header, NEVER Authorization.
        assert request.headers.get("apikey") == "sb_secret_test"
        assert "authorization" not in {k.lower() for k in request.headers.keys()}

        path = request.url.path
        if request.method == "GET" and path == "/rest/v1/change_logs":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 101,
                        "vendor_id": "v-stripe",
                        "source_url": "https://stripe.com/legal/service-providers",
                        "raw_diff": "+Acme Cloud Inc. | Cloud hosting | US",
                        "detected_at": "2026-12-10T03:00:00+00:00",
                        "vendors": {"slug": "stripe", "name": "Stripe"},
                    }
                ],
            )
        if request.method == "POST" and path == "/rest/v1/rpc/record_classification":
            body = json.loads(request.content.decode("utf-8"))
            rpc_calls.append(body)
            return httpx.Response(
                200,
                json={"id": 101, "vendor_id": "v-stripe", "vendor_name": "Stripe", "vendor_slug": "stripe"},
            )
        if request.method == "POST" and path == "/rest/v1/rpc/get_alert_recipients":
            return httpx.Response(
                200,
                json=[
                    {
                        "subscriber_id": "sub-1",
                        "email": "dpo@customer.example",
                        "full_name": "DPO One",
                        "slack_webhook_url": "https://hooks.slack.com/services/T000/B000/XXX",
                        "channel": "both",
                        "unsubscribe_token": "tok-1",
                    },
                    {
                        "subscriber_id": "sub-2",
                        "email": None,
                        "full_name": "Bad Webhook",
                        "slack_webhook_url": "https://evil.example.com/steal",
                        "channel": "slack",
                        "unsubscribe_token": "tok-2",
                    },
                ],
            )
        if request.method == "PATCH" and path == "/rest/v1/change_logs":
            notified_patches.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(204)
        return httpx.Response(404)

    def llm_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer gemini-test-key"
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
                                    "confidence": 0.96,
                                    "entities": ["Acme Cloud Inc."],
                                    "effective_date": "2026-12-20",
                                    "summary": "Stripe added Acme Cloud Inc. for US cloud hosting.",
                                    "evidence": "+Acme Cloud Inc. | Cloud hosting | US",
                                }
                            )
                        }
                    }
                ]
            },
        )

    def alert_handler(request: httpx.Request) -> httpx.Response:
        slack_urls_posted.append(str(request.url))
        payload = json.loads(request.content.decode("utf-8"))
        assert DISCLAIMER in payload["text"]
        assert "https://stripe.com/legal/service-providers" in payload["text"]
        return httpx.Response(200, text="ok")

    sb_http = httpx.Client(transport=httpx.MockTransport(sb_handler))
    llm_http = httpx.Client(transport=httpx.MockTransport(llm_handler))
    alert_http = httpx.Client(transport=httpx.MockTransport(alert_handler))
    db = ClassifySupabaseClient("https://proj.supabase.co", "sb_secret_test", client=sb_http)

    try:
        code, summary = run_classify(
            dry_run=False,
            db=db,
            llm_client=llm_http,
            alert_client=alert_http,
            api_key="gemini-test-key",
            llm_model="gemini-3.5-flash-lite",
            smtp_factory=FakeSMTP,
            sleep_fn=NOOP_SLEEP,
        )
        assert code == 0
        assert summary["processed"] == 1
        assert summary["verified"] == 1
        assert summary["llm_calls"] == 1
        assert summary["slack_sent"] == 1
        assert summary["email_sent"] == 1

        assert len(rpc_calls) == 1
        assert rpc_calls[0]["p_change_log_id"] == 101
        assert rpc_calls[0]["p_verdict"] == "verified"
        assert rpc_calls[0]["p_llm_model"] == "gemini-3.5-flash-lite"

        # Non-Slack webhook was blocked by SSRF guard.
        assert slack_urls_posted == ["https://hooks.slack.com/services/T000/B000/XXX"]
        assert len(sent_emails) == 1
        assert len(notified_patches) == 1
        assert "notified_at" in notified_patches[0]
    finally:
        sb_http.close()
        llm_http.close()
        alert_http.close()


def test_classify_noise_only_skips_llm_and_llm_error_fails_open() -> None:
    rpc_calls: list[dict[str, Any]] = []
    llm_call_count = 0

    def sb_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/rest/v1/change_logs":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 201,
                        "vendor_id": "v-1",
                        "source_url": "https://vendor.example.com/sub",
                        "raw_diff": "-Last updated: Dec 1\n+Last updated: Dec 2",
                        "vendors": {"slug": "v1", "name": "V1"},
                    },
                    {
                        "id": 202,
                        "vendor_id": "v-2",
                        "source_url": "https://vendor2.example.com/sub",
                        "raw_diff": "+New Subprocessor LLC | Storage | EU",
                        "vendors": {"slug": "v2", "name": "V2"},
                    },
                ],
            )
        if request.method == "POST" and path == "/rest/v1/rpc/record_classification":
            body = json.loads(request.content.decode("utf-8"))
            rpc_calls.append(body)
            return httpx.Response(
                200,
                json={"id": body["p_change_log_id"], "vendor_slug": body["p_vendor_slug"], "vendor_name": "V"},
            )
        return httpx.Response(404)

    def failing_llm_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal llm_call_count
        llm_call_count += 1
        return httpx.Response(503, text="Service Unavailable")

    sb_http = httpx.Client(transport=httpx.MockTransport(sb_handler))
    llm_http = httpx.Client(transport=httpx.MockTransport(failing_llm_handler))
    db = ClassifySupabaseClient("https://proj.supabase.co", "sb_secret_test", client=sb_http)

    try:
        code, summary = run_classify(
            dry_run=False,
            db=db,
            llm_client=llm_http,
            api_key="gemini-test-key",
            sleep_fn=NOOP_SLEEP,
        )
        assert code == 0
        assert summary["noise"] == 1
        assert summary["needs_review"] == 1
        # Row 201 skipped LLM; Row 202 retried (1 + 2 = 3 attempts) and failed open.
        assert llm_call_count == 3
        assert rpc_calls[0]["p_verdict"] == "noise"
        assert rpc_calls[0]["p_llm_model"] is None
        assert rpc_calls[1]["p_verdict"] == "needs_review"
    finally:
        sb_http.close()
        llm_http.close()


def test_classify_skips_cleanly_when_api_key_unset(monkeypatch: Any) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    code, summary = run_classify(dry_run=False)
    assert code == 0
    assert summary["skipped_no_api_key"] is True


def test_classify_script_runs_directly_by_file_path() -> None:
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).parent.parent
    res = subprocess.run(
        [sys.executable, str(root / "scraper" / "classify.py"), "--help"],
        cwd=str(root),
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0
    assert "--fixture-diff" in res.stdout
