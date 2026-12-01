"""
Tests for QA pagination + incremental round-trip checks (soft-fail).

Validates two pieces added for the tool-gen QA round-trips feature:

1. Matcher-aware mock dispatch (server.py two-pass dispatch): a matcher
   endpoint is served only when its page-2 signal is present; otherwise the
   matcher-less page-1 endpoint answers.
2. QAAgent._build_pagination_fixture_endpoints: builds a correct [page2, page1]
   fixture for offset / page / cursor(response) / cursor(last_item_id), and
   returns [] for link/unknown pagination or un-spannable page sizes.
"""

import time
from types import SimpleNamespace

import pytest
import requests

from agents.tool_generator.schemas.mock import (
    MockProfile,
    MockEndpoint,
    MockResponse,
    RequestMatcher,
    ChaosConfig,
    HttpMethod,
)
from agents.tool_generator.mock_server.server import MockServer
from agents.tool_generator.agents.qa import QAAgent


# =============================================================================
# Helpers
# =============================================================================

def _resource(**overrides):
    """A list resource with sensible defaults, overridable per test."""
    base = dict(
        name="things",
        endpoint="/things",
        supports_list=True,
        id_field="id",
        pagination_type="offset",
        pagination_param="offset",
        limit_param="limit",
        max_page_size=100,
        supports_incremental=False,
        incremental_param="updated_since",
        incremental_field="updated_at",
        response_data_key="",
        cursor_path="",
        cursor_mode="response",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _qa():
    """A QAAgent instance without running __init__ — the fixture builder only
    touches the ROUNDTRIP_SINCE class constant, no instance state."""
    return QAAgent.__new__(QAAgent)


def _records_of(body, data_key="data"):
    return body.get(data_key, [])


# =============================================================================
# Matcher-aware dispatch (server.py)
# =============================================================================

class TestMatcherDispatch:
    """The two-pass dispatcher must prefer a matching matcher endpoint and fall
    back to the matcher-less endpoint otherwise."""

    @pytest.fixture
    def paginated_profile(self):
        return MockProfile(
            name="pager-api",
            base_url="http://localhost:9960",
            endpoints=[
                # page 2 — matcher endpoint (offset=100 present)
                MockEndpoint(
                    path="/things",
                    methods=[HttpMethod.GET],
                    matcher=RequestMatcher(query_params={"offset": "100"}),
                    response=MockResponse(
                        status_code=200, body={"data": [{"id": 101}], "page": 2}
                    ),
                ),
                # page 1 — matcher-less default
                MockEndpoint(
                    path="/things",
                    methods=[HttpMethod.GET],
                    response=MockResponse(
                        status_code=200, body={"data": [{"id": 1}], "page": 1}
                    ),
                ),
            ],
            chaos_config=ChaosConfig(enabled=False),
        )

    def test_page1_served_without_signal(self, paginated_profile):
        server = MockServer(paginated_profile)
        server.start()
        try:
            time.sleep(0.5)
            r = requests.get(f"{server.base_url}/things")
            assert r.status_code == 200
            assert r.json()["page"] == 1
        finally:
            server.stop()

    def test_page2_served_with_signal(self, paginated_profile):
        server = MockServer(paginated_profile)
        server.start()
        try:
            time.sleep(0.5)
            r = requests.get(f"{server.base_url}/things", params={"offset": "100"})
            assert r.status_code == 200
            assert r.json()["page"] == 2
            assert r.json()["data"][0]["id"] == 101
        finally:
            server.stop()

    def test_non_matching_signal_falls_back_to_page1(self, paginated_profile):
        server = MockServer(paginated_profile)
        server.start()
        try:
            time.sleep(0.5)
            # offset present but not the page-2 value → matcher misses → page 1
            r = requests.get(f"{server.base_url}/things", params={"offset": "0"})
            assert r.status_code == 200
            assert r.json()["page"] == 1
        finally:
            server.stop()


# =============================================================================
# Fixture builder (QAAgent._build_pagination_fixture_endpoints)
# =============================================================================

class TestPaginationFixtureBuilder:

    def test_offset_two_pages(self):
        eps = _qa()._build_pagination_fixture_endpoints(
            _resource(pagination_type="offset", pagination_param="offset", max_page_size=3),
            "/things",
        )
        # [page2, page1]
        assert len(eps) == 2
        page2, page1 = eps
        assert page1.matcher is None
        assert page2.matcher is not None
        # page 1 returns exactly max_page_size records (to trigger page 2)
        assert len(_records_of(page1.response.body)) == 3
        # page 2 keyed on offset == limit
        assert page2.matcher.query_params == {"offset": "3"}
        assert len(_records_of(page2.response.body)) == 1

    def test_page_two_pages(self):
        eps = _qa()._build_pagination_fixture_endpoints(
            _resource(pagination_type="page", pagination_param="page", max_page_size=5),
            "/things",
        )
        page2, page1 = eps
        # page 2 keyed on page == 2
        assert page2.matcher.query_params == {"page": "2"}
        assert len(_records_of(page1.response.body)) == 5

    def test_cursor_response_mode(self):
        eps = _qa()._build_pagination_fixture_endpoints(
            _resource(
                pagination_type="cursor",
                pagination_param="cursor",
                cursor_mode="response",
            ),
            "/things",
        )
        page2, page1 = eps
        # page 1 emits a next cursor at root next_cursor
        assert page1.response.body["next_cursor"] == "QA_CURSOR_PAGE2"
        # page 2 keyed on cursor token, emits no further cursor
        assert page2.matcher.query_params == {"cursor": "QA_CURSOR_PAGE2"}
        assert "next_cursor" not in page2.response.body

    def test_cursor_response_mode_with_cursor_path(self):
        eps = _qa()._build_pagination_fixture_endpoints(
            _resource(
                pagination_type="cursor",
                pagination_param="cursor",
                cursor_mode="response",
                cursor_path="paging.next.after",
            ),
            "/things",
        )
        page2, page1 = eps
        assert page1.response.body["paging"]["next"]["after"] == "QA_CURSOR_PAGE2"
        assert page2.matcher.query_params == {"cursor": "QA_CURSOR_PAGE2"}

    def test_cursor_last_item_id_mode(self):
        eps = _qa()._build_pagination_fixture_endpoints(
            _resource(
                pagination_type="cursor",
                pagination_param="starting_after",
                cursor_mode="last_item_id",
            ),
            "/things",
        )
        page2, page1 = eps
        assert page1.response.body["has_more"] is True
        assert len(_records_of(page1.response.body)) == 2
        # page 2 keyed on starting_after == last id (2), terminates pagination
        assert page2.matcher.query_params == {"starting_after": "2"}
        assert page2.response.body["has_more"] is False

    def test_custom_data_key_and_id_field(self):
        eps = _qa()._build_pagination_fixture_endpoints(
            _resource(
                pagination_type="offset",
                max_page_size=2,
                response_data_key="results",
                id_field="uuid",
            ),
            "/things",
        )
        page2, page1 = eps
        assert "results" in page1.response.body
        assert page1.response.body["results"][0]["uuid"] == 1

    def test_link_pagination_returns_empty(self):
        eps = _qa()._build_pagination_fixture_endpoints(
            _resource(pagination_type="link"),
            "/things",
        )
        assert eps == []

    def test_non_list_resource_returns_empty(self):
        eps = _qa()._build_pagination_fixture_endpoints(
            _resource(supports_list=False),
            "/things",
        )
        assert eps == []

    def test_unspannable_page_size_returns_empty(self):
        # limit < 2 cannot span two pages under count-based stop
        assert _qa()._build_pagination_fixture_endpoints(
            _resource(pagination_type="offset", max_page_size=1), "/things"
        ) == []
        # limit > 500 is too heavy to fixture offline
        assert _qa()._build_pagination_fixture_endpoints(
            _resource(pagination_type="offset", max_page_size=1000), "/things"
        ) == []


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
