# ReCharge Alaska Portal v3 — VPS Deployment Runbook

## Prerequisites (one-time)
- Hostinger VPS: Ubuntu 24.04, Docker + Docker Compose installed
- Caddy running as reverse proxy (managing v2 already)
- `rca_net` Docker network already exists (created by v2 stack)
- DNS: `www.rechargealaska.net` → VPS IP (verify before deploying)

---

## 1. SSH into VPS
```bash
ssh user@<VPS_IP>
```

---

## 2. Clone the repo
```bash
cd /opt
git clone https://github.com/kris-recharge/recharge-portal-v3.git
cd recharge-portal-v3
```

---

## 3. Create the .env file (backend secrets)
```bash
cp .env.example .env
nano .env
```

Fill in:
```
SUPABASE_URL=https://tgnolprmusnapfuydubt.supabase.co
SUPABASE_ANON_KEY=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...
SUPABASE_SERVICE_ROLE_KEY=<GET FROM SUPABASE DASHBOARD → Settings → API>
DATABASE_URL=postgresql://postgres.<ref>:<password>@aws-1-us-east-2.pooler.supabase.com:5432/postgres
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USER=rechargealaska@gmail.com
SMTP_PASSWORD=<Gmail app password>
ALERT_EMAIL_TO=kris.hall@rechargealaska.net
ALERT_EMAIL_FROM=rechargealaska@gmail.com
APP_MODE=web
APP_ENV=production
SECRET_KEY=<run: openssl rand -hex 32>
ALLOWED_ORIGINS=https://www.rechargealaska.net
# DEV_BYPASS_AUTH must NOT be set (defaults false = real auth enabled).
# As defense in depth, the bypass is ALSO ignored unless APP_ENV=development,
# so keep APP_ENV=production here. The image no longer bakes in a .env
# (Dockerfile.app), so this runtime .env is the single source of config.
```

> **Why this matters:** if `DEV_BYPASS_AUTH=true` ever reaches the API in
> production, Supabase auth is disabled and every user is treated as admin with
> access to all EVSEs — per-user `portal_users.allowed_evse_ids` filtering stops
> working entirely. `APP_ENV=production` is the guardrail that prevents this.

---

## 4. Build and start the containers
```bash
docker compose build \
  --build-arg VITE_SUPABASE_URL=https://tgnolprmusnapfuydubt.supabase.co \
  --build-arg VITE_SUPABASE_ANON_KEY=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9... \
  --build-arg VITE_API_BASE=

docker compose up -d
docker compose ps   # confirm both containers are "running"
docker compose logs --tail=30 rca_api_v3   # confirm API started cleanly
```

---

## 5. Copy built frontend to where Caddy can serve it
```bash
# The web container writes dist → the named volume rca_web_v3_dist.
# Create a symlink or copy to where Caddy expects it:
docker run --rm \
  -v rca_web_v3_dist:/src \
  -v /srv/app:/dst \
  alpine cp -r /src/. /dst/
```

> Or, simpler: mount the volume directly in Caddy's Docker container if
> Caddy is also running in Docker.  Adjust to match your existing v2 setup.

---

## 6. Update the VPS Caddyfile
Merge the v3 block from `Caddyfile` (in this repo) into `/etc/caddy/Caddyfile`
(or wherever Caddy reads its config on your VPS):

```
www.rechargealaska.net {
    handle /api/* {
        reverse_proxy rca_api_v3:8000 {
            header_up Host {host}
            flush_interval -1
        }
    }

    handle /app* {
        root * /srv/app
        try_files {path} /index.html
        file_server
    }

    handle / {
        redir /app permanent
    }
}
```

Then reload Caddy:
```bash
caddy reload --config /etc/caddy/Caddyfile
# or if Caddy is in Docker:
docker exec caddy caddy reload --config /etc/caddy/Caddyfile
```

---

## 6b. Enable Web Push (v3.4, one-time)

Push notifications replace the alert emails on phones/tablets. They need a VAPID
keypair, which is generated once and then never changed.

```bash
docker exec rca_api_v3 python -m app.push --generate-keys
```

Paste the three printed lines into `/opt/recharge-portal-v3/.env`, then restart:

```bash
docker compose up -d rca_api_v3
docker compose logs --tail=20 rca_api_v3   # must NOT say "Web Push disabled"
```

> **Do not regenerate the keys later.** Every registered device is bound to the
> public key it subscribed with; new keys silently break every existing
> subscription and each user has to re-enable notifications by hand.

The Caddyfile block in step 6 also gained a `Content-Type` header for
`/app/manifest.webmanifest` and a `no-cache` header for `/app/sw.js`. Both are
required — without the manifest MIME type iOS will not treat the site as
installable, and a cached service worker keeps stale push handling alive after a
redeploy.

### On each device (per user, per device)
1. Open https://www.rechargealaska.net/app in Safari.
2. Share → **Add to Home Screen**. (If the icon already existed, delete it and
   re-add — iOS caches the web app config at install time and will not pick up
   the new manifest otherwise.)
3. Open the app from the Home Screen icon, go to **Alerts**.
4. Tap **Enable Notifications**, accept the iOS prompt, then tap **Test**.
5. In **Alert Subscriptions**, switch the alert types you want from Email to Push.

---

## 7. Smoke test
- Visit https://www.rechargealaska.net/app — should show login
- Log in as kris.hall@rechargealaska.net — all tabs visible including Admin
- Log in as another portal user — Admin tab hidden
- Trigger a test alert (or check fired_alerts table has recent rows)
- Alerts tab → **Test** button delivers a notification to the installed PWA
- Confirm a non-admin tenant does NOT see banner toasts for other sites'
  chargers (v3.4 scoped the SSE stream; before that it fanned out to everyone)

---

## 8. Redirect v2 → v3 (when ready)
Add this block to the VPS Caddyfile (keep v2 containers running until confident):
```
dashboard.rechargealaska.net {
    redir https://www.rechargealaska.net/app{uri} 301
}
```
Reload Caddy. Users hitting the old URL are silently redirected.

---

## 9. Decommission v2 (final step — no rush)
```bash
cd /opt/rca-v2   # wherever v2 docker-compose lives
docker compose down
```
Leave the Caddyfile redirect block in place permanently (zero cost).

---

## Updating v3 after code changes
```bash
cd /opt/recharge-portal-v3
git pull
docker compose build --build-arg VITE_SUPABASE_URL=... --build-arg VITE_SUPABASE_ANON_KEY=...
docker compose up -d
# Re-copy frontend dist if changed (step 5 above)
```

### Hand-applied migrations (`app/migrations/*.sql`)
Files in `app/migrations/` are NOT run by the API at startup (only `_MIGRATION_SQL`
in `main.py` is). Apply each one once, by hand, after review, and **before**
deploying code that depends on it, e.g. in the Supabase SQL editor, or:
```bash
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f app/migrations/20261120_admin_deadlines.sql
```
`20261120_admin_deadlines.sql` creates the Admin → Deadlines tables. Until it is
applied, the Deadlines section shows "Couldn't load deadlines" (the rest of the
portal is unaffected).

| File | Applied to production |
|---|---|
| `20261120_admin_deadlines.sql` | 2026-11-20 |
| `20261121_deadline_business_day_roll.sql` | 2026-11-20 (with seed `app/seeds/20261121_recurring_deadlines.sql`) |
| `20261206_deadline_report_kind.sql` | 2026-12-06 (with seed `app/seeds/20261206_alyeska_passthrough.sql`) |
| `20261206_deadline_report_kind_kpb.sql` | 2026-12-06 (with seed `app/seeds/20261206_kpb_sales_tax_report.sql`) |

One-off data seeds live in `app/seeds/` (not migrations). Run each once in the
SQL editor after the migrations it needs; they skip rows that already exist.

## Tests
```bash
pip install pytest psycopg[binary]
pytest tests                       # pure date logic only
# Full API tests need a throwaway Postgres (never Supabase):
docker run -d --rm --name rca_test -e POSTGRES_PASSWORD=test -p 55432:5432 postgres:16
TEST_DATABASE_URL=postgresql://postgres:test@localhost:55432/postgres pytest tests
```
