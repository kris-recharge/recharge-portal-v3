-- Alert state: one row per outage, so each outage alerts once and recovers once.
--
-- Before this, offline and fault alerts were de-duplicated in memory inside the
-- alert thread. Every redeploy forgot what had already been sent, and an alert
-- had no "recovered" half. The alerter (app/alerts.py) now:
--   * opens a row when a condition starts  → sends one alert
--   * after 4 h still open                 → sends one reminder (reminder_sent)
--   * condition clears                     → sets resolved_at, sends "recovered"
-- Each step is claimed with a conditional INSERT/UPDATE ... RETURNING, so a step
-- that has already happened is never notified twice, even across restarts.
--
-- charger_id is NULL for network-wide rows (feed_down, refresh_stalled). That is
-- why the spec's (charger_id, alert_type, opened_at) primary key was not used:
-- primary-key columns cannot be NULL. A surrogate id is the key instead, and the
-- partial unique index (NULLS NOT DISTINCT, Postgres 15+) allows at most one OPEN
-- row per charger and alert type, the network-wide ones included.
--
-- Access model: same as every other portal table. FastAPI connects as postgres
-- and bypasses RLS; RLS is ON with NO policies and anon/authenticated get no
-- grants, so the Data API returns nothing from it.
--
-- Apply BEFORE deploying the alerter that reads it. Safe to run more than once.

CREATE TABLE IF NOT EXISTS public.alert_state (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    charger_id       uuid REFERENCES public.chargers(id) ON DELETE CASCADE,
    alert_type       text NOT NULL CHECK (alert_type IN
                       ('offline_idle', 'offline_mid_session', 'fault',
                        'feed_down', 'refresh_stalled')),
    opened_at        timestamptz NOT NULL DEFAULT now(),
    last_notified_at timestamptz NOT NULL DEFAULT now(),
    reminder_sent    boolean     NOT NULL DEFAULT false,
    resolved_at      timestamptz,
    detail           jsonb       NOT NULL DEFAULT '{}'::jsonb,
    CHECK ((charger_id IS NULL) = (alert_type IN ('feed_down', 'refresh_stalled')))
);

CREATE UNIQUE INDEX IF NOT EXISTS alert_state_one_open
    ON public.alert_state (charger_id, alert_type) NULLS NOT DISTINCT
    WHERE resolved_at IS NULL;

CREATE INDEX IF NOT EXISTS alert_state_opened_at ON public.alert_state (opened_at);

ALTER TABLE public.alert_state ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.alert_state FROM anon, authenticated;
