# Agent drafts MCP

MossCMS ships a second stdio MCP server for AI agents that write content. An agent can create and edit entries, but everything it saves is a draft. A person reviews the draft in the admin and publishes it. The agent has no way to put text on the live site.

The read-only `python -m app.mcp` server is unchanged. It reads published entries with a delivery token.

## Issue an agent token

A workspace administrator issues the token on the server:

```sh
docker compose exec app python -m app.cli agent-token \
  --project WORKSPACE_ID --email ADMIN_EMAIL --name "Blog writer" --days 30 --scope article
```

- `--scope` limits the token to a content type and can be repeated. Without it, every content type in the workspace is in scope.
- `--days` is 1–90; the default is 30.
- The raw token is printed once. Only its SHA-256 digest is stored, and the audit log records the name, lifetime, and scopes.

The HTTP API does not accept an agent token. GraphQL, REST delivery, and the admin all answer 401.

## Run the server

```sh
MOSS_AGENT_TOKEN=... python -m app.agent_mcp
```

The token is read from `MOSS_AGENT_TOKEN`; a value on the command line is refused. `MOSS_PROJECT`, when set, must be the token's workspace.

| Tool | What it does |
| --- | --- |
| `list_content_types` | Content types in scope, with fields and, under custom permissions, the writable field paths |
| `list_drafts` | Entries of one content type with status, version, and whether a draft differs from the live version |
| `get_draft` | The working draft of one entry and its version |
| `create_draft` | A new entry, saved as a draft |
| `update_draft` | New draft values for an entry; pass the version from `get_draft` |

`create_draft` and `update_draft` take an optional `requestKey`. Retrying with the same key returns the first result instead of saving twice; the same key with different values is a conflict.

## What an agent cannot do

- Publish, unpublish, schedule, approve a review, archive, delete, restore, upload media, or change schemas, members, or tokens. There is no tool for these, and the agent identity cannot use those capabilities even when the code underneath is called directly.
- Change what readers see. A draft save on a published entry keeps the live snapshot and any captured schedule, as in [Draft, live, and scheduled content](../README.md#draft-live-and-scheduled-content). A draft save also clears a pending review approval, so an approved revision cannot be swapped after approval.
- Act beyond its issuer. Saves run as the administrator who issued the token, with that person's field rules, and its capabilities are the smaller of the agent set (read, create, edit) and the issuer's. When the issuer leaves the workspace, the token stops working.

## Where agent edits show up

History and the audit log record each save as `agent:<token name>`, so editors can see which drafts came from an agent before they publish. An administrator revokes every agent token with one name in a workspace with `python -m app.cli revoke-agent-token --project WORKSPACE_ID --email ADMIN_EMAIL --name "Blog writer"`. Revocation is recorded as `agent_token.revoke`.
