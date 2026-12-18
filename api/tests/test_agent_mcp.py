"""The agent MCP server writes drafts and never live content."""

import io
import json
import sys
from datetime import timedelta

import pytest
from sqlalchemy import select

from app import agent_mcp, cli
from app.accounts import context
from app.agent_tokens import issue_agent_token, operator_issue_agent_token, revoke_agent_token
from app.models import Audit, Membership, Revision, Token, now
from app.security import CmsError, digest, require
from conftest import define, entry, gql
from test_cms import delivery
from test_draft_tokens import as_request

LIVE = "שָׁלוֹם קַיָּם"
AGENT_TITLE = "טְיוּטַת סוֹכֵן"
AGENT_BODY = "גּוּף מֵהַסּוֹכֵן"


def issue(app, client, admin, **options):
    request = as_request(app, admin, cookie=client.cookies.get("moss_session"))
    with app.state.db.begin() as session:
        return issue_agent_token(session, context(request, session), **{"name": "Writer", **options})


def point_at(monkeypatch, app, token, project=None):
    monkeypatch.setenv("DATABASE_URL", app.state.settings.database_url)
    monkeypatch.setenv("MOSS_USE_SQLITE", "false")
    monkeypatch.setenv("MOSS_ENV", "development")
    monkeypatch.setenv("MOSS_SKIP_AUTH", "false")
    monkeypatch.setenv("MOSS_AGENT_TOKEN", token)
    if project is None:
        monkeypatch.delenv("MOSS_PROJECT", raising=False)
    else:
        monkeypatch.setenv("MOSS_PROJECT", project)


def speak(monkeypatch, app, token, calls, project=None):
    point_at(monkeypatch, app, token, project)
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    for index, (name, arguments) in enumerate(calls, start=3):
        messages.append(
            {"jsonrpc": "2.0", "id": index, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        )
    stdin = io.StringIO("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in messages))
    stdout = io.StringIO()
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr)
    agent_mcp.serve(stdin, stdout)
    assert token not in stdout.getvalue()
    assert token not in stderr.getvalue()
    return [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]


def result(message):
    body = message["result"]
    if body.get("isError"):
        return body["content"][0]["text"]
    return body["structuredContent"]


def published_titles(client, admin):
    found = gql(client, delivery(client, admin), "{entries{nodes{title data}}}", delivery=True)
    return [node["title"] for node in found["data"]["entries"]["nodes"]]


def test_agent_tools_never_publish(monkeypatch, app, client, admin):
    define(client, admin)
    live = entry(client, admin, "live", {"title": LIVE, "body": "x", "secret": "s"}, "published")["data"]["saveEntry"]
    token = issue(app, client, admin)
    parsed = speak(
        monkeypatch,
        app,
        token,
        [
            ("list_content_types", {}),
            ("create_draft", {"typeKey": "article", "slug": "agent", "data": {"title": AGENT_TITLE, "body": "b"}}),
            ("get_draft", {"id": live["id"]}),
            (
                "update_draft",
                {"id": live["id"], "version": live["version"], "data": {"title": AGENT_TITLE, "body": AGENT_BODY}},
            ),
            ("list_drafts", {"typeKey": "article", "status": "draft"}),
        ],
    )
    names = [tool["name"] for tool in parsed[1]["result"]["tools"]]
    assert names == ["list_content_types", "list_drafts", "get_draft", "create_draft", "update_draft"]
    assert not any("publish" in name or "delete" in name for name in names)
    assert "Nothing you save is published" in parsed[0]["result"]["instructions"]
    types = result(parsed[2])["types"]
    assert [item["key"] for item in types] == ["article"]
    created = result(parsed[3])
    assert created["status"] == "draft"
    assert created["isLive"] is False
    assert created["data"]["title"] == AGENT_TITLE
    assert result(parsed[4])["data"]["title"] == LIVE
    updated = result(parsed[5])
    assert updated["data"]["body"] == AGENT_BODY
    assert updated["isLive"] is True
    assert updated["hasUnpublishedChanges"] is True
    assert updated["version"] == live["version"] + 1
    listed = {node["slug"] for node in result(parsed[6])["nodes"]}
    assert "agent" in listed

    # Delivery still serves the published values. The agent's text is only a draft.
    assert published_titles(client, admin) == [LIVE]

    with app.state.db() as session:
        saves = session.scalars(select(Audit).where(Audit.action == "entry.save")).all()
        assert {row.actor for row in saves if row.details.get("entryId") == created["id"]} == {"agent:Writer"}
        assert all(row.details.get("status") == "draft" for row in saves if row.actor == "agent:Writer")
        authors = session.scalars(select(Revision.author).where(Revision.entry_id == live["id"])).all()
        assert "agent:Writer" in authors


def test_agent_identity_refuses_publish_schedule_and_admin(monkeypatch, app, client, admin):
    define(client, admin)
    token = issue(app, client, admin)
    with app.state.db() as session:
        identity = agent_mcp.authenticate(session, token, None)
        assert identity is not None
        assert identity["capabilities"] == frozenset({"read", "create", "edit"})
        for capability in ("publish", "schedule", "review", "media", "schema", "team"):
            with pytest.raises(CmsError) as caught:
                require(identity, capability=capability, write=True)
            assert caught.value.code == "FORBIDDEN"
        with pytest.raises(CmsError):
            require(identity, "admin", write=True)
        with pytest.raises(CmsError):
            issue_agent_token(session, identity, name="Nested")
        require(identity, "editor", write=True)


def test_agent_token_is_refused_by_the_http_api(app, client, admin):
    define(client, admin)
    token = issue(app, client, admin)
    client.cookies.clear()
    headers = {"Authorization": "Bearer " + token, "x-moss-project": admin["x-moss-project"]}
    assert client.post("/graphql", json={"query": "{contentTypes{key}}"}, headers=headers).status_code == 401
    assert client.get("/delivery/entries", headers={"Authorization": "Bearer " + token}).status_code == 401


def test_scopes_limit_content_types(monkeypatch, app, client, admin):
    define(client, admin)
    define(client, admin, "note")
    note = entry(client, admin, "note-one", key="note")["data"]["saveEntry"]
    token = issue(app, client, admin, scopes=["article"])
    parsed = speak(
        monkeypatch,
        app,
        token,
        [
            ("list_content_types", {}),
            ("create_draft", {"typeKey": "note", "slug": "nope", "data": {"title": "x"}}),
            ("get_draft", {"id": note["id"]}),
            ("update_draft", {"id": note["id"], "version": note["version"], "data": {"title": "x"}}),
            ("list_drafts", {"typeKey": "note"}),
        ],
    )
    assert [item["key"] for item in result(parsed[2])["types"]] == ["article"]
    for message in parsed[3:7]:
        assert result(message) == "Content type not found."
    with pytest.raises(CmsError):
        issue(app, client, admin, scopes=["missing"])


def test_request_key_makes_retries_safe(monkeypatch, app, client, admin):
    define(client, admin)
    token = issue(app, client, admin)
    arguments = {"typeKey": "article", "slug": "once", "data": {"title": "Once"}, "requestKey": "retry-key-0000000001"}
    changed = {**arguments, "data": {"title": "Other"}}
    parsed = speak(
        monkeypatch,
        app,
        token,
        [("create_draft", arguments), ("create_draft", arguments), ("create_draft", changed)],
    )
    assert result(parsed[2])["id"] == result(parsed[3])["id"]
    assert result(parsed[4]) == "This request key was already used with different draft values."


def test_tokens_fail_closed(monkeypatch, app, client, admin):
    define(client, admin)
    token = issue(app, client, admin)
    expired = issue(app, client, admin, name="Old")
    revoked = issue(app, client, admin, name="Gone")
    request = as_request(app, admin, cookie=client.cookies.get("moss_session"))
    with app.state.db.begin() as session:
        session.get(Token, digest(expired)).expires_at = now() - timedelta(seconds=1)
        revoke_agent_token(session, context(request, session), digest(revoked))
    for raw in (expired, revoked, "x" * 43):
        parsed = speak(monkeypatch, app, raw, [("list_content_types", {})])
        assert result(parsed[2]) == agent_mcp.AUTH_MESSAGE
    parsed = speak(monkeypatch, app, token, [("list_content_types", {})], project="another-workspace")
    assert result(parsed[2]) == agent_mcp.AUTH_MESSAGE
    parsed = speak(monkeypatch, app, token, [("publish_entry", {"id": "x"}), ("get_draft", {"id": "x", "extra": 1})])
    assert result(parsed[2]) == "Unknown tool."
    assert result(parsed[3]) == "Unknown parameter."
    # The token stops working once its issuer leaves the workspace.
    with app.state.db.begin() as session:
        stored = session.get(Token, digest(token))
        session.delete(session.get(Membership, (stored.project_id, stored.user_id)))
    parsed = speak(monkeypatch, app, token, [("list_content_types", {})])
    assert result(parsed[2]) == agent_mcp.AUTH_MESSAGE


def test_issue_validation_and_operator_command(monkeypatch, app, client, admin, capsys):
    define(client, admin)
    with pytest.raises(CmsError):
        issue(app, client, admin, name=" ")
    with pytest.raises(CmsError):
        issue(app, client, admin, days=91)
    project = admin["x-moss-project"]
    with app.state.db.begin() as session:
        with pytest.raises(CmsError):
            operator_issue_agent_token(session, project, "nobody@example.com")
        with pytest.raises(CmsError):
            operator_issue_agent_token(session, "missing", "admin@example.com")
    point_at(monkeypatch, app, "")
    monkeypatch.setattr(
        sys,
        "argv",
        ["moss", "agent-token", "--project", project, "--email", "admin@example.com", "--scope", "article"],
    )
    cli.main()
    raw = capsys.readouterr().out.strip()
    with app.state.db() as session:
        stored = session.get(Token, digest(raw))
        assert stored.kind == "agent"
        assert stored.scopes == ["article"]
        assert stored.csrf == ""
        issued = session.scalars(select(Audit).where(Audit.action == "agent_token.issue")).all()
        assert raw not in json.dumps([row.details for row in issued])

    monkeypatch.setattr(
        sys,
        "argv",
        ["moss", "revoke-agent-token", "--project", project, "--email", "admin@example.com", "--name", "Agent"],
    )
    cli.main()
    assert json.loads(capsys.readouterr().out) == {"revoked": 1}
    with app.state.db() as session:
        assert session.get(Token, digest(raw)) is None
