import json

import pytest

from search_evidence.cli import parser
from search_evidence.core import EvidenceError
from search_evidence.importers import import_json
from search_evidence.mcp_server import Collect, Traffic
from search_evidence.providers import Providers


def test_separate_google_sources_and_resume(service, monkeypatch):
    client = Providers(service.profile, service.store)
    calls = []

    def google(path, body):
        calls.append(body)
        ai = body.get("scope", "overall") == "generativeAi"
        assert body["type"] == "web"
        row = {"clicks": 2 if ai else 5, "impressions": 20, "keys": []}
        if not ai:
            row["position"] = 2.5
        return {"rows": [row], "responseAggregationType": "byProperty"}

    monkeypatch.setattr(client, "google", google)
    args = dict(sources=["gsc", "gsc_ai"], tables=["totals"], daily=False)
    result = client.collect("2026-07-01", "2026-07-28", **args)
    assert result["complete"] and len(calls) == 2
    both = service.traffic(table="totals")
    ai = service.traffic(source="gsc_ai", table="totals")
    assert both["rows"][0]["metrics"]["clicks"] == 5
    assert ai["snapshot"]["coverage"]["included_in"] == "gsc"
    assert ai["snapshot"]["request"]["scope"] == "generativeAi"
    assert ai["rows"][0]["metrics"] == dict(
        clicks=2, impressions=20, ctr=0.1, position=None, missing={"position": "unsupported"}
    )
    with pytest.raises(EvidenceError, match="comparison_conditions_mismatch"):
        service.compare(both["snapshot"]["id"], ai["snapshot"]["id"])
    with pytest.raises(EvidenceError, match="snapshot_source_mismatch"):
        service.traffic(source="gsc", snapshot_id=ai["snapshot"]["id"])
    client.collect("2026-07-01", "2026-07-28", **args, resume=result["job"])
    assert len(calls) == 2
    with pytest.raises(EvidenceError, match="resume_scope_mismatch"):
        client.collect("2026-07-01", "2026-07-28", **{**args, "sources": ["gsc"]}, resume=result["job"])
    prior = client.collect("2026-06-01", "2026-06-28", sources=["gsc_ai"], tables=["totals"], daily=False)
    delta = service.compare(prior["snapshots"][0]["id"], ai["snapshot"]["id"])["rows"][0]["metrics"]
    assert delta["clicks"]["absolute"] == 0 and delta["position"]["absolute"] is None


def test_ai_default_tables_and_interfaces(service, monkeypatch):
    client = Providers(service.profile, service.store)
    calls = []

    def google(path, body):
        calls.append(body["dimensions"])
        return {}

    monkeypatch.setattr(client, "google", google)
    inputs = Collect(start="2026-05-18", end="2026-05-18", sources=["gsc_ai"])
    assert client.collect(**inputs.model_dump())["complete"]
    assert calls == [[], ["page"], ["date"], ["country"], ["device"]]
    assert service.traffic(**Traffic(source="gsc_ai").model_dump())["rows"] == []
    assert parser().parse_args(["traffic", "--source", "gsc_ai"]).source == "gsc_ai"
    assert (
        parser().parse_args("collect --sources gsc_ai --start 2026-05-18 --end 2026-05-18".split()).tables
        is None
    )
    for table in ("queries", "page_queries"):
        with pytest.raises(EvidenceError, match="unsupported_google_ai"):
            client.collect("2026-05-18", "2026-05-18", sources=["gsc_ai"], tables=[table])
    with pytest.raises(EvidenceError, match="unsupported_google_ai"):
        client.collect("2026-05-17", "2026-05-18", sources=["gsc_ai"])
    assert len(calls) == 5


def test_incompatible_google_response_is_not_ai(service, monkeypatch):
    client = Providers(service.profile, service.store)
    monkeypatch.setattr(
        client, "google", lambda *args: {"rows": [{"clicks": 3, "impressions": 12, "position": 2}]}
    )
    result = client.collect("2026-06-01", "2026-06-01", sources=["gsc_ai"], tables=["totals"])
    assert not result["complete"]
    assert result["snapshots"][0]["error"] == "unexpected_google_ai_position"
    assert service.traffic(source="gsc_ai", table="totals")["rows"] == []


def test_import_keeps_scopes_separate(service, tmp_path):
    def source(scope, clicks):
        return {
            "status": "available",
            "scope": scope,
            "pages": {
                "start": "2026-06-01",
                "end": "2026-06-28",
                "dimensions": ["page"],
                "may_be_truncated": False,
                "response_aggregation_type": "byPage",
                "rows": [{"keys": ["https://example.com/a/"], "clicks": clicks, "impressions": 30}],
            },
        }

    report = {
        "version": 2,
        "captured_at": "2026-07-03T00:00:00Z",
        "site": service.profile.site,
        "sources": {"gsc": source("overall", 4), "gsc_ai": source("generativeAi", 2)},
    }
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report))
    import_json(service.store, service.profile.site, path)
    assert service.traffic()["rows"][0]["metrics"]["clicks"] == 4
    assert service.traffic(source="gsc_ai")["rows"][0]["metrics"]["clicks"] == 2
    report["sources"]["gsc_ai"]["scope"] = "overall"
    path.write_text(json.dumps(report))
    with pytest.raises(EvidenceError, match="google_scope_mismatch"):
        import_json(service.store, service.profile.site, path)


def test_ai_priorities_break_ties_without_changing_protection(service, monkeypatch):
    from search_evidence import audit

    monkeypatch.setattr(audit, "now", lambda: "2026-07-02T12:00:00Z")
    client = Providers(service.profile, service.store)

    def google(*args):
        return {
            "rows": [
                {"keys": [f"https://example.com/{name}/"], "clicks": clicks, "impressions": n}
                for name, clicks, n in [("a", 0, 10), ("b", 0, 190), ("c", 2, 100)]
            ],
            "responseAggregationType": "byPage",
        }

    monkeypatch.setattr(client, "google", google)
    client.collect("2026-06-01", "2026-06-28", sources=["gsc_ai"], tables=["pages"], daily=False)
    aid = service.store.artifact(
        "audit",
        {
            "property": service.profile.site,
            "pages": [
                {"url": f"https://example.com/{name}/", "findings": [{"category": "quality"}], "file": name}
                for name in "abc"
            ],
        },
    )
    pages = service.priorities(aid)["rows"]
    assert [p["file"] for p in pages] == ["c", "b", "a"]
    assert pages[1]["ai_review_signal"]["impressions"] == 190
    assert pages[0]["url_action"] == "keep_url"
    monkeypatch.setattr(audit, "now", lambda: "2026-07-30T12:00:00Z")
    assert [p["file"] for p in service.priorities(aid)["rows"]] == ["c", "a", "b"]
