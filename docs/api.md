# REST API

mVault has a small JSON API for scripts, CI jobs and AI agents (Claude Code, Codex and others): create projects, folders and records, store generated passwords and environment variables, and read them back. It works with the same members, projects, sharing rules and audit log as the web app.

- Base address: `https://vault.example.com/api/v1/` (your `MVAULT_BASE_URL` + `/api/v1/`).
- Authentication: a personal **API token** in the `Authorization` header.
- Requests and responses are JSON (UTF-8). Responses are sent with `Cache-Control: no-store`.
- For AI agents there is a ready-made [Claude skill](#claude-skill) in [`skills/mvault/`](../skills/mvault/).

## API tokens

Create tokens in **Settings → API tokens**. Give the token a name (for example *Claude Code*), choose a scope and an expiry, and confirm with your current password. The token (`mvt_…`) is **shown once**. Copy it into your password manager or the environment of the tool that uses it.

| Scope | Can do |
|---|---|
| **Read only** | `GET` requests: list projects, folders and records, read values, export `.env` files, download files. |
| **Read and write** | Everything above, plus create, change and delete projects, folders and records. |

A token acts as the member who created it. It sees the member's own projects and what is shared with them (shares stay read-only), and nothing else. Administrator accounts cannot use the API, because they have no vault.

- Only a SHA-256 hash of each token is stored. The list in Settings shows the first characters (`mvt_AbC1…`), the scope, the last use and the expiry.
- Revoke a token in Settings at any time. Requests with it stop working at once.
- Repeated requests with wrong tokens are throttled per client address, with the same limits as password sign-in (`MVAULT_LOGIN_MAX_ATTEMPTS`). Throttled requests get `429`.
- A member who must change their password (for example after an administrator reset) gets `403` until they change it in the web app.
- Creating, revoking and using tokens shows in **Activity**: every write, and every read of a record's values (`api_record_read`), `.env` export and file download, with the token's first characters.

```bash
export MVAULT_URL=https://vault.example.com
export MVAULT_TOKEN=mvt_...          # keep it out of shell history and committed files
curl -s -H "Authorization: Bearer $MVAULT_TOKEN" "$MVAULT_URL/api/v1/"
```

```json
{"api": "mvault", "version": 1, "app_version": "0.11.0",
 "user": {"email": "alex@example.com", "name": "Alex"},
 "token": {"name": "Claude Code", "scope": "write", "expires_at": "2027-03-12T10:00:00+00:00"}}
```

## Concepts

| Thing | Types | Notes |
|---|---|---|
| **Project** | `passwords`, `bank_cards`, `secrets` (legacy `json`, `files` are read-only names) | Owned by one member; names are unique per member. |
| **Folder** | same as projects | Sits in a project. Its type defaults to the project's and can be chosen on creation; it cannot change afterwards. |
| **Record** | `password`, `bank_card`, `variable`, `json`, `file` | Lives in a folder, or directly in a project (not in `secrets` projects, which keep records in folders). |

A location accepts records of its own type plus `json` and `file`:

| Location type | Record types |
|---|---|
| `passwords` | `password`, `json`, `file` |
| `bank_cards` | `bank_card`, `json`, `file` |
| `secrets` | `variable`, `json`, `file` (and `.env` import/export) |

Record values live in `data`:

| Record type | `data` fields |
|---|---|
| `password` | `username`, `password`, `website` (a bare host becomes `https://…`), `notes` |
| `bank_card` | `cardholder`, `number` (Luhn-checked), `expiration` (`MM/YY`), `cvv`, `issuer`, `pin`, `notes` |
| `variable` | `value`, `value_type` (`secret` or `plain`; guessed from the key when omitted). The record `name` is the key: letters, digits and `_`, not starting with a digit. |
| `json` | `value` (any JSON value, or a string holding JSON), `notes` |
| `file` | `notes`; the file itself is uploaded separately (see [Files](#files)) |

Validation is the same as in the web forms. Names are unique (case-insensitive) within their location.

## Endpoints

| Method and path | Scope | Description |
|---|---|---|
| `GET /api/v1/` | read | The token's member and scope. |
| `GET /api/v1/search/?q=` | read | Projects, folders and records whose name contains `q`. Names and ids only, no values. |
| `GET /api/v1/projects/` | read | Your projects and projects shared with you (`access`: `owner` or `shared`). Filters: `?name=` (exact, case-insensitive), `?q=` (contains). |
| `POST /api/v1/projects/` | write | Create `{"name", "type", "icon"?}`. With `?upsert=1` an existing project of that name is returned instead of `409`. |
| `GET /api/v1/projects/{id}/` | read | A project with its folders (`record_count` each) and `root_record_count`. |
| `PATCH /api/v1/projects/{id}/` | write | Rename or change `icon`. The type cannot change. |
| `DELETE /api/v1/projects/{id}/` | write | Delete the project with its folders and records (as in the web app; stored files are removed). |
| `GET /api/v1/projects/{id}/folders/` | read | Folders. Filter `?name=`. |
| `POST /api/v1/projects/{id}/folders/` | write | Create `{"name", "type"?, "icon"?}`; `type` defaults to the project's. `?upsert=1` returns an existing folder. |
| `GET /api/v1/folders/{id}/` | read | One folder. |
| `PATCH /api/v1/folders/{id}/` | write | Rename or change `icon`. |
| `DELETE /api/v1/folders/{id}/` | write | Delete the folder and its records. |
| `GET /api/v1/projects/{id}/records/` | read | Records directly in the project; `?all=1` includes records in folders. Filters `?type=`, `?name=`, `?q=`. Metadata only. |
| `POST /api/v1/projects/{id}/records/` | write | Create a record directly in the project. |
| `GET /api/v1/folders/{id}/records/` | read | Records in the folder (same filters). Metadata only. |
| `POST /api/v1/folders/{id}/records/` | write | Create a record in the folder. |
| `GET /api/v1/records/{id}/` | read | One record **with its values** (`data`, and `file` for file records). Audited. |
| `PATCH /api/v1/records/{id}/` | write | Change `name` and/or some `data` fields; fields you leave out keep their values. A revision is saved first. |
| `DELETE /api/v1/records/{id}/` | write | Delete the record. |
| `GET /api/v1/records/{id}/file/` | read | Download a file record's file (`Content-Disposition: attachment`). |
| `GET /api/v1/folders/{id}/env/` | read | A secrets folder as a `.env` file; `?format=json` gives `{"variables": {"KEY": "value"}}`. |
| `PUT /api/v1/folders/{id}/env/` | write | Add or update variables in a secrets folder (see below). `POST` works too. |

Only the record and `.env` endpoints return values. Lists and search never do.

### Creating records

```bash
curl -s -X POST "$MVAULT_URL/api/v1/folders/12/records/" \
  -H "Authorization: Bearer $MVAULT_TOKEN" -H "Content-Type: application/json" \
  --data @- <<'JSON'
{"type": "password", "name": "Demo admin",
 "data": {"username": "demo-admin", "password": "generated-password", "website": "staging.example.com", "notes": "Seeded demo user"}}
JSON
```

The response (`201`) is the record's metadata. It never echoes the values:

```json
{"id": 87, "project_id": 5, "folder_id": 12, "type": "password", "name": "Demo admin",
 "created_at": "2026-12-12T09:30:00+00:00", "updated_at": "2026-12-12T09:30:00+00:00"}
```

Add `?upsert=1` to update the record if one with the same name and type already exists there. That makes repeated runs safe. With upsert, `data` is merged into the existing values.

### Environment variables in bulk

Send a JSON object, or a `.env` file as `text/plain`. Existing keys are updated, new keys are created, and other variables in the folder are left alone.

```bash
# JSON; value_type (secret|plain) applies to all, otherwise guessed per key (secret unless the key looks like a plain setting: PUBLIC_…, HOST, PORT, DEBUG, REGION, FEATURE… — and always secret for PASSWORD, SECRET, TOKEN, API_KEY, AUTH…)
curl -s -X PUT "$MVAULT_URL/api/v1/folders/7/env/" -H "Authorization: Bearer $MVAULT_TOKEN" \
  -H "Content-Type: application/json" --data '{"variables": {"PUBLIC_URL": "https://staging.example.com", "FEATURE_X": "on"}}'

# A .env file
curl -s -X PUT "$MVAULT_URL/api/v1/folders/7/env/" -H "Authorization: Bearer $MVAULT_TOKEN" \
  -H "Content-Type: text/plain" --data-binary @.env.staging
# {"created": ["FEATURE_X"], "updated": ["PUBLIC_URL"]}

# Read them back
curl -s -H "Authorization: Bearer $MVAULT_TOKEN" "$MVAULT_URL/api/v1/folders/7/env/" > .env.staging
```

### Files

File records need object storage (S3/MinIO) to be configured. Upload either way:

```bash
# multipart (any size up to 50 MB)
curl -s -X POST "$MVAULT_URL/api/v1/folders/12/records/" -H "Authorization: Bearer $MVAULT_TOKEN" \
  -F type=file -F name="Deploy key" -F notes="staging" -F file=@id_ed25519

# JSON with base64 content (bodies up to 10 MB)
{"type": "file", "name": "Deploy key", "file": {"filename": "id_ed25519", "content_base64": "…", "content_type": "text/plain"}}
```

To replace the file of an existing record, `PATCH` it with a JSON `file` object, or `POST` the multipart form again with `?upsert=1`.

### Typical flow

1. `POST /projects/?upsert=1` with `{"name": "Acme", "type": "secrets"}` returns the project id.
2. `POST /projects/{id}/folders/?upsert=1` with `{"name": "Staging"}`. For a folder of demo users, also send `{"name": "Demo users", "type": "passwords"}`.
3. `PUT /folders/{staging}/env/` stores the variables. `POST /folders/{demo}/records/?upsert=1` stores each demo user.
4. Later, `GET /search/?q=Acme` or `GET /projects/?name=Acme` finds the ids, and `GET /records/{id}/` or `GET /folders/{id}/env/` reads the values.

## Errors

Errors are JSON: `{"error": "message"}`. Validation errors also carry `fields`:

```json
{"error": "Validation failed.", "fields": {"website": ["Enter a valid URL."]}}
```

| Status | Meaning |
|---|---|
| `400` | Invalid body, unknown field or type, or validation failed. |
| `401` | Missing, wrong, expired or revoked token (`WWW-Authenticate: Bearer`). |
| `403` | Read-only token used for a write, a write to a project shared with you, or a password change is pending. |
| `404` | Not found, or not visible to this token's member. |
| `405` | Method not allowed on this path. |
| `409` | A project, folder or record with that name already exists. The body includes its `id`; use `?upsert=1` where available. |
| `429` | Too many failed token attempts from this address. |
| `502` | Object storage failed while saving or reading a file. |

Error messages never contain record values.

## Claude skill

[`skills/mvault/`](../skills/mvault/) is a [Claude Code skill](https://docs.claude.com/en/docs/claude-code/skills). With it, Claude saves the passwords, demo users and environment variables it generates into your mVault, and reads them back when you ask. It includes `scripts/mvault.py`, a small client that uses only the Python standard library. It reads the token from the environment and secret values from files or stdin, so they never appear on a command line or in the conversation.

Install it for all your projects:

```bash
mkdir -p ~/.claude/skills
cp -R skills/mvault ~/.claude/skills/        # from a checkout of the mVault repository
```

Or download just that folder from GitHub. To share it with a team, put it in a project's `.claude/skills/` directory instead.

Then give Claude Code your server and a token. Use a dedicated **Read and write** token with an expiry. Set them in your shell profile, or in `~/.claude/settings.json` under `"env"`:

```bash
export MVAULT_URL=https://vault.example.com
export MVAULT_TOKEN=mvt_...
```

Ask in plain words, for example: *"Create demo users for staging and save them in mVault under Acme / Demo users"* or *"Store these staging env vars in mVault, project Acme, folder Staging"*. See [`skills/mvault/SKILL.md`](../skills/mvault/SKILL.md) for what Claude is told to do.

## Security notes

- Treat a token like a password. Anyone who has it can do what its scope allows, as you, until it expires or is revoked. Prefer short expiries and read-only tokens where writing is not needed.
- The API is not available with the browser session (cookies are ignored), so it needs no CSRF token, and other websites cannot use your signed-in browser to call it.
- Values cross the network in the clear inside TLS. Always use `https://` in production. The client script refuses other schemes except `http://` for local testing.
