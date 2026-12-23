# Tests for pure restore logic (no network)
from confluence_tool.restore import RestoreManager, _allowed, _restriction_payload


def test_creation_order_parent_before_child():
    pages = [
        {"id": "3", "parentId": "2"},
        {"id": "2", "parentId": "1"},
        {"id": "1", "parentId": None},
        {"id": "4", "parentId": "1"},
    ]
    order = [p["id"] for p in RestoreManager._creation_order(pages)]
    assert order.index("1") < order.index("2") < order.index("3")
    assert order.index("1") < order.index("4")
    assert len(order) == 4


def test_creation_order_orphan_parent_treated_as_root():
    # parentId points outside the set -> the page is still created (as a root)
    pages = [{"id": "10", "parentId": "999"}]
    order = [p["id"] for p in RestoreManager._creation_order(pages)]
    assert order == ["10"]


def test_allowed_extracts_users_and_groups():
    by_op = {
        "read": {"restrictions": {"user": {"results": [{"accountId": "abc"}]},
                                  "group": {"results": []}}},
        "update": {"restrictions": {"user": {"results": []},
                                    "group": {"results": [{"name": "devs"}]}}},
    }
    assert _allowed(by_op) == {"read": ({"abc"}, set()), "update": (set(), {"devs"})}


def test_allowed_is_empty_for_open_content():
    assert _allowed({}) == {}
    assert _allowed({"read": {"restrictions": {}}}) == {}


def test_restriction_payload_adds_the_sender_and_lets_editors_view():
    payload = _restriction_payload({"read": ({"abc"}, set()), "update": (set(), {"g1"})}, "me")
    known = [{"type": "known", "accountId": u} for u in ("abc", "me")]
    group = [{"type": "group", "id": "g1"}]
    assert payload == [
        {"operation": "read", "restrictions": {"user": known, "group": group}},
        {"operation": "update", "restrictions": {"user": known[1:], "group": group}},
    ]


def test_created_at_prefers_top_level():
    assert RestoreManager._created_at({"createdAt": "2026-01-01T00:00:00Z"}) == \
        "2026-01-01T00:00:00Z"


def test_created_at_falls_back_to_version():
    # comments carry the date under version.createdAt, not top-level
    c = {"version": {"createdAt": "2026-02-02T00:00:00Z"}}
    assert RestoreManager._created_at(c) == "2026-02-02T00:00:00Z"


def test_created_at_missing_is_none():
    assert RestoreManager._created_at({}) is None
    assert RestoreManager._created_at({"version": {}}) is None
