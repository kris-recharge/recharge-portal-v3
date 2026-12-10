"""Central configuration — reads from environment / .env file."""

import logging
import os
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

_log = logging.getLogger("rca.config")

# ── Timezone ──────────────────────────────────────────────────────────────────
AK_TZ = ZoneInfo("America/Anchorage")
UTC   = ZoneInfo("UTC")

# ── Supabase ──────────────────────────────────────────────────────────────────
SUPABASE_URL = os.environ["SUPABASE_URL"]
DATABASE_URL = os.environ["DATABASE_URL"]

# Supabase API keys. Supabase is retiring the legacy JWT keys (anon /
# service_role) in early 2027 in favour of:
#   SUPABASE_SECRET_KEY       sb_secret_...       server only, never in the browser
#   SUPABASE_PUBLISHABLE_KEY  sb_publishable_...  safe for the browser bundle
# The new secret key is NOT a JWT: send it in the `apikey` header only, never as
# `Authorization: Bearer`.
#
# Until the legacy keys are switched off, a missing new key falls back to the
# old variable so a deploy whose .env has not been updated yet keeps working.
# Remove the fallbacks (and the old .env lines) when the legacy keys are disabled.
SUPABASE_SECRET_KEY = os.getenv("SUPABASE_SECRET_KEY", "").strip()
if not SUPABASE_SECRET_KEY:
    SUPABASE_SECRET_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"].strip()
    _log.warning(
        "SUPABASE_SECRET_KEY not set — falling back to the legacy "
        "SUPABASE_SERVICE_ROLE_KEY. Add the sb_secret_... key to .env before "
        "Supabase disables legacy keys."
    )

SUPABASE_PUBLISHABLE_KEY = (
    os.getenv("SUPABASE_PUBLISHABLE_KEY", "").strip()
    or os.getenv("SUPABASE_ANON_KEY", "").strip()
)

# ── Email ─────────────────────────────────────────────────────────────────────
SMTP_HOST        = os.getenv("SMTP_HOST", "smtp.office365.com")
SMTP_PORT        = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER        = os.environ["SMTP_USER"]
SMTP_PASSWORD    = os.environ["SMTP_PASSWORD"]
ALERT_EMAIL_TO   = os.getenv("ALERT_EMAIL_TO", "info@rechargealaska.net")
ALERT_EMAIL_FROM = os.getenv("ALERT_EMAIL_FROM", "info@rechargealaska.net")

# ── Web Push (VAPID) ──────────────────────────────────────────────────────────
# Generated once with `python -m app.push --generate-keys`. The public key is
# handed to the browser at subscribe time; the private key signs the VAPID JWT
# that Apple/Google push services validate. VAPID_SUBJECT must be a mailto: or
# https: URL identifying the sender — Apple rejects pushes without it.
#
# Absent keys are not an error: push simply stays disabled and alerts keep going
# out by email, so a VPS that hasn't had the keys added yet degrades quietly
# instead of breaking the alert thread.
VAPID_PUBLIC_KEY  = os.getenv("VAPID_PUBLIC_KEY", "").strip()
VAPID_PRIVATE_KEY = os.getenv("VAPID_PRIVATE_KEY", "").strip()
VAPID_SUBJECT     = os.getenv("VAPID_SUBJECT", "mailto:info@rechargealaska.net").strip()
PUSH_ENABLED      = bool(VAPID_PUBLIC_KEY and VAPID_PRIVATE_KEY)

if not PUSH_ENABLED:
    # WARNING, not INFO, on purpose: this module is imported before main.py gets
    # to logging.basicConfig(), and Python's fallback handler drops anything
    # below WARNING emitted that early. As INFO this notice was silently
    # swallowed, which made "is push configured?" impossible to answer from the
    # container logs.
    _log.warning(
        "Web Push disabled — VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY not set. "
        "Alerts will be delivered by email only. Generate keys with: "
        "python -m app.push --generate-keys"
    )
else:
    _log.warning("Web Push enabled (VAPID key %s…).", VAPID_PUBLIC_KEY[:12])

# ── Deadline alerts ───────────────────────────────────────────────────────────
# Public URL of the dashboard, for "Open in dashboard" links in alert emails.
PORTAL_URL = os.getenv("PORTAL_URL", "https://www.rechargealaska.net/app").strip().rstrip("/")

# ── App ───────────────────────────────────────────────────────────────────────
APP_MODE        = os.getenv("APP_MODE", "web").lower()
# APP_ENV defaults to "production" so the safe behaviour (real auth) is the
# default whenever the variable is absent or misconfigured.
APP_ENV         = os.getenv("APP_ENV", "production").lower()
SECRET_KEY      = os.getenv("SECRET_KEY", "dev-secret-change-me")
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "http://localhost:5173").split(",")]

# DEV_BYPASS_AUTH disables Supabase auth and treats EVERY request as the admin
# user (allowed_evse_ids=None → sees all EVSEs). It is a local-development-only
# escape hatch and must NEVER be active in production, where it silently defeats
# per-user EVSE filtering. As defense in depth it is honoured ONLY when
# APP_ENV=development — so a stray DEV_BYPASS_AUTH=true (e.g. a dev .env shipped
# or baked into an image) cannot disable tenant isolation on a production server.
_dev_bypass_requested = os.getenv("DEV_BYPASS_AUTH", "false").lower() in ("1", "true", "yes")
DEV_BYPASS_AUTH = _dev_bypass_requested and APP_ENV == "development"

if _dev_bypass_requested and not DEV_BYPASS_AUTH:
    _log.warning(
        "DEV_BYPASS_AUTH=true was requested but IGNORED because APP_ENV=%r "
        "(bypass is honoured only when APP_ENV=development). Real auth is enforced.",
        APP_ENV,
    )
if DEV_BYPASS_AUTH:
    _log.warning(
        "DEV_BYPASS_AUTH is ACTIVE — Supabase auth is disabled and every request "
        "is treated as admin. This must only ever happen in local development."
    )
