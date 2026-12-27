# Deployment Guide

This guide separates the Oracle ARM64 production runbook from local development. Repository scripts are authoritative for production; ordinary Docker Compose commands are for the clearly labeled development section only.

Before upgrading, review the [connector policy](../development/security-connectors.md). MES REST calls require their own `MES_ALLOWED_ORIGINS` entry in the production environment file. Both production Caddy templates set one year of HSTS on the public HTTPS host. Check certificate renewal before rollout. Browsers will require HTTPS on this host for the lifetime of the policy.

---

## 1. Oracle ARM64 Production Deployment

### 1.1 Fixed target and topology

| Item | Production contract |
|------|---------------------|
| Public hostname | `qms.smartindustry.world` |
| Compute | Single Oracle Cloud Ampere ARM64 host |
| Tenant/test mode | `TENANT_MODE=single`, `E2E_MODE=false`; single tenant with production E2E endpoints disabled |
| Management plane | Tailscale SSH and private acceptance |
| Public edge | Namecheap BasicDNS `qms` A → `150.230.197.45` → Caddy on `80/443` |
| Data services | PostgreSQL 15, Redis 7, Neo4j 5 |
| Application services | backend, graph-worker, web/Caddy |
| AI | Production omits Ollama. Chat and embeddings default to a private model relay. Keep upstream keys out of the public demo application. |

Caddy has the fixed production address `172.30.0.10`, and backend `--forwarded-allow-ips` trusts only that address. This is the trusted-proxy boundary used for source-IP handling and login rate limiting. Do not change `172.30.0.0/24`, the Caddy address, or the allowlist without rerunning the proxy probe.

`/` is the one explicit exception to the route-protection convention and serves the public home page. `/login` remains the authentication entry. `/dashboard` and every quality/business route remain protected by `ProtectedRoute`, RBAC, factory scope, and product-line scope. A public home page does not expose business data. Employee access JWTs expire within 120 minutes. Logout revokes the browser session. Password reset or account deactivation revokes all sessions for that employee. Update all API instances together. Access tokens issued without a `sid` receive HTTP 401. Use a valid refresh token or sign in again.

#### Browser scripts and analytics

The [application](../../frontend/index.html) runs only same-origin scripts. Analytics is off by default. Only the production public demo can opt in. Host [the isolated frame](../../deploy/metrics/README.md) on a separate static origin at `metrics.smartindustry.world` with its own Caddy instance and `OPENQMS_METRICS_ENABLED=true`. Synchronize the production controller and edge configuration, then set `VITE_A7S_ENABLED=true` in the production environment file and rebuild the public demo. Previews and private hosts remain excluded. Disabling the frame stops new loads. Existing tabs must reload.

##### Campaign links and verification

Copy the full link for each placement. Use `utm_source` for the source and `utm_medium` to distinguish placements within that source. Public campaigns use `openqms_demo`. For internal checks on production, use `openqms_demo_qa` to separate QA traffic. Keep each tag to 1–64 lowercase letters, digits or underscores. Omit contact details, company names, document IDs and credentials.

| Placement | Link to copy |
|------|-----------|
| GitHub About | `https://qms.smartindustry.world/?utm_source=github&utm_medium=about&utm_campaign=openqms_demo` |
| GitHub README (Chinese) | `https://qms.smartindustry.world/?utm_source=github&utm_medium=readme_cn&utm_campaign=openqms_demo` |
| GitHub README (English) | `https://qms.smartindustry.world/?utm_source=github&utm_medium=readme_en&utm_campaign=openqms_demo` |
| WeChat direct message | `https://qms.smartindustry.world/?utm_source=wechat&utm_medium=friend&utm_campaign=openqms_demo` |
| WeChat group | `https://qms.smartindustry.world/?utm_source=wechat&utm_medium=group&utm_campaign=openqms_demo` |
| WeChat Moments | `https://qms.smartindustry.world/?utm_source=wechat&utm_medium=moments&utm_campaign=openqms_demo` |
| Feishu | `https://qms.smartindustry.world/?utm_source=feishu&utm_medium=share&utm_campaign=openqms_demo` |
| Link copied on the demo home page | `https://qms.smartindustry.world/?utm_source=openqms&utm_medium=share&utm_campaign=openqms_demo` |
| Team sharing | `https://qms.smartindustry.world/?utm_source=openqms_team&utm_medium=share&utm_campaign=openqms_demo` |
| Partner referral | `https://qms.smartindustry.world/?utm_source=partner&utm_medium=referral&utm_campaign=openqms_demo` |
| Community | `https://qms.smartindustry.world/?utm_source=community&utm_medium=social&utm_campaign=openqms_demo` |
| Internal QA | `https://qms.smartindustry.world/?utm_source=internal_qa&utm_medium=internal&utm_campaign=openqms_demo_qa` |

When public demos are enabled, **Share demo link** copies the current site's home page with only the fixed `openqms / share / openqms_demo` tags. If the clipboard is unavailable, copy the link manually. These tags identify the share button. Use the dedicated WeChat links above to distinguish direct messages, groups and Moments.

The home page logo, sign-in links and redirects to sign-in from protected pages or expired sessions carry forward only the three valid UTM fields from the current URL. Successful sign-in opens a clean `/dashboard`. The app does not store tags across visits.

In a fresh browser session, open the internal QA link, follow the home page logo and sign in with a demo account. Verify the three campaign tags on the login page and the clean dashboard URL after sign-in. When disabled, verify that no analytics frame or requests appear. When enabled, only the listed campaign combinations may cross the frame boundary. Filter reports by the analytics hostname. The new anonymous browser ID has no link to the old one. The four module conversions measure the first entry per module within 30 minutes of viewing the dashboard in the same document.

### 1.2 Environment files and the production wrapper

Root `.env` / `.env.production` files are consumed by Compose. On first deployment, `init-production-env.sh` atomically creates a mode-`0600` `.env.production`. Never paste real generated values, DSNs, or private-key contents into documentation, tickets, or chat.

After initialization, **every production Compose command** must use:

```text
./scripts/production-compose.sh <subcommand> ...
```

The wrapper pins project name `openqms`, project directory, `.env.production`, and `docker-compose.prod.yml`, then strips ambient overrides that could replace validated production values. Do not reconstruct the production Compose invocation by hand.

First pin the Mac operator repository to one immutable release whose tracked worktree and index both match HEAD; unrelated untracked plan/reference files are not deployment identity. Do not use remote deletion on the first deployment. Deployment bytes come only from `git archive "$RELEASE_SHA"` extracted into a private mode-`0700` stage, never from the mutable working tree; the path stream likewise comes from the `git ls-tree` commit object. The manifest records SHA-256 plus Git-relevant mode `100644`/`100755` for every tracked path and rejects symlinks or unsafe paths. Oracle verifies the manifest itself, the verifier, every tracked-file hash/mode, and the complete deployable path set. The only exclusions are persistent runtime state: `.env.production`, `backups/`, `.release-sha`, and `.release-manifest`. Any extra or stale source, configuration, or script fails closed. Only successful content verification permits the non-secret `RELEASE_SHA` marker to be written and read back. The stage is removed on normal completion, EXIT, or signals:

```bash
set +x
set -euo pipefail
cd '<local-openqms-checkout>'
export LOCAL_RELEASE_REPO=$(pwd -P)
git checkout --detach '<immutable-release-sha>'
git diff --quiet
git diff --cached --quiet
export RELEASE_SHA=$(git rev-parse HEAD)
export ORACLE_SSH_TARGET=ubuntu@100.84.141.70
export ORACLE_SSH_KEY="$HOME/.ssh/<private-key-file>"
RELEASE_STAGE=""
cleanup_release_stage() {
  if [[ -n "$RELEASE_STAGE" ]]; then
    rm -rf -- "$RELEASE_STAGE"
    RELEASE_STAGE=""
  fi
}
handle_release_signal() {
  trap - HUP INT TERM QUIT
  cleanup_release_stage
  exit 1
}
trap cleanup_release_stage EXIT
trap handle_release_signal HUP INT TERM QUIT
RELEASE_STAGE=$(mktemp -d)
chmod 700 "$RELEASE_STAGE"
RELEASE_MANIFEST="$RELEASE_STAGE/.release-manifest"
umask 022
git archive --format=tar "$RELEASE_SHA" | tar -xf - -C "$RELEASE_STAGE"
git ls-tree -r -z --name-only "$RELEASE_SHA" | \
  python3 "$RELEASE_STAGE/scripts/check-release-tree.py" create --root "$RELEASE_STAGE" \
  > "$RELEASE_MANIFEST"
git ls-tree -r -z --name-only "$RELEASE_SHA" | \
  rsync --from0 --files-from=- -a \
    -e "ssh -i $ORACLE_SSH_KEY" \
    "$RELEASE_STAGE/" "$ORACLE_SSH_TARGET:/opt/openqms/"
scp -i "$ORACLE_SSH_KEY" \
  "$RELEASE_MANIFEST" \
  "$ORACLE_SSH_TARGET:/opt/openqms/.release-manifest"
export RELEASE_MANIFEST_SHA=$(python3 -c 'import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "$RELEASE_MANIFEST")
export RELEASE_GUARD_SHA=$(python3 -c 'import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "$RELEASE_STAGE/scripts/check-release-tree.py")
export REMOTE_RELEASE_VERIFY='test "$(sha256sum .release-manifest | cut -d " " -f1)" = "'"$RELEASE_MANIFEST_SHA"'" && test "$(sha256sum scripts/check-release-tree.py | cut -d " " -f1)" = "'"$RELEASE_GUARD_SHA"'" && python3 scripts/check-release-tree.py verify --root . --manifest .release-manifest >/dev/null'
ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" \
  "cd /opt/openqms && $REMOTE_RELEASE_VERIFY"
printf '%s\n' "$RELEASE_SHA" | \
  ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" \
    'cat > /opt/openqms/.release-sha'
REMOTE_RELEASE_SHA=$(ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" 'cat /opt/openqms/.release-sha')
test "$REMOTE_RELEASE_SHA" = "$RELEASE_SHA"
command -v python3.11 >/dev/null
command -v node >/dev/null
command -v npm >/dev/null
test "$(python3.11 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')" = "3.11"
test "$(node -p 'process.versions.node.split(".")[0]')" = "20"
python3.11 -m venv "$RELEASE_STAGE/backend/.venv"
"$RELEASE_STAGE/backend/.venv/bin/python" -m pip install \
  --disable-pip-version-check --no-input \
  -r "$RELEASE_STAGE/backend/requirements.txt" \
  --index-url https://pypi.org/simple
"$RELEASE_STAGE/backend/.venv/bin/python" -m pip install --index-url https://pypi.org/simple pytest setuptools==79.0.1
(cd "$RELEASE_STAGE/frontend" && npm ci)
```

Local migration code, tests/preflight, and remote containers must all come from this same immutable release. Run the following in the **Oracle host `/opt/openqms` shell**:

```bash
cd /opt/openqms
SITE_ADDRESS=qms.smartindustry.world \
  TAILSCALE_IP='<tailscale-ip>' \
  OUTPUT_PATH=.env.production \
  ./scripts/init-production-env.sh
./scripts/production-compose.sh config --quiet
./scripts/production-compose.sh up -d db redis neo4j
./scripts/production-compose.sh ps
```

The `.env.production` container DSN uses the Compose hostname `db:5432`. Host-side migration, identity, and preflight commands use `127.0.0.1:<tunnel-port>` through an SSH tunnel to the same Oracle instance. The strings differ, but the runtime database identity must match.

### 1.3 Public demo accounts and standalone Vite

Keep `DEMO_ACCOUNT_MODE=disabled` in production (also the default if omitted), set `VITE_PUBLIC_DEMO_ENABLED=false`, and clear all three frontend credential inputs. Initial seed assigns independent random passwords to disabled engineer, manager and viewer records. On upgrade the single-tenant backend disables legacy business seed accounts with published passwords, revokes refresh sessions and records the change. Login, refresh and access-token checks also reject these credentials. On upgrade, wait for previously issued access tokens to expire before reactivating these accounts. Initialize privileged passwords privately before launch and rotate previously published passwords on upgrade. In a private terminal run `./scripts/production-compose.sh run --rm --no-deps backend python -m app.cli.bootstrap_admin --username admin --replace-existing`. In user management, reset each required business account privately and review its role and grants before activation. Never pass business usernames to the admin command, which grants administrator access.

Synchronize trusted host scripts and Compose templates before rollout. Isolated previews use `preview` in the trusted `compose.preview.yml` for the shared identities. Only on disposable synthetic data, configure the following read-only mode before initial seed. For two extra writable accounts use `public` and the JSON below. Frontend flags cannot enable backend login. Re-running seed does not reset existing users.

```env
DEMO_ACCOUNT_MODE=viewer
VITE_PUBLIC_DEMO_ENABLED=true
VITE_PUBLIC_DEMO_USERNAME=viewer
VITE_PUBLIC_DEMO_PASSWORD=Viewer@2026
VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS=
```

Browser-visible Viewer values are intentional read-only demo credentials, not secrets. `VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS` is an **optional, blank-by-default public build input**; this instance permits only `engineer` and `manager` as additional accounts. When editing the existing mode-`0600` server `.env.production`, replace an existing blank value if the key exists; append only when the key is absent from an older file. `admin` and `groupadmin` remain private and must never appear in this variable. Add exactly one JSON line and never replace generated database/JWT secrets or print the file:

```env
VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS=[{"username":"engineer","password":"Engineer@2026"},{"username":"manager","password":"Manager@2026"}]
```

The new wrapper accepts a missing or blank key, so synchronize the immutable source and verify its manifest first; edit `.env.production` next, then run `./scripts/production-compose.sh config --quiet` before building the web image. Missing JSON retains Viewer-only behavior. Nonblank JSON must contain exactly Engineer and Manager or the frontend fails closed and displays no demo credentials. Complete configuration shows Viewer, Engineer, and Manager on both ordinary `/login` and `/login?demo=viewer`; each button only pre-fills and never logs in automatically. Engineer has no `user_mgmt` permission and Manager has VIEW=1 only, so neither can change other accounts' passwords; both can still modify shared quality data. There is no automatic reset. **Never enter real data or real API keys**. Other production deployments must still rotate demo passwords and keep the optional value empty.

Root `.env` / `.env.production` files belong to Compose; standalone Vite reads `frontend/.env*`. For a standalone public-home development session or build, place the public values in `frontend/.env.local`:

```bash
cat > frontend/.env.local <<'EOF'
VITE_PUBLIC_DEMO_ENABLED=true
VITE_PUBLIC_DEMO_USERNAME=viewer
VITE_PUBLIC_DEMO_PASSWORD=Viewer@2026
VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS=
EOF
npm --prefix frontend run dev
```

You may export them before the Vite command instead. To disable the demo entry, pass `false` plus blank values for **all** credential variables so stale shell values cannot enter the bundle:

```bash
VITE_PUBLIC_DEMO_ENABLED=false \
VITE_PUBLIC_DEMO_USERNAME= \
VITE_PUBLIC_DEMO_PASSWORD= \
VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS= \
  npm --prefix frontend run build
```

### 1.4 First-release sequence

#### A. Prepare the host and infrastructure

1. In the Mac operator repository, pin and synchronize the same `RELEASE_SHA` as described in 1.2, then initialize that release under Oracle `/opt/openqms`.
2. Generate `.env.production` and validate `./scripts/production-compose.sh config --quiet`.
3. Start only `db redis neo4j` and wait for health. Do not start backend/web early.
4. In a dedicated terminal on the Mac operator host, create the Oracle target tunnel on local port `15432`, leaving local PostgreSQL `5432` available for the release test database.

```bash
ssh -N \
  -i "$HOME/.ssh/<private-key-file>" \
  -L 15432:127.0.0.1:5432 \
  -o ExitOnForwardFailure=yes \
  -o ServerAliveInterval=30 \
  ubuntu@100.84.141.70
```

#### B. Target, test, and runtime identity gates

Run the following in the **Mac operator terminal that performed the 1.2 sync and retains `RELEASE_SHA`/`RELEASE_STAGE`**. First `cd "$RELEASE_STAGE"`, so local migration, check, preflight, and target-identity code all come from the immutable archive. The stage requires Python 3.11, Node 20, and npm; it creates a fresh venv from the archive's own `backend/requirements.txt` and runs clean `npm ci` from `frontend/package-lock.json`. It never reuses the original checkout's `.venv`, `node_modules`, untracked files, or subsequently changed source.

`DATABASE_URL` reaches Oracle `qms` through local `15432`. Clear and reject any hostile ambient `TEST_DATABASE_URL`, then construct and export the actual URL for the unique timestamped database on the Mac's local PostgreSQL `5432`. That exact URL plus `TEST_DB`/`PG*` values must reach both the first silent `make check-test-db` and deploy-release's nested `make check`; the flow never falls back to creating or migrating default `qms_test`. Local username/password values are non-production placeholders. Xtrace remains disabled and make is silent, so neither local nor production passwords are printed.

After the Oracle manifest check and wrapper build succeed, use direct `docker image inspect` to read the newly built `openqms-backend:prod` / `openqms-web:prod` non-secret sha256 IDs; do not use Compose `images -q`, which reports images used by created containers. Graph-worker shares the backend tag. Mark the IDs readonly/exported and associate them with this `RELEASE_SHA`. The remote image guard compares current tag IDs, so any rebuild or replacement fails closed before migration.

```bash
cd "$RELEASE_STAGE"
test "$(git -C "$LOCAL_RELEASE_REPO" rev-parse HEAD)" = "$RELEASE_SHA"
ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" "cd /opt/openqms && $REMOTE_RELEASE_VERIFY"
REMOTE_RELEASE_SHA=$(ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" 'cat /opt/openqms/.release-sha')
test "$REMOTE_RELEASE_SHA" = "$RELEASE_SHA"

read -r BACKEND_IMAGE_ID WEB_IMAGE_ID <<< "$(
  ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" \
    bash -s -- "$RELEASE_SHA" "$RELEASE_MANIFEST_SHA" "$RELEASE_GUARD_SHA" <<'REMOTE_BUILD'
set -euo pipefail
release_sha=$1
manifest_sha=$2
guard_sha=$3
cd /opt/openqms
test "$(sha256sum .release-manifest | cut -d " " -f1)" = "$manifest_sha"
test "$(sha256sum scripts/check-release-tree.py | cut -d " " -f1)" = "$guard_sha"
python3 scripts/check-release-tree.py verify --root . --manifest .release-manifest >/dev/null
test "$(cat .release-sha)" = "$release_sha"
./scripts/production-compose.sh build >/dev/null
revision_label='{{ index .Config.Labels "org.opencontainers.image.revision" }}'
backend_id=$(docker image inspect openqms-backend:prod --format '{{.Id}}')
web_id=$(docker image inspect openqms-web:prod --format '{{.Id}}')
backend_revision=$(docker image inspect openqms-backend:prod --format "$revision_label")
web_revision=$(docker image inspect openqms-web:prod --format "$revision_label")
[[ "$backend_id" =~ ^sha256:[0-9a-f]{64}$ ]]
[[ "$web_id" =~ ^sha256:[0-9a-f]{64}$ ]]
test "$backend_revision" = "$release_sha"
test "$web_revision" = "$release_sha"
printf '%s %s\n' "$backend_id" "$web_id"
REMOTE_BUILD
)"
[[ "$BACKEND_IMAGE_ID" =~ ^sha256:[0-9a-f]{64}$ ]]
[[ "$WEB_IMAGE_ID" =~ ^sha256:[0-9a-f]{64}$ ]]
readonly BACKEND_IMAGE_ID WEB_IMAGE_ID
export BACKEND_IMAGE_ID WEB_IMAGE_ID
export REMOTE_IMAGE_VERIFY='revision_label='\''{{ index .Config.Labels "org.opencontainers.image.revision" }}'\'' && test "$(docker image inspect openqms-backend:prod --format "{{.Id}}")" = "'"$BACKEND_IMAGE_ID"'" && test "$(docker image inspect openqms-web:prod --format "{{.Id}}")" = "'"$WEB_IMAGE_ID"'" && test "$(docker image inspect openqms-backend:prod --format "$revision_label")" = "'"$RELEASE_SHA"'" && test "$(docker image inspect openqms-web:prod --format "$revision_label")" = "'"$RELEASE_SHA"'"'

unset TEST_DATABASE_URL
test -z "${TEST_DATABASE_URL+x}"
export OPENQMS_TEST_RESOURCE_FILE='<owner-only-registration-file>'
export PG15_CONTAINER="$("$RELEASE_STAGE/backend/.venv/bin/python" -c 'import json,os; print(json.load(open(os.environ["OPENQMS_TEST_RESOURCE_FILE"]))["container_id"])')"
export LOCAL_TEST_PGUSER='<local-test-user>'
export LOCAL_TEST_PGPASSWORD='<local-test-password>'
export LOCAL_TEST_PGHOST=127.0.0.1
export LOCAL_TEST_PGPORT='<registered-loopback-port>'
export LOCAL_TEST_PASSWORD_ENCODED=$(LOCAL_TEST_PGPASSWORD="$LOCAL_TEST_PGPASSWORD" python3 -c 'import os, urllib.parse; print(urllib.parse.quote(os.environ["LOCAL_TEST_PGPASSWORD"], safe=""))')
export RELEASE_GATE_DB="qms_test"
export TEST_DATABASE_URL="postgresql+asyncpg://${LOCAL_TEST_PGUSER}:${LOCAL_TEST_PASSWORD_ENCODED}@${LOCAL_TEST_PGHOST}:${LOCAL_TEST_PGPORT}/${RELEASE_GATE_DB}"
PGUSER="$LOCAL_TEST_PGUSER" \
PGPASSWORD="$LOCAL_TEST_PGPASSWORD" \
PGHOST="$LOCAL_TEST_PGHOST" \
PGPORT="$LOCAL_TEST_PGPORT" \
TEST_DB="$RELEASE_GATE_DB" \
TEST_DATABASE_URL="$TEST_DATABASE_URL" \
  make --silent check-test-db TEST_DB="$RELEASE_GATE_DB"
export DATABASE_URL='postgresql+asyncpg://qms:<url-encoded-production-password>@127.0.0.1:15432/qms'
export ORACLE_APP_DIR=/opt/openqms
```

The runtime identity checker uses SSH to execute `./scripts/production-compose.sh exec -T db ...` on Oracle and compares PostgreSQL system identifier, database name, and OID. This mandatory `TARGET_IDENTITY_CMD` runs before migration and has no bypass.


Release test database ownership: provision a dedicated pgvector/pgvector:pg15 Docker container with a random `openqms.owner` label and a loopback-only published port. Before executing this block, prepare a mode 0600 JSON registration with `container`, full `container_id`, `owner_nonce` matching that label, `image`, `host`, `port`, `test_database` set to `qms_test` matching RELEASE_GATE_DB, and `application_database` set to `postgres`. Set OPENQMS_TEST_RESOURCE_FILE to that file and LOCAL_TEST_PG* to that exact container. Do not register a business database or another task's container. `make check-test-db` verifies the registration before creating/migrating the test database; it must succeed before `make deploy-release` touches the target. Current full acceptance fixtures require `qms_test`; use that name only inside the dedicated container. Never use a shared qms_test instance. SDK build tooling is pinned in the stage venv and CHECK_CMD explicitly selects that interpreter.

#### C. Serial release and initialization

`deploy-release.sh` runs: distinct-DB guard → target identity → migrate → tenant migrate (when configured) → check → initialize → preflight → rollout. Any failure stops the sequence.

On first deployment, `INITIALIZE_CMD` seeds data. The release script runs initialization before preflight. `--no-print-credentials` only controls output. The backend mode controls account policy. Omit `INITIALIZE_CMD` on later releases once data is initialized. `deploy-release.sh` evaluates command strings on the Mac operator host, so initializer and rollout must explicitly SSH to Oracle, change to `/opt/openqms`, and invoke the remote wrapper; they must not invoke Compose on the Mac.

Continue inside `RELEASE_STAGE`. `TARGET_IDENTITY_CMD` first revalidates the Oracle manifest/tree/modes, marker, and backend/web image IDs, then runs database identity; image or source drift therefore blocks before migrate. Initializer and rollout repeat every remote gate before invoking the wrapper:

```bash
export CHECK_CMD='PGUSER="$LOCAL_TEST_PGUSER" PGPASSWORD="$LOCAL_TEST_PGPASSWORD" PGHOST="$LOCAL_TEST_PGHOST" PGPORT="$LOCAL_TEST_PGPORT" TEST_DB="$RELEASE_GATE_DB" TEST_DATABASE_URL="$TEST_DATABASE_URL" make --silent -C "$REPO_ROOT" check SDK_PYTHON_BIN="$PYTHON_BIN"'
export TARGET_IDENTITY_CMD='ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" "cd /opt/openqms && $REMOTE_RELEASE_VERIFY && test \"\$(cat .release-sha)\" = \"$RELEASE_SHA\" && $REMOTE_IMAGE_VERIFY" && "$PYTHON_BIN" "$REPO_ROOT/scripts/check-oracle-target-database.py"'
export INITIALIZE_CMD='ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" "cd /opt/openqms && $REMOTE_RELEASE_VERIFY && test \"\$(cat .release-sha)\" = \"$RELEASE_SHA\" && $REMOTE_IMAGE_VERIFY && ./scripts/production-compose.sh run --rm --no-deps backend python -m app.seed --no-print-credentials"'
export ROLLOUT_CMD='ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" "cd /opt/openqms && $REMOTE_RELEASE_VERIFY && test \"\$(cat .release-sha)\" = \"$RELEASE_SHA\" && $REMOTE_IMAGE_VERIFY && ./scripts/production-compose.sh up -d --wait backend graph-worker web"'
test "$(git -C "$LOCAL_RELEASE_REPO" rev-parse HEAD)" = "$RELEASE_SHA"
ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" "cd /opt/openqms && $REMOTE_RELEASE_VERIFY && test \"\$(cat .release-sha)\" = \"$RELEASE_SHA\" && $REMOTE_IMAGE_VERIFY"
TENANT_MODE=single make deploy-release
cleanup_release_stage
trap - EXIT HUP INT TERM QUIT
```

Do not split migrate, check, preflight, and rollout into parallel commands. `deploy-release.sh` derives `REPO_ROOT` from the stage, so default migrate/preflight read archive code; explicit `CHECK_CMD` passes the same `TEST_DATABASE_URL`, `TEST_DB`, and `PG*` values to nested make. The target `DATABASE_URL` is used only for migration/preflight; during check, both `DATABASE_URL` and `TEST_DATABASE_URL` are bound to that unique isolated test database. Rollout receives neither host DSN.

#### D. Private acceptance, shared demo accounts, proxy probe, and public launch

1. Use the Tailscale endpoint to accept `/`, `/login`, admin login, business permissions, and health.
2. Steps 2 and 3 apply only to disposable demos. The public login lists only `viewer`, `engineer`, and `manager`. Keep `admin` and `groupadmin` private because both use the admin role and can change other account passwords; never include them in `VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS`. Engineer has no user-management permission and Manager has view-only access, but both can still modify shared quality records. There is no automatic reset; never enter real data or real API keys.
3. On the **Oracle host**, run the proxy/rate-limit probe with the public Viewer password and explicitly target the Tailnet `http://100.84.141.70` site. The script itself uses the fixed production wrapper and checks independent-client quotas plus forged `X-Forwarded-For` behavior. Do not probe the public hostname with default HTTP before certificate issuance: Caddy's 308 HTTPS redirect breaks the expected 401 assertions.
4. Namecheap BasicDNS has a `qms` A record pointing to `150.230.197.45`; Caddy obtains and terminates HTTPS directly, without a Cloudflare proxy.
5. Accept `https://qms.smartindustry.world/`, `/login`, API health, and permissions over the public path. If the proxy probe is rerun against the public hostname, set `SITE_SCHEME=https` explicitly.
6. The owner chose to retain public SSH 22 for now. If closing it later, first verify HTTPS and private Tailscale SSH, then separately authorize the OCI ingress change; keep host sshd running.

Run this block in the Oracle `/opt/openqms` shell:

```bash
COMPOSE_FILE=/opt/openqms/docker-compose.prod.yml \
SITE_HOST=100.84.141.70 \
SITE_SCHEME=http \
LOGIN_PASSWORD=Viewer@2026 \
  ./scripts/check-proxy-rate-limit.sh
./scripts/production-compose.sh ps
./scripts/production-compose.sh logs --tail=200 backend web
./scripts/production-compose.sh restart backend
```

### 1.5 Routine operations

Run these commands in the Oracle `/opt/openqms` shell:

```bash
./scripts/production-compose.sh ps
./scripts/production-compose.sh logs --tail=200 backend graph-worker web
./scripts/production-compose.sh logs -f backend
./scripts/production-compose.sh restart backend
./scripts/production-compose.sh exec -T backend python -m app.seed --help
```

Every production `exec` example also goes through the wrapper. Do not `source` `.env.production` into an interactive shell.

### 1.6 PostgreSQL backups

`backup-postgres.sh` defaults to:

- `OPENQMS_DIR=/opt/openqms`
- `BACKUP_DIR=/opt/openqms/backups/postgres`
- `RETENTION_DAYS=7`

It invokes `$OPENQMS_DIR/scripts/production-compose.sh exec -T db` for `pg_dump -Fc`, writes a private same-directory partial, rejects zero bytes, and validates with container-local `pg_restore --list` before atomic publication. Retention runs only after publication and removes only regular `*.dump` files older than the configured period; symlinks, partials, and unrelated files remain untouched.

On the **Oracle host in the `/opt/openqms` shell**, install the persistent daily timer (03:17 with randomized delay):

```bash
sudo install -m 0644 deploy/openqms-backup.service /etc/systemd/system/openqms-backup.service
sudo install -m 0644 deploy/openqms-backup.timer /etc/systemd/system/openqms-backup.timer
sudo systemctl daemon-reload
sudo systemctl enable --now openqms-backup.timer
sudo systemctl list-timers openqms-backup.timer
```

Run and validate a backup manually:

```bash
sudo -u ubuntu OPENQMS_DIR=/opt/openqms \
  BACKUP_DIR=/opt/openqms/backups/postgres \
  RETENTION_DAYS=7 \
  /opt/openqms/scripts/backup-postgres.sh
sudo systemctl status openqms-backup.service
sudo -u ubuntu find /opt/openqms/backups/postgres -maxdepth 1 -type f -name '*.dump' -ls
latest=$(find /opt/openqms/backups/postgres -maxdepth 1 -type f -name '*.dump' | sort | tail -1)
test -n "$latest"
./scripts/production-compose.sh exec -T db pg_restore --list < "$latest" >/dev/null
```

The dump covers PostgreSQL only—not Neo4j, Caddy volumes, `.env.production`, or external AI configuration. Copy dumps to controlled off-host storage and verify retention there. Never log a DSN or password.

### 1.7 Restore rehearsal and rollback

Stop writes and preserve the current state before restore. Restore with `pg_restore` into a **new empty database** first, then validate schema, data, and application behavior before planning a cutover. Never overwrite the live production database as the first restore step. A custom-format dump is not a full-host snapshot; plan separately for Neo4j rebuild time.

For application rollback, check out the validated release in the **Mac repository** and use the same controlled rsync procedure as Task 14 to synchronize source to `/opt/openqms`. Then rebuild application services on the **Oracle host**:

```bash
# Mac repository: select the release and complete the controlled source sync
git checkout '<previous-release-tag>'

# Oracle host /opt/openqms: rebuild after sync and leave services running
./scripts/production-compose.sh config --quiet
./scripts/production-compose.sh up -d --build backend graph-worker web
./scripts/production-compose.sh ps
```

Named volumes must remain intact. Database migrations may be irreversible. If old code is incompatible with the new schema, roll forward or use a validated backup plus a migration-specific restore plan; volume deletion is never a rollback strategy.

---

### 1.5 PR previews and automated production deployment

See [automation setup](../oracle-automation.md), [trusted controller bootstrap](../oracle-production-setup.md), and [preview isolation](../oracle-preview-setup.md). The interactive release wrapper remains the manual entry point. Automation uses a root-installed controller with the same environment, source, image and database guards, and calls the serial `make deploy-release` sequence. Full checks run in credential-free CI; the privileged check phase revalidates exact-SHA successful receipts. Backend ordinary skips remain reported as skipped; browser gates require zero skips.

Both automation switches start disabled. Server bootstrap, separate role-restricted SSH keys, GitHub Environments and a verified lifecycle rehearsal are required before enabling them. Production remains `qms.smartindustry.world`; previews use `pr-<number>.preview.openqms.smartindustry.world`.

## 2. Local Development Environment

The following commands are development-only and are not production instructions.

### 2.1 Prerequisites

| Dependency | Version |
|------------|---------|
| Python | 3.11+ |
| Node.js | 18+ |
| PostgreSQL | 15+ |
| Redis (optional for short-term memory tests) | 7+ |

### 2.2 Docker development stack

```bash
export DEMO_ACCOUNT_MODE=public  # isolated demo only
python3 scripts/init-dev-env.py  # fresh checkout only
docker compose up -d db neo4j
docker compose run --rm backend alembic upgrade head
docker compose up -d
docker compose exec backend python -m app.seed
docker compose ps
```

Run the initializer from the repository root on first setup. It creates four random values and refuses to overwrite an existing `.env`. Keep the file private. Published ports bind to `127.0.0.1` only.

For upgrades, back up the database and configuration. Run the initializer in an empty directory and privately merge the four `OPENQMS_DEV_*` keys into the root `.env`. Existing PostgreSQL and Neo4j volumes keep their passwords. Rotate them in the databases first or temporarily supply their existing values. Use random hex values for URL compatibility. Preserve the existing signing key until any data encrypted with it can be migrated. Update host-side connections, Redis password and application key if running Python separately.

Development and E2E skip Redis by default. Start it with `docker compose up -d --wait redis` when needed. Stop the development stack with `docker compose down`. After opting in or upgrading from an older stack, use `docker compose --profile redis down` to include the Redis container and keep named volumes. For a development reset, identify named volumes and use an explicit, auditable removal. Do not copy production rollback procedures into development or development reset procedures into production.

### 2.3 Local backend

```bash
cd backend
pip install -r requirements.txt
export DEMO_ACCOUNT_MODE=public  # isolated demo only
alembic upgrade head
python -m app.seed
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

Local DSNs use `localhost`; container DSNs use service name `db`. Tests require a separate `TEST_DATABASE_URL`; prefer `make check` for the complete check set.

### 2.4 Local frontend

```bash
cd frontend
npm install
npm run dev
npm run build
```

Vite defaults to `http://localhost:5173` and proxies `/api` to `localhost:8000`. See 1.3 for the public-demo build-variable file boundary.

---

## 3. Database migration convention

Alembic migrations are hand-written. In development:

```bash
cd backend
alembic current
alembic history
alembic upgrade head
```

In production, never run migration separately from the identity gate and serial `make deploy-release` flow in 1.4.

---

## 4. Troubleshooting

### 4.1 Database connection failure

- Inside containers, verify host `db`; on the operator host, verify `127.0.0.1` and the tunnel port.
- Inspect production state with `./scripts/production-compose.sh ps db` and logs with `./scripts/production-compose.sh logs db`.
- Do not paste a complete DSN into an incident report.

### 4.2 HTTPS or source-IP behavior

- Verify Namecheap BasicDNS `qms` A resolves to the Oracle public IP and the Caddy certificate is valid.
- Verify Caddy remains `172.30.0.10` and backend trusts only that address.
- Rerun `check-proxy-rate-limit.sh` after any network change.

### 4.3 AI recommendation unavailable

Install the trusted controller with the [model relay](../../deploy/model-relay.py). Provision separate root-owned files at `/etc/openqms/model-relay/production/openai.key` and `/etc/openqms/model-relay/preview/openai.key` from the respective secret stores. Use mode 0700 on each dedicated directory and 0400 or 0600 on the regular file. Only the relay gets the read-only directory. Keep all eight legacy LLM and embedding fields blank in the production environment file. The templates enforce relay-only mode. Database credentials and provider addresses are ignored. Provision the relay and rotate old provider keys before removing old database credentials with the offline single-tenant command `python -m app.cli.migrate_ai_credentials clear`. Protect historical backups separately.

Self-managed single-tenant installations can supply a dedicated Fernet key as `AI_CONFIG_ENCRYPTION_KEY` through their secret manager. Stop writers and run `python -m app.cli.migrate_ai_credentials encrypt` with that key before restarting. Legacy plaintext and invalid ciphertext cannot be used at runtime. Keep the encryption key separate from application signing keys and database backups. Never enter a provider key in the demo UI.

The backend receives a private relay token. Each relay allows 20 attempts per rolling minute for Terra chat and small embeddings. Set separate provider budgets for shared accounts. R6 has its own lease and spending limits. Inside the relay, check `http://127.0.0.1:18564/healthz` for process health and `/readyz` for credential file checks. Missing or unsafe credentials cause model requests to return 503. Verify provider access separately with synthetic inputs.

### 4.4 Timer did not run

Check `systemctl list-timers openqms-backup.timer` and `systemctl status openqms-backup.service`. If the manual script also fails, verify `/opt/openqms/.env.production` is readable and the wrapper validates it; do not bypass validation with a direct Compose command.
