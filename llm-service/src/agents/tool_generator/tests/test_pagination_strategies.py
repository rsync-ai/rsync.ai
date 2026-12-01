import pytest

from base_connector import PaginationHandler


def test_offset_pagination_collects_pages_and_stops():
    handler = PaginationHandler(pagination_type="offset", pagination_param="offset", limit_param="limit", max_page_size=2)

    def fetch_page(params):
        offset = int(params.get("offset", 0))
        limit = int(params.get("limit", 2))
        data = [{"id": i} for i in range(offset, offset + limit)]
        # stop after 3 pages by returning empty list
        if offset >= 6:
            data = []
        return True, 200, data, {}

    rows, errors, _final_cursor = handler.fetch_all_pages(fetch_page, max_pages=10, max_records=100, initial_params={"offset": 0})
    assert errors == []
    assert [r["id"] for r in rows] == [0, 1, 2, 3, 4, 5]


def test_page_pagination_collects_pages():
    handler = PaginationHandler(pagination_type="page", pagination_param="page", limit_param="per_page", max_page_size=2)

    def fetch_page(params):
        page = int(params.get("page", 1))
        per_page = int(params.get("per_page", 2))
        if page > 3:
            return True, 200, [], {}
        base = (page - 1) * per_page
        return True, 200, [{"id": base}, {"id": base + 1}], {}

    rows, errors, _final_cursor = handler.fetch_all_pages(fetch_page, max_pages=10, max_records=100, initial_params={"page": 1})
    assert errors == []
    assert len(rows) == 6


def test_cursor_pagination_stops_when_cursor_missing():
    handler = PaginationHandler(pagination_type="cursor", pagination_param="cursor", limit_param="limit", max_page_size=2)

    pages = {
        None: (["a", "b"], "c1"),
        "c1": (["c", "d"], None),
    }

    def fetch_page(params):
        cursor = params.get("cursor")
        items, next_cursor = pages.get(cursor, ([], None))
        body = {"data": [{"id": x} for x in items]}
        if next_cursor:
            body["paging"] = {"next": {"cursor": next_cursor}}
        return True, 200, body, {}

    rows, errors, _final_cursor = handler.fetch_all_pages(fetch_page, max_pages=10, max_records=100, initial_params={})
    assert errors == []
    assert [r["id"] for r in rows] == ["a", "b", "c", "d"]


def test_link_header_pagination_uses_next_link():
    handler = PaginationHandler(pagination_type="link", pagination_param="", limit_param="per_page", max_page_size=2)

    def fetch_page(params):
        # Use override URL if present
        url = params.get("_override_url") or "page1"
        if url == "page1":
            headers = {"Link": '<page2>; rel="next"'}
            return True, 200, [{"id": 1}, {"id": 2}], headers
        if url == "page2":
            headers = {}  # no next
            return True, 200, [{"id": 3}], headers
        return True, 200, [], {}

    rows, errors, _final_cursor = handler.fetch_all_pages(fetch_page, max_pages=10, max_records=100, initial_params={})
    assert errors == []
    assert [r["id"] for r in rows] == [1, 2, 3]


def test_a_failed_page_stops_the_read_and_returns_where_to_resume():
    # A failed page used to be skipped (up to 3 in a row), so the rows on it
    # were lost while the read went on. Now the first failure stops the read
    # and the cursor points AT the failed page, so a retry re-reads it.
    handler = PaginationHandler(pagination_type="page", pagination_param="page", limit_param="limit", max_page_size=1)
    asked = []

    def fetch_page(params):
        page = int(params.get("page", 1))
        asked.append(page)
        if page == 2:
            return False, 500, {"error": "boom"}, {}
        if page <= 3:
            return True, 200, [{"id": page}], {}
        return True, 200, [], {}

    rows, errors, final_cursor = handler.fetch_all_pages(fetch_page, max_pages=10, max_records=100, initial_params={})
    assert [r["id"] for r in rows] == [1]
    assert len(errors) == 1 and errors[0]["status_code"] == 500
    assert asked == [1, 2]  # page 3 is never read past the failure
    assert final_cursor == "2"


def test_non_paginated_duplicate_detection_stops():
    handler = PaginationHandler(pagination_type="offset", pagination_param="offset", limit_param="limit", max_page_size=2)

    def fetch_page(params):
        # Always return same data => should stop after detecting duplication
        return True, 200, [{"id": 1}, {"id": 2}], {}

    rows, errors, _final_cursor = handler.fetch_all_pages(fetch_page, max_pages=10, max_records=100, initial_params={})
    assert errors == []
    assert rows == [{"id": 1}, {"id": 2}]


