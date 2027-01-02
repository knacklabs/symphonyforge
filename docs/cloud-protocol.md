# Symphony Cloud Sync Protocol (v1)

Forge's Cloud connector speaks an open, write-only, 5-endpoint JSON HTTP protocol. The default server endpoint is:

```
DEFAULT_URL = "https://symphony.knacklabs.ai"
```

Any compatible receiver implementing these five endpoints can accept Forge live progress events when a person explicitly connects with `forge-cloud connect --url <base>`.

## Transport rules

- **HTTPS required:** Every request requires `https://`, except plain `http://` to loopback hosts (`localhost`, `127.0.0.1`, `[::1]`). Scheme enforcement runs inside `src/forge/adapters/cloud_http.py` as the last decision point before every call.
- **No redirects:** Redirect responses (`3xx`) are never followed, preventing bearer tokens from crossing hosts.
- **No non-HTTP handlers:** Only `HTTPHandler` and `HTTPSHandler` are registered on the `urllib.request.OpenerDirector` (no `FileHandler`, `FTPHandler`, or `DataHandler`).
- **Headers:**
  - `User-Agent: symphony-forge/<version>`
  - `Content-Type: application/json`
  - `Authorization: Bearer <token>` on authenticated routes
- **Response limit:** Responses larger than 1 MiB (`ANSWER_LIMIT = 1024 * 1024`) are treated as a transport failure (`status = 0`).
- **Bounded batches:** Event uploads contain at most `MAX_BATCH_ROWS = 200` allow-listed rows per request.

## Endpoints

### 1. Start device authorization

- `POST /api/forge/device`
- Auth: none
- Timeout: 10 seconds
- Request body:
  ```json
  {
    "device_name": "workstation",
    "os": "macos",
    "forge_version": "1.2.75",
    "git_name": "Optional Name",
    "git_email": "optional@example.com"
  }
  ```
  `git_name` and `git_email` are omitted when `--no-git-identity` is passed, unset in git config, or invalid.
- Response (`200 OK`):
  ```json
  {
    "device_code": "...",
    "user_code": "BCDF-GHJK",
    "verification_url": "https://symphony.knacklabs.ai/connect?code=BCDF-GHJK",
    "expires_in": 600,
    "interval": 5
  }
  ```
  Forge validates that `verification_url` uses `https://` (or loopback `http://`) with no userinfo or whitespace, and that `user_code` contains only 1–64 ASCII letters, digits, hyphens, or underscores, before displaying or opening them.
- Errors: `429` with optional `Retry-After` seconds header tells the user how long to wait.

### 2. Poll for device approval

- `POST /api/forge/device/token`
- Auth: none
- Timeout: 10 seconds
- Request body: `{ "device_code": "..." }`
- Response (`200 OK`):
  - Pending: `{ "status": "pending" }`
  - Approved:
    ```json
    {
      "status": "approved",
      "token": "sfc_...",
      "token_id": "<uuid>",
      "github_login": "octocat",
      "expires_at": "2027-12-30T09:00:00+00:00"
    }
    ```
  - Denied: `{ "status": "denied" }`
  - Expired: `{ "status": "expired" }`
- Also handles `429` (honors `Retry-After` seconds) and `400` `slow_down` (adds 5s backoff), `access_denied`, and `expired_token`.

### 3. List authorized repositories

- `GET /api/forge/repos`
- Auth: `Authorization: Bearer <token>`
- Timeout: 5 seconds
- Response (`200 OK`):
  ```json
  {
    "repos": [
      {
        "id": 12345,
        "name_hash": "<sha256 hex>"
      }
    ],
    "refresh_after": 3600
  }
  ```
  `name_hash` is computed locally as:
  ```
  sha256(f"forge-repo:{token_id}:{owner.lower()}/{name.lower()}").hexdigest()
  ```
  Repository names that are not in this list never leave the developer's machine.

### 4. Upload allow-listed events

- `POST /api/forge/events`
- Auth: `Authorization: Bearer <token>`
- Timeout: 5 seconds
- Request body:
  ```json
  {
    "v": 1,
    "repo_id": 12345,
    "forge_version": "1.2.75",
    "sent_at": "2027-01-01T12:00:00+00:00",
    "events": [ ... ]
  }
  ```
- Status codes:
  - `200`: accepted
  - `400`: invalid batch payload
  - `401`: token revoked or expired (marks `cloud-needs-connect`)
  - `403`: repository grant changed (refresh repository list and re-verify)
  - `413`: request batch too large (reduce batch size and retry; do not discard valid rows)
  - `5xx` / timeout / `0`: transient error (retain queued rows and retry with backoff)

### 5. Revoke connection token

- `DELETE /api/forge/token`
- Auth: `Authorization: Bearer <token>`
- Timeout: 3 seconds
- Best-effort revocation on `forge-cloud disconnect` (`200`, `204`, or `401` confirm the token is inactive). Local credentials and queued rows are always removed even if the server cannot be reached.

## Allow-listed event schema

Every row is rebuilt from a strict allow-list in `src/forge/state/cloud_spool.py`. Local keys not listed here are dropped.

Common envelope:

| Key | Rule |
|---|---|
| `id` | UUID |
| `type` | `lane`, `run`, `beat`, `phase`, `review`, `pr`, `wait`, or `finished` |
| `at` | ISO-8601 timestamp with timezone offset |
| `item` | Connection-keyed HMAC-SHA256 truncated to 32 hex chars (`hmac(token_id, "forge-item:" + item)[:32]`); unauthenticated `--preview` uses unkeyed SHA-256 |
| `story` | Same hash for the parent story key, or `null` for fixes |
| `kind` | `story`, `task`, or `fix` |
| `round` | Optional integer `>= 1` |

Type-specific keys:

| Type | Keys |
|---|---|
| `lane` | `lane_id` (UUID), `phase` (`joined`, `waiting`, `admitted`, `left`), `lane` (`agents`, `tests`), `run_kind` (enum), optional `wait_reason` (enum) |
| `run` | `run_id` (UUID), `phase` (`start`, `end`), `run_kind` (enum), optional `family` (short token), `model` (safe identifier, max 64 chars, no `..`/spaces/paths), `effort` (`low`, `medium`, `high`, `xhigh`, `max`), `outcome` (enum), `input_tokens`, `cached_input_tokens`, `output_tokens` (ints) |
| `beat` | `run_id` (UUID), optional `model`, token counts, `done`, `total` (ints) |
| `phase` | `phase` (`building`, `fixing_findings`) |
| `review` | optional `review_round` (int `>= 1`), `outcome` (`clean`, `blocked`, `failed`), `findings` (integer count only; finding text/paths are never copied) |
| `pr` | `number` (positive int) |
| `wait` | optional `wait_id` (UUID), `phase` (`start`, `end`), `wait_kind` (`owner`, `dependency`), `reason` (enum; required when `phase == "start"`) |
| `finished` | none |
