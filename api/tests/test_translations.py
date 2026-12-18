"""Locale fallback for delivery and translation coverage for editors."""

from app.translations import has_localized, missing_paths
from conftest import define, entry, gql
from test_cms import delivery

HEBREW = "שָׁלוֹם"
FIELDS = [
    {"name": "title", "type": "text", "localized": True},
    {"name": "body", "type": "text"},
    {"name": "seo", "type": "object", "fields": [{"name": "description", "type": "text", "localized": True}]},
    {"name": "tags", "type": "list", "item": {"type": "text", "localized": True}},
]
COVERAGE = (
    "query($key:String!,$locale:String!,$first:Int!){translationCoverage(typeKey:$key,locale:$locale,first:$first)}"
)


def locales(client, admin, values=("en", "fr", "he")):
    response = client.patch(
        "/api/project/locales", headers=admin, json={"defaultLocale": "en", "locales": list(values)}
    )
    assert response.status_code == 200, response.text


def seed(client, admin):
    locales(client, admin)
    define(client, admin, fields=FIELDS)
    complete = entry(
        client,
        admin,
        slug="complete",
        data={
            "title": {"en": "Hello", "fr": "Bonjour", "he": HEBREW},
            "body": "plain",
            "seo": {"description": {"en": "About", "fr": "À propos"}},
            "tags": [{"en": "news", "fr": "nouvelles"}],
        },
        status="published",
    )["data"]["saveEntry"]
    partial = entry(
        client,
        admin,
        slug="partial",
        data={
            "title": {"en": "Only English", "he": HEBREW},
            "body": "plain",
            "seo": {"description": {"en": "About", "fr": ""}},
            "tags": [{"en": "news", "fr": "nouvelles"}, {"en": "sport"}],
        },
        status="published",
    )["data"]["saveEntry"]
    return complete, partial


def test_missing_paths_walks_objects_and_lists():
    data = {
        "title": {"en": "Hello"},
        "seo": {"description": {"en": "About", "fr": ""}},
        "tags": [{"en": "a", "fr": "b"}, {"en": "c"}],
        "body": "plain",
    }
    assert missing_paths(FIELDS, data, "fr") == ["title", "seo.description", "tags[1]"]
    assert missing_paths(FIELDS, data, "en") == []
    assert missing_paths(FIELDS, {"title": {"fr": ""}}, "en") == []
    assert has_localized(FIELDS)
    assert not has_localized([{"name": "body", "type": "text"}])
    assert has_localized([{"name": "tags", "type": "list", "item": {"type": "text", "localized": True}}])


def test_translation_coverage_lists_entries_missing_a_locale(client, admin):
    complete, partial = seed(client, admin)
    result = gql(client, admin, COVERAGE, {"key": "article", "locale": "fr", "first": 10})
    assert "errors" not in result, result
    report = result["data"]["translationCoverage"]
    assert report["checked"] == 2
    assert report["incomplete"] == 1
    assert report["defaultLocale"] == "en"
    assert report["localizedFields"] is True
    [row] = report["entries"]
    assert row["id"] == partial["id"]
    assert row["missing"] == ["title", "seo.description", "tags[1]"]
    hebrew = gql(client, admin, COVERAGE, {"key": "article", "locale": "he", "first": 10})["data"]
    assert {row["id"] for row in hebrew["translationCoverage"]["entries"]} == {complete["id"], partial["id"]}


def test_translation_coverage_rejects_unknown_locales_page_sizes_and_delivery_tokens(client, admin):
    seed(client, admin)
    unknown = gql(client, admin, COVERAGE, {"key": "article", "locale": "de", "first": 10})
    assert unknown["errors"][0]["extensions"]["code"] == "VALIDATION"
    invalid = gql(client, admin, COVERAGE, {"key": "article", "locale": "../en", "first": 10})
    assert invalid["errors"][0]["extensions"]["code"] == "VALIDATION"
    too_many = gql(client, admin, COVERAGE, {"key": "article", "locale": "fr", "first": 101})
    assert too_many["errors"][0]["extensions"]["code"] == "VALIDATION"
    token = delivery(client, admin)
    refused = gql(client, token, COVERAGE, {"key": "article", "locale": "fr", "first": 10}, delivery=True)
    assert refused.get("errors")
    assert refused.get("data") is None or refused["data"].get("translationCoverage") is None


def test_translation_coverage_without_localized_fields_is_empty(client, admin):
    locales(client, admin)
    define(client, admin, key="plain", fields=[{"name": "title", "type": "text"}])
    entry(client, admin, slug="one", key="plain", data={"title": "One"})
    report = gql(client, admin, COVERAGE, {"key": "plain", "locale": "fr", "first": 10})["data"]["translationCoverage"]
    assert report["localizedFields"] is False
    assert report["checked"] == 0
    assert report["entries"] == []


def test_delivery_graphql_fallback_locale_is_opt_in(client, admin):
    _complete, partial = seed(client, admin)
    token = delivery(client, admin)
    query = '{allCmsArticle%s{slug title(locale:"fr") seo{description(locale:"fr")} tags(locale:"fr")}}'
    plain = gql(client, token, query % "", delivery=True)
    assert "errors" not in plain, plain
    rows = {row["slug"]: row for row in plain["data"]["allCmsArticle"]}
    assert rows["partial"]["title"] is None
    assert rows["partial"]["seo"]["description"] == ""
    assert rows["partial"]["tags"] == ["nouvelles", None]
    assert rows["complete"]["title"] == "Bonjour"

    fallback = gql(client, token, query % '(fallbackLocale:"en")', delivery=True)
    assert "errors" not in fallback, fallback
    rows = {row["slug"]: row for row in fallback["data"]["allCmsArticle"]}
    assert rows["partial"]["title"] == "Only English"
    assert rows["partial"]["seo"]["description"] == "About"
    assert rows["partial"]["tags"] == ["nouvelles", "sport"]
    assert rows["complete"]["title"] == "Bonjour"
    assert partial["id"]

    hebrew = gql(client, token, '{allCmsArticle(fallbackLocale:"he"){slug title(locale:"fr")}}', delivery=True)
    rows = {row["slug"]: row for row in hebrew["data"]["allCmsArticle"]}
    assert rows["partial"]["title"] == HEBREW

    invalid = gql(client, token, '{allCmsArticle(fallbackLocale:"x y"){slug}}', delivery=True)
    assert invalid.get("errors")


def test_delivery_rest_fallback_locale_matches_graphql(client, admin):
    _complete, partial = seed(client, admin)
    token = delivery(client, admin)
    plain = client.get("/delivery/entries", headers=token, params={"typeKey": "article", "locale": "fr"})
    assert plain.status_code == 200, plain.text
    rows = {row["slug"]: row for row in plain.json()["nodes"]}
    assert rows["partial"]["data"]["title"] is None
    assert rows["partial"]["data"]["tags"] == ["nouvelles", None]

    listed = client.get(
        "/delivery/entries", headers=token, params={"typeKey": "article", "locale": "fr", "fallbackLocale": "en"}
    )
    assert listed.status_code == 200, listed.text
    rows = {row["slug"]: row for row in listed.json()["nodes"]}
    assert rows["partial"]["data"]["title"] == "Only English"
    assert rows["partial"]["data"]["seo"]["description"] == "About"
    assert rows["partial"]["data"]["tags"] == ["nouvelles", "sport"]
    assert rows["complete"]["data"]["title"] == "Bonjour"
    assert listed.headers["ETag"] != plain.headers["ETag"]

    single = client.get(
        "/delivery/entries/" + partial["id"], headers=token, params={"locale": "fr", "fallbackLocale": "he"}
    )
    assert single.status_code == 200, single.text
    assert single.json()["data"]["title"] == HEBREW

    alone = client.get("/delivery/entries", headers=token, params={"fallbackLocale": "en"})
    assert alone.status_code == 422
    invalid = client.get("/delivery/entries", headers=token, params={"locale": "fr", "fallbackLocale": "x y"})
    assert invalid.status_code == 422
