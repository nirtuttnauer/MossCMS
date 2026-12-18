"""Agent tokens for the drafts-only MCP server.

An administrator issues an agent token for one workspace. The token is only
accepted by ``python -m app.agent_mcp``; the HTTP API rejects it like any other
unknown credential. An agent can read entries and save drafts. It cannot
publish, schedule, review, upload media, or change schemas or membership.

Every save runs as the administrator who issued the token, with the issuer's
field rules, and is recorded as ``agent:<name>`` in history and the audit log.
The token stops working when the issuer leaves the workspace or loses edit access.
"""

from sqlalchemy import select

from .models import ContentType, Membership, Project, Token, User
from .security import AGENT_TOKEN_KIND, CmsError, audit, issue_token, require, valid_email

MAX_SCOPES = 50


def _clean_scopes(session, project_id, scopes):
    if scopes is None:
        return []
    if not isinstance(scopes, list) or any(not isinstance(item, str) for item in scopes) or len(scopes) > MAX_SCOPES:
        raise CmsError(f"Scopes must be a list of at most {MAX_SCOPES} content type keys.")
    keys = sorted(set(scopes))
    if not keys:
        return []
    known = set(
        session.scalars(
            select(ContentType.key).where(ContentType.project_id == project_id, ContentType.key.in_(keys))
        ).all()
    )
    missing = [key for key in keys if key not in known]
    if missing:
        raise CmsError("Every scope must be a content type in this workspace.")
    return keys


def _issue(session, project, user, name, days, scopes, actor):
    label = name.strip() if isinstance(name, str) else ""
    if not label or len(label) > 100:
        raise CmsError("Use an agent token name of 1–100 characters.")
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 90:
        raise CmsError("Choose an agent token lifetime of 1–90 days.")
    keys = _clean_scopes(session, project.id, scopes)
    raw, _csrf = issue_token(
        session,
        AGENT_TOKEN_KIND,
        days=days,
        project_id=project.id,
        user_id=user.id,
        name=label,
        role="author",
        scopes=keys,
    )
    audit(session, project.id, actor, "agent_token.issue", name=label, days=days, scopes=keys)
    return raw


def issue_agent_token(session, identity, name="Agent", days=30, scopes=None):
    """Issue an agent token as the signed-in administrator."""
    require(identity, "admin", write=True)
    if identity.get("agent") or identity.get("delivery") or identity.get("drafts"):
        raise CmsError("Insufficient project permissions.", "FORBIDDEN")
    project = session.get(Project, identity["project_id"])
    if project is None:
        raise CmsError("Workspace not found.", "NOT_FOUND")
    return _issue(session, project, identity["user"], name, days, scopes, identity["actor"])


def operator_issue_agent_token(session, project_id, email, name="Agent", days=30, scopes=None):
    """Issue an agent token from the operator CLI for a workspace administrator."""
    project = session.get(Project, project_id) if isinstance(project_id, str) and project_id else None
    if project is None:
        raise CmsError("Workspace not found.", "NOT_FOUND")
    user = session.scalar(select(User).where(User.email == valid_email(email or "")))
    membership = session.get(Membership, (project.id, user.id)) if user else None
    if membership is None or membership.role != "admin":
        raise CmsError("Workspace administrator not found.", "NOT_FOUND")
    return _issue(session, project, user, name, days, scopes, "operator")


def revoke_agent_token(session, identity, token_id):
    require(identity, "admin", write=True)
    token = session.get(Token, token_id)
    if token is None or token.kind != AGENT_TOKEN_KIND or token.project_id != identity["project_id"]:
        raise CmsError("Token not found.", "NOT_FOUND")
    session.delete(token)
    audit(session, identity["project_id"], identity["actor"], "agent_token.revoke", tokenId=token_id)
    return True


def operator_revoke_agent_tokens(session, project_id, email, name):
    """Revoke every agent token with this name in one workspace. Returns the count."""
    project = session.get(Project, project_id) if isinstance(project_id, str) and project_id else None
    if project is None:
        raise CmsError("Workspace not found.", "NOT_FOUND")
    user = session.scalar(select(User).where(User.email == valid_email(email or "")))
    membership = session.get(Membership, (project.id, user.id)) if user else None
    if membership is None or membership.role != "admin":
        raise CmsError("Workspace administrator not found.", "NOT_FOUND")
    label = name.strip() if isinstance(name, str) else ""
    tokens = session.scalars(
        select(Token).where(Token.project_id == project.id, Token.kind == AGENT_TOKEN_KIND, Token.name == label)
    ).all()
    for token in tokens:
        session.delete(token)
    audit(session, project.id, "operator", "agent_token.revoke", name=label, count=len(tokens))
    return len(tokens)
