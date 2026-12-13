"""Stdio MCP server that lets an AI agent write drafts, never live content.

Start it from the api directory:

    MOSS_AGENT_TOKEN=... python -m app.agent_mcp

The agent token is read from ``MOSS_AGENT_TOKEN``. A value on the command line
is rejected. ``MOSS_PROJECT``, when set, must be the token's workspace.

Tools:

- ``list_content_types``: the content types in the token's scope, with fields.
- ``list_drafts``: entries of one content type, with their working status.
- ``get_draft``: the working draft of one entry.
- ``create_draft``: a new entry saved as a draft.
- ``update_draft``: new draft values for an entry. A published entry stays live
  with its published values until a person publishes the draft.

There is no tool that publishes, schedules, approves, deletes, or archives.
The same rules hold below the tools: the identity cannot use those capabilities.
Saves invalidate a pending review approval, like any other draft save.
``MOSS_SKIP_AUTH`` does not authenticate this process.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import uuid
from collections.abc import Mapping
from typing import Any, TextIO

from sqlalchemy import select
from sqlalchemy.orm import Session

from .content import entry_dict, entry_page, get_type, save_draft
from .content import get_entry as load_entry
from .mcp import (
    MAX_TOKEN_LENGTH,
    PROTOCOL_VERSIONS,
    _request_id,
    configure_logging,
    connect,
    emit,
    log_result,
    object_params,
    same_text,
    tool_result,
)
from .models import ContentType, Membership, Project, Token, User, now
from .permissions import capabilities_for, rule_paths
from .security import AGENT_CAPABILITIES, AGENT_TOKEN_KIND, CmsError, digest, require

TOKEN_ENV = "MOSS_AGENT_TOKEN"
PROJECT_ENV = "MOSS_PROJECT"
AUTH_MESSAGE = "A valid agent token is required."
SERVER_NAME = "mosscms-agent-drafts"
SERVER_VERSION = "0.1.0"
LOG = logging.getLogger("mosscms.mcp")
KEY = r"[A-Za-z0-9_-]{16,100}"
STATUSES = ("draft", "published", "scheduled")

TYPES_TOOL = "list_content_types"
LIST_TOOL = "list_drafts"
GET_TOOL = "get_draft"
CREATE_TOOL = "create_draft"
UPDATE_TOOL = "update_draft"
WRITE_TOOLS = {CREATE_TOOL, UPDATE_TOOL}

FIELDS: dict[str, dict[str, type]] = {
    TYPES_TOOL: {},
    LIST_TOOL: {"typeKey": str, "status": str, "search": str, "first": int, "after": str},
    GET_TOOL: {"id": str},
    CREATE_TOOL: {"typeKey": str, "slug": str, "data": dict, "requestKey": str},
    UPDATE_TOOL: {"id": str, "version": int, "slug": str, "data": dict, "requestKey": str},
}
REQUIRED: dict[str, tuple[str, ...]] = {
    TYPES_TOOL: (),
    LIST_TOOL: ("typeKey",),
    GET_TOOL: ("id",),
    CREATE_TOOL: ("typeKey", "slug", "data"),
    UPDATE_TOOL: ("id", "version", "data"),
}

READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
DRAFT_WRITE = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
REQUEST_KEY = {
    "type": "string",
    "pattern": "^" + KEY + "$",
    "description": "Optional. Reuse the same key to retry a save without saving twice.",
}

TOOLS = (
    {
        "name": TYPES_TOOL,
        "description": "List the content types this agent may write, with their fields.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": READ_ONLY,
    },
    {
        "name": LIST_TOOL,
        "description": (
            "List entries of one content type with their working status. "
            "Use get_draft to read an entry's current draft values."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "typeKey": {"type": "string"},
                "status": {"type": "string", "enum": list(STATUSES)},
                "search": {"type": "string"},
                "first": {"type": "integer", "minimum": 1, "maximum": 100},
                "after": {"type": "string"},
            },
            "required": ["typeKey"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY,
    },
    {
        "name": GET_TOOL,
        "description": "Get the working draft of one entry, with its version for update_draft.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY,
    },
    {
        "name": CREATE_TOOL,
        "description": (
            "Create a new entry as a draft. It is not published. A person publishes it from the MossCMS admin."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "typeKey": {"type": "string"},
                "slug": {"type": "string"},
                "data": {"type": "object"},
                "requestKey": REQUEST_KEY,
            },
            "required": ["typeKey", "slug", "data"],
            "additionalProperties": False,
        },
        "annotations": DRAFT_WRITE,
    },
    {
        "name": UPDATE_TOOL,
        "description": (
            "Save new draft values for an entry. Pass the version from get_draft. "
            "A published entry keeps its live values until a person publishes this draft."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "version": {"type": "integer", "minimum": 1},
                "slug": {"type": "string"},
                "data": {"type": "object"},
                "requestKey": REQUEST_KEY,
            },
            "required": ["id", "version", "data"],
            "additionalProperties": False,
        },
        "annotations": DRAFT_WRITE,
    },
)

INSTRUCTIONS = (
    "Write MossCMS content as drafts. Nothing you save is published. "
    "A person reviews and publishes drafts in the MossCMS admin. "
    "Call list_content_types first to see the fields you can fill."
)


def authenticate(session: Session, raw: str, expected_project: str | None) -> dict[str, Any] | None:
    if not raw or raw.strip() == "" or len(raw) > MAX_TOKEN_LENGTH:
        return None
    token = session.get(Token, digest(raw))
    if token is None or token.kind != AGENT_TOKEN_KIND or token.expires_at <= now():
        return None
    if not isinstance(token.scopes, list) or not token.project_id or not token.user_id:
        return None
    project = session.get(Project, token.project_id)
    user = session.get(User, token.user_id)
    if project is None or user is None:
        return None
    if expected_project is not None and not same_text(expected_project, project.id):
        return None
    membership = session.get(Membership, (project.id, user.id))
    if membership is None:
        return None
    custom = bool(project.custom_permissions)
    capabilities = AGENT_CAPABILITIES & capabilities_for(membership.role, custom)
    if "read" not in capabilities:
        return None
    return {
        "project_id": project.id,
        "agent": True,
        "delivery": False,
        "scopes": list(token.scopes),
        # The issuer's role keeps the issuer's field rules. Capabilities are capped below it.
        "role": membership.role,
        "capabilities": frozenset(capabilities),
        "custom_permissions": custom,
        "field_rules": dict(project.field_rules or {}),
        "actor": f"agent:{token.name}",
        "user": user,
        "session": session,
    }


def _arguments(name: str, payload: Any) -> dict[str, Any]:
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise CmsError("Tool arguments must be an object.")
    fields = FIELDS[name]
    if set(payload) - set(fields):
        raise CmsError("Unknown parameter.")
    parsed: dict[str, Any] = {}
    for key, kind in fields.items():
        if key not in payload:
            if key in REQUIRED[name]:
                raise CmsError(f"{key} is required.")
            continue
        value = payload[key]
        if kind is int:
            if isinstance(value, bool) or not isinstance(value, int):
                raise CmsError(f"{key} must be an integer.")
        elif not isinstance(value, kind):
            raise CmsError(f"{key} must be {'an object' if kind is dict else 'a string'}.")
        if kind is str and value.strip() == "" and key in REQUIRED[name]:
            raise CmsError(f"{key} is required.")
        parsed[key] = value
    if "first" in parsed and not 1 <= parsed["first"] <= 100:
        raise CmsError("Use a page size of 1–100.")
    if "status" in parsed and parsed["status"] not in STATUSES:
        raise CmsError("Use draft, published, or scheduled status.")
    return parsed


def list_types(session: Session, identity: dict[str, Any]) -> dict[str, Any]:
    require(identity)
    query = select(ContentType).where(ContentType.project_id == identity["project_id"]).order_by(ContentType.key)
    if identity["scopes"]:
        query = query.where(ContentType.key.in_(identity["scopes"]))
    types = []
    for definition in session.scalars(query):
        writable = rule_paths(identity, definition.key, "write")
        types.append(
            {
                "key": definition.key,
                "name": definition.name,
                "fields": definition.fields,
                "writableFields": None if writable is None else list(writable),
            }
        )
    return {"types": types}


def summary(document: Mapping[str, Any]) -> dict[str, Any]:
    keys = ("id", "typeKey", "slug", "title", "status", "version", "updatedAt", "isLive", "hasUnpublishedChanges")
    return {key: document.get(key) for key in keys}


def list_drafts(session: Session, identity: dict[str, Any], arguments: Mapping[str, Any]) -> dict[str, Any]:
    page = entry_page(
        session,
        identity,
        type_key=arguments["typeKey"],
        status=arguments.get("status"),
        search=arguments.get("search") or "",
        first=arguments.get("first", 20),
        after=arguments.get("after"),
        include_total=False,
    )
    return {
        "nodes": [summary(node) for node in page["nodes"]],
        "endCursor": page["endCursor"],
        "hasNextPage": page["hasNextPage"],
    }


def draft_view(document: Mapping[str, Any]) -> dict[str, Any]:
    return {
        **summary(document),
        "data": document.get("data"),
        "publishedRevision": document.get("publishedRevision"),
        "reviewState": document.get("reviewState"),
    }


def get_draft(session: Session, identity: dict[str, Any], arguments: Mapping[str, Any]) -> dict[str, Any]:
    require(identity)
    record = load_entry(session, identity, arguments["id"])
    if record.status == "deleted":
        raise CmsError("Entry not found.", "NOT_FOUND")
    return draft_view(entry_dict(session, identity, record))


def _key(arguments: Mapping[str, Any]) -> str:
    key = arguments.get("requestKey")
    return key if isinstance(key, str) else uuid.uuid4().hex


def create_draft(session: Session, identity: dict[str, Any], arguments: Mapping[str, Any]) -> dict[str, Any]:
    get_type(session, identity, arguments["typeKey"])
    document = save_draft(
        session, identity, _key(arguments), arguments["typeKey"], arguments["slug"], arguments["data"]
    )
    return draft_view(document)


def update_draft(session: Session, identity: dict[str, Any], arguments: Mapping[str, Any]) -> dict[str, Any]:
    require(identity, "editor", write=True)
    record = load_entry(session, identity, arguments["id"])
    if record.status == "deleted":
        raise CmsError("Entry not found.", "NOT_FOUND")
    definition = session.get(ContentType, record.type_id)
    if definition is None:
        raise CmsError("Entry not found.", "NOT_FOUND")
    type_key = definition.key
    slug = arguments.get("slug", record.slug)
    document = save_draft(
        session,
        identity,
        _key(arguments),
        type_key,
        slug,
        arguments["data"],
        id=record.id,
        version=arguments["version"],
    )
    return draft_view(document)


HANDLERS = {
    TYPES_TOOL: lambda session, identity, arguments: list_types(session, identity),
    LIST_TOOL: list_drafts,
    GET_TOOL: get_draft,
    CREATE_TOOL: create_draft,
    UPDATE_TOOL: update_draft,
}


def call_tool(factory: Any, request_id: Any, params: Mapping[str, Any], raw: str, expected: str | None) -> dict:
    name = params.get("name")
    if not isinstance(name, str) or name not in HANDLERS:
        log_result("tools/call", "rejected", name if isinstance(name, str) else "")
        return tool_result(request_id, "Unknown tool.", error=True)
    session = factory()
    try:
        identity = authenticate(session, raw, expected)
        if identity is None:
            log_result("tools/call", "denied", name)
            return tool_result(request_id, AUTH_MESSAGE, error=True)
        arguments = _arguments(name, params.get("arguments"))
        payload = HANDLERS[name](session, identity, arguments)
        if name in WRITE_TOOLS:
            session.commit()
        else:
            session.rollback()
    except CmsError as exc:
        session.rollback()
        log_result("tools/call", "denied" if exc.code == "FORBIDDEN" else "rejected", name)
        return tool_result(request_id, str(exc), error=True)
    except Exception as exc:
        session.rollback()
        LOG.error("mcp tool error type=%s", type(exc).__name__)
        log_result("tools/call", "error", name)
        return tool_result(request_id, "The request could not be completed.", error=True)
    finally:
        session.close()
    log_result("tools/call", "ok", name)
    return tool_result(request_id, payload)


def handle(message: Any, factory: Any, raw: str, expected: str | None) -> dict[str, Any] | None:
    if not isinstance(message, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request."}}
    method = message.get("method")
    request_id = _request_id(message)
    notification = "id" not in message
    if not isinstance(method, str):
        if notification:
            return None
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32600, "message": "Invalid request."}}
    if notification or method.startswith("notifications/"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "initialize":
        version = object_params(message).get("protocolVersion")
        if version not in PROTOCOL_VERSIONS:
            version = PROTOCOL_VERSIONS[0]
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": INSTRUCTIONS,
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": list(TOOLS)}}
    if method == "tools/call":
        if factory is None:
            return tool_result(request_id, "The request could not be completed.", error=True)
        return call_tool(factory, request_id, object_params(message), raw, expected)
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Method not found."}}


def serve(stdin: TextIO, stdout: TextIO) -> None:
    raw = os.environ.get(TOKEN_ENV, "")
    configure_logging(raw)
    expected = os.environ.get(PROJECT_ENV, "").strip() or None
    engine = None
    factory = None
    try:
        try:
            engine, factory, _url = connect()
        except Exception as exc:
            LOG.error("mcp database unavailable type=%s", type(exc).__name__)
        for line in stdin:
            if not line.strip():
                continue
            try:
                incoming = json.loads(line)
            except json.JSONDecodeError:
                emit(stdout, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error."}}, raw)
                continue
            outgoing = handle(incoming, factory, raw, expected)
            if outgoing is not None:
                emit(stdout, outgoing, raw)
    finally:
        if engine is not None:
            engine.dispose()


def main() -> None:
    if len(sys.argv) > 1:
        sys.stderr.write("MOSS_AGENT_TOKEN is read from the environment.\n")
        raise SystemExit(2)
    from dotenv import load_dotenv

    load_dotenv(override=False)
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8")
        except (AttributeError, OSError, ValueError):
            pass
    try:
        serve(sys.stdin, sys.stdout)
    except BrokenPipeError:
        raise SystemExit(0) from None
    except Exception as exc:
        LOG.error("mcp stopped type=%s", type(exc).__name__)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
