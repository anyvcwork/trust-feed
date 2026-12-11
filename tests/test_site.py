import json
from pathlib import Path

from scraper.watch import DISCLAIMER

ROOT = Path(__file__).parent.parent
SITE_DIR = ROOT / "site"


def test_site_assets_exist_and_have_disclaimer_and_no_em_dashes() -> None:
    index_html = (SITE_DIR / "index.html").read_text(encoding="utf-8")
    trust_html = (SITE_DIR / "trust.html").read_text(encoding="utf-8")
    styles_css = (SITE_DIR / "styles.css").read_text(encoding="utf-8")
    app_js = (SITE_DIR / "app.js").read_text(encoding="utf-8")
    headers = (SITE_DIR / "_headers").read_text(encoding="utf-8")

    assert DISCLAIMER in index_html
    assert DISCLAIMER in trust_html
    assert DISCLAIMER in app_js
    assert "mailto:hanashrayn@gmail.com" in index_html
    assert "Content-Security-Policy" in headers
    assert "style=" not in index_html
    assert "style=" not in trust_html

    # Tightened compliance claims and subprocessor disclosure checks.
    assert "Brevo" in trust_html
    assert "founder-labeled" in index_html.lower()
    assert "founder-labeled" in trust_html.lower()
    assert "44/44" in index_html and "48/48" in index_html
    assert "within 24 hours" in index_html.lower()
    assert "instant" not in index_html.lower()
    assert "Live" in index_html and "Pilot" in index_html and "Planned" in index_html

    for name, content in (
        ("index.html", index_html),
        ("trust.html", trust_html),
        ("styles.css", styles_css),
        ("app.js", app_js),
        ("_headers", headers),
    ):
        assert "\u2014" not in content, f"Unexpected em-dash in site/{name}"


def test_site_browser_code_has_no_secrets_supabase_calls_or_innerhtml() -> None:
    app_js = (SITE_DIR / "app.js").read_text(encoding="utf-8")
    index_html = (SITE_DIR / "index.html").read_text(encoding="utf-8")

    combined = app_js + "\n" + index_html
    for forbidden in ("supabase.co", "sb_secret_", "apikey", "Authorization", "innerHTML"):
        assert forbidden not in combined, f"Forbidden token '{forbidden}' found in browser code"

    # Must read only local static JSON files.
    assert "./data/vendors.json" in app_js
    assert "./data/changes.json" in app_js
    # Must validate external URLs to https only.
    assert 'protocol === "https:"' in app_js


def test_exported_site_data_json_contract_if_present() -> None:
    vendors_path = SITE_DIR / "data" / "vendors.json"
    changes_path = SITE_DIR / "data" / "changes.json"

    if vendors_path.exists():
        vendors_data = json.loads(vendors_path.read_text(encoding="utf-8"))
        assert vendors_data.get("disclaimer") == DISCLAIMER
        assert isinstance(vendors_data.get("vendors"), list)

    if changes_path.exists():
        changes_data = json.loads(changes_path.read_text(encoding="utf-8"))
        assert changes_data.get("disclaimer") == DISCLAIMER
        assert isinstance(changes_data.get("changes"), list)
        for item in changes_data["changes"]:
            assert "raw_diff" not in item
