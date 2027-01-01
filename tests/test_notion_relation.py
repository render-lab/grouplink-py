"""The Notion pack must give the page model the Profiles relation of a link row."""

from __future__ import annotations

import render_lab_tasks_notion.client as notion_client


def test_a_relation_property_simplifies_to_its_page_ids() -> None:
    prop = {"type": "relation", "relation": [{"id": "profile-shifra"}, {"id": "profile-alex"}]}
    assert notion_client.simplify_property(prop) == ["profile-shifra", "profile-alex"]


def test_an_empty_relation_simplifies_to_an_empty_list() -> None:
    assert notion_client.simplify_property({"type": "relation", "relation": None}) == []


def test_other_property_types_keep_their_values() -> None:
    assert notion_client.simplify_property({"type": "checkbox", "checkbox": True}) is True
    assert notion_client.simplify_property({"type": "url", "url": "https://a.example"}) == (
        "https://a.example"
    )


def test_a_page_carries_the_relation_into_its_properties() -> None:
    raw = {
        "id": "p-1",
        "properties": {
            "Profiles": {"type": "relation", "relation": [{"id": "profile-shifra"}]},
        },
    }
    assert notion_client.page(raw)["properties"]["Profiles"] == ["profile-shifra"]
