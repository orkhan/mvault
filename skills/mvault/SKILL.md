---
name: mvault
description: Save and fetch secrets in the user's self-hosted mVault through its REST API — generated passwords, demo or test user accounts, staging/production environment variables and API keys, JSON configs, and files. Use when the user asks to store, save, keep, persist, look up or retrieve something "in mVault" or "in my vault", or when you generated credentials or env vars that the user wants kept permanently.
---

# mVault

mVault is the user's own self-hosted vault. Everything is organised as **project → folder → record**:

- Project and folder types: `passwords`, `bank_cards`, `secrets`. A folder takes its project's type unless you pick another one when you create it, and it cannot change afterwards. A `secrets` project can hold a `passwords` folder for demo users.
- Record types: `password` (username, password, website, notes), `bank_card`, `variable` (an env var: the record name is the KEY), `json` (value, notes), `file`. A location takes records of its own type plus `json` and `file`. `variable` records only fit in `secrets` folders, and `secrets` projects keep records in folders, never at the project root.

Full reference: `docs/api.md` in the mVault repository (https://github.com/orkhan/mvault/blob/main/docs/api.md).

## Setup check

The helper `scripts/mvault.py` (next to this file; Python 3.9+, standard library only) reads `MVAULT_URL` and `MVAULT_TOKEN` from the environment. Start with:

```bash
python3 ~/.claude/skills/mvault/scripts/mvault.py whoami
```

(Use the path where this skill is installed.) If the variables are missing or the token is rejected, stop and ask the user to create a **Read and write** token in mVault under *Settings → API tokens*, then set `MVAULT_URL` and `MVAULT_TOKEN`. Never ask them to paste the token into the chat. If `whoami` shows `"scope": "read"`, you can only read.

## Rules

1. **Keep secrets out of command lines and the conversation.** Pass values on stdin (`<<'EOF'` heredoc) or from a file the user already has, never as arguments. Never print the token. Do not echo stored values back unless the user asks to see them. Confirm by name and location instead ("Saved 3 variables to Acme / Staging").
2. **Generate secrets locally**, e.g. `python3 -c "import secrets; print(secrets.token_urlsafe(24))"`, and pipe them straight into the helper, so they are written once, to mVault.
3. **Be idempotent.** The helper creates or updates by name (`?upsert=1`). Re-running a save updates the record and keeps the old value in its history. Check names with `tree` or `search` first if unsure.
4. **Choose clear names.** Use the project name the user gives (often the product or startup name). Use environment names for secrets folders (`Development`, `Staging`, `Production`), and a `passwords` folder such as `Demo users` for accounts.
5. **Don't delete** projects, folders or records unless the user explicitly asks. Deleting is not undoable through the API.
6. On an error, read the JSON message. `409` means the name exists with another type, `400` includes the failing `fields`, and `404` means not found or not shared with you. Fix the request; don't retry blindly.

## Commands

```bash
MV="python3 ~/.claude/skills/mvault/scripts/mvault.py"

$MV whoami                                   # token check
$MV tree                                     # projects, folders, record counts
$MV search stripe                            # names only, no values

# Get or create a project/folder
$MV ensure --project "Acme" --project-type secrets --folder "Staging"
$MV ensure --project "Acme" --folder "Demo users" --folder-type passwords

# Store env vars (a .env body on stdin; existing keys are updated, others left alone)
$MV put-env --project "Acme" --folder "Staging" --create <<'EOF'
DATABASE_URL=postgres://app:...@db.internal/app
STRIPE_SECRET_KEY=sk_test_...
PUBLIC_URL=https://staging.example.com
EOF
$MV put-env --project "Acme" --folder "Staging" --file .env.staging   # or from a file

# Read them back
$MV get-env --project "Acme" --folder "Staging" > .env.staging        # .env text
$MV get-env --project "Acme" --folder "Staging" --json

# Store a demo user (data JSON on stdin)
$MV put-record --project "Acme" --folder "Demo users" --folder-type passwords --create \
  --type password --name "Demo admin" <<'EOF'
{"username": "demo-admin@example.com", "password": "...", "website": "https://staging.example.com", "notes": "Seeded admin for demos"}
EOF

# JSON document / file
$MV put-record --project "Acme" --folder "Staging" --type json --name "feature-flags" <<'EOF'
{"value": {"new_checkout": true}, "notes": "staging flags"}
EOF
$MV put-record --project "Acme" --folder "Staging" --type file --name "Deploy key" --attach ./id_ed25519 --data-file <(echo '{}')

# Read one record with its values
$MV get-record --project "Acme" --folder "Demo users" --name "Demo admin"
$MV get-record --id 87
```

Generating and storing in one step, without the value appearing anywhere else:

```bash
PASS=$(python3 -c "import secrets; print(secrets.token_urlsafe(20))")
printf '{"username": "qa-user@example.com", "password": "%s", "website": "https://staging.example.com"}' "$PASS" \
  | $MV put-record --project "Acme" --folder "Demo users" --folder-type passwords --create --type password --name "QA user"
unset PASS
```

When you also write the generated values into project files (seed scripts, `.env.example`), keep real secrets out of committed files. Put placeholders there, and say the real values are in mVault at *Project / Folder*.

## Direct API (when the helper does not fit)

`Authorization: Bearer $MVAULT_TOKEN`, base `$MVAULT_URL/api/v1/`:

- `GET /projects/?name=` · `POST /projects/?upsert=1` `{"name","type"}` · `GET /projects/{id}/` (with folders)
- `POST /projects/{id}/folders/?upsert=1` `{"name","type"?}`
- `GET|POST /folders/{id}/records/` (`?upsert=1`; body `{"type","name","data":{…}}`) · `GET|PATCH|DELETE /records/{id}/`
- `GET|PUT /folders/{id}/env/` (JSON `{"variables":{…}}` or `text/plain` .env; `?format=json` to read as JSON)
- `GET /search/?q=`

Lists and search return names and ids only. `GET /records/{id}/` and `GET /folders/{id}/env/` return values, and every read is recorded in the user's mVault activity log.
