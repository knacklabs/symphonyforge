---
status: accepted
confirmed_by: "Ravi Kiran Vemula"
date: 2027-01-01
stories: [FORGE-CLOUD-1]
supersedes: ""
---

# Optional write-only Symphony Cloud protocol

## Context

`docs/product/BRIEF.md` lists "A hosted project management service or a database for workflow state" under Out of scope. Teams using Symphony Cloud asked for optional live visibility into in-progress Forge runs across laptops without moving workflow state out of Git or requiring a hosted service to use Forge.

On 1 January 2027, the owner approved adding an optional, off-by-default, write-only connector implementing an open 5-route HTTPS JSON sync protocol (`docs/cloud-protocol.md`).

## Decision

1. **Open, write-only protocol:** Forge defines a documented 5-endpoint JSON HTTP protocol (`POST /api/forge/device`, `POST /api/forge/device/token`, `GET /api/forge/repos`, `POST /api/forge/events`, `DELETE /api/forge/token`) defaulting to `https://symphony.knacklabs.ai`. Any compatible server may implement it. Forge reads no workflow state back from the server; Git remains the database.
2. **Off by default, explicit person consent:** Nothing is sent until a person runs `forge-cloud connect` in an interactive terminal (agents and redirected scripts are refused). Forge prints the privacy disclosure, exact machine name, and optional git identity (omitted with `--no-git-identity`) and asks for confirmation before the first network request. Non-default hosts or ports require typed confirmation.
3. **Strict allow-list and keyed hashes:** Only numeric counts, timestamps, closed-set status enums, validated model identifiers, and connection-keyed HMAC-SHA256 item hashes leave the machine in event batches. Code, prompts, plan text, finding details, questions, and file paths are never sent.
4. **Owner-only local storage and instant disconnect:** Credentials, repository caches, and queued rows use owner-only permissions on POSIX (`0600`/`0700`) and Windows (owner-only NTFS ACLs). `forge-cloud disconnect` revokes the token best-effort and removes local credentials and queued rows across remembered repositories.
5. **Update `docs/product/BRIEF.md`:** The "Out of scope" section is updated to note that Forge still needs no hosted service and Git remains the database, while documenting this optional write-only connector.

## Consequences

- New and existing client repositories receive `forge-cloud` off by default with zero Cloud network traffic until a developer connects.
- Transmission to a configured remote server is a one-way step: `forge-cloud disconnect` stops future reporting and removes local state, but cannot retract git identity or events already stored by the remote receiver.
- Open-source Forge remains completely self-contained and works identically without any Cloud server.
