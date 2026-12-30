from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from trend_seismograph.config import load_config
from trend_seismograph.fetchers.arxiv import ArxivFetcher, arxiv_coverage_warning
from trend_seismograph.fetchers.base import FetchResult
from trend_seismograph.fetchers.github import GitHubFetcher
from trend_seismograph.qa import qa_daily, qa_hourly
from trend_seismograph.reports.generator import run_daily
from trend_seismograph.reports.hourly import run_hourly
from trend_seismograph.storage.file_store import FileStore

START = datetime(2026, 12, 30, tzinfo=UTC)
ATOM_START = '<feed xmlns="http://www.w3.org/2005/Atom">'
ENTRY = """
<entry>
  <id>https://arxiv.org/abs/2612.12345v1</id>
  <title>World model for robotics</title>
  <summary>World model for robotics and planning.</summary>
  <published>2026-12-30T00:01:00Z</published>
  <updated>2026-12-30T00:01:00Z</updated>
  <author><name>Example Author</name></author>
  <category term="cs.AI"/>
</entry>
"""
ERROR_ENTRY = """
<entry>
  <id>http://arxiv.org/api/errors#incorrect_search_query</id>
  <title>Error</title>
  <summary>Incorrect search query</summary>
</entry>
"""


def atom(entries=""):
    return f"{ATOM_START}{entries}</feed>"


@pytest.fixture(autouse=True)
def skip_rate_limit_delay(monkeypatch):
    monkeypatch.setattr("trend_seismograph.fetchers.arxiv.time.sleep", lambda _: None)


def test_query_encoding_and_real_entry_shape(monkeypatch):
    def get_text(self, url, *, params):
        prepared = requests.Request("GET", url, params=params).prepare()
        assert prepared.url is not None
        decoded = parse_qs(urlsplit(prepared.url).query)
        assert decoded["search_query"] == ["cat:cs.AI OR cat:cs.LG OR cat:stat.ML"]
        assert "%2BOR%2B" not in prepared.url
        assert decoded["sortBy"] == ["submittedDate"]
        assert decoded["sortOrder"] == ["descending"]
        assert decoded["max_results"] == ["5"]
        return atom(ENTRY)

    monkeypatch.setattr(ArxivFetcher, "get_text", get_text)
    result = ArxivFetcher().fetch(
        start=START, end=START, categories=["cs.AI", "cs.LG", "stat.ML"], max_results=5
    )
    assert result.ok and not result.partial
    assert len(result.items) == 1
    assert result.items[0]["external_id"] == "2612.12345v1"
    assert arxiv_coverage_warning([result.status()]) is None


@pytest.mark.parametrize(
    ("feed", "ok", "error"),
    [
        (atom(), True, None),
        (atom(ERROR_ENTRY), False, "Incorrect search query"),
        ("<html></html>", False, "Invalid arXiv Atom feed"),
        ("<broken", False, None),
        (atom(ENTRY.replace("2026-12-30", "2026-12-01")), True, None),
    ],
)
def test_zero_coverage_is_distinct_from_api_failure(monkeypatch, feed, ok, error):
    monkeypatch.setattr(ArxivFetcher, "get_text", lambda *args, **kwargs: feed)
    result = ArxivFetcher().fetch(start=START, end=START, categories=["cs.AI"])
    assert result.ok is ok
    assert result.partial is not ok
    assert not result.items
    assert arxiv_coverage_warning([result.status()])
    if error:
        assert error in result.error
    if ok:
        assert result.error is None


def test_transport_error_is_partial(monkeypatch):
    def fail(*args, **kwargs):
        raise requests.Timeout("timeout")

    monkeypatch.setattr(ArxivFetcher, "get_text", fail)
    result = ArxivFetcher().fetch(start=START, end=START, categories=["cs.AI"])
    assert not result.ok and result.partial
    assert result.items == []
    assert "timeout" in result.error


@pytest.mark.parametrize("feed, expected_papers, expected_partial", [
    (atom(), 0, False),
    (atom(ERROR_ENTRY), 0, True),
    (atom(ENTRY), 1, False),
])
def test_hourly_and_daily_report_and_qa(tmp_path, monkeypatch, feed, expected_papers, expected_partial):
    config = replace(load_config(), data_dir=tmp_path)
    monkeypatch.setattr(ArxivFetcher, "get_text", lambda *args, **kwargs: feed)
    repo = {
        "source_name": "github", "source_type": "repo",
        "title": "org/world-model", "full_name": "org/world-model",
        "abstract_or_description": "World model for robotics",
        "url": "https://github.com/org/world-model",
        "source_url": "https://github.com/org/world-model",
        "published_at": "2026-12-30T00:01:00Z", "stars": 100,
    }
    monkeypatch.setattr(
        GitHubFetcher, "fetch", lambda *args, **kwargs: FetchResult("github", "repo", [repo.copy()])
    )
    hour, date = "2026-12-30T00", "2026-12-30"
    snapshot = run_hourly(config=config, hour=hour, no_push=True)
    report = run_daily(config=config, date=date, no_push=True)
    assert snapshot["total_papers_scanned"] == report["total_papers_scanned"] == expected_papers
    assert snapshot["total_repos_scanned"] == report["total_repos_scanned"] == 1
    assert snapshot["partial"] is expected_partial
    assert report["raw_sources_summary"]["partial"] is expected_partial
    if not expected_papers:
        for signal in snapshot["top_hotspots"] + report["top_anomalies"]:
            assert signal["metrics"]["paper_count"] == 0
            assert all(evidence["source_type"] == "repo" for evidence in signal["evidence"])
    for output in (snapshot, report):
        assert any("论文信号覆盖不足" in note for note in output["caveats"]) is (expected_papers == 0)
    markdown = FileStore(tmp_path).report_md_path(date).read_text()
    assert ("论文信号覆盖不足" in markdown) is (expected_papers == 0)
    for result in (qa_hourly(tmp_path, hour), qa_daily(tmp_path, date)):
        assert result.ok
        assert any("论文信号覆盖不足" in warning for warning in result.warnings) is (expected_papers == 0)


def test_intentionally_unqueried_source_is_not_a_fetch_failure():
    assert arxiv_coverage_warning([FetchResult("github", "repo").status()]) is None
