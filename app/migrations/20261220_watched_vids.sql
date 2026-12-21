-- Watched VIDs: alert every time a chosen vehicle ID sends an OCPP Authorize.
--
-- Two VIDs to start with:
--   70697ee23d04  Rivian R2 first seen at Glennallen 2026-12-19. Does an R2
--                 keep one unique VID, or do other R2s show up on it?
--   ac965b5be769  Kris's Lucid. The same VID is used by other Lucids; count
--                 them and tie each to the account that started the session.
--
-- No trigger on ocpp_events. The alert thread (app/alerts.py,
-- _check_watched_vids) scans the last few hours of Authorize messages every
-- minute and inserts the matches here. Authorize runs about 30 a day, so that
-- costs nothing, it cannot slow or break ingestion, and it catches up by
-- itself after a Dashboard restart. Alerts go out on that same minute tick, so
-- a trigger would not have made them any faster.
--
-- Access model: same as every other portal table. FastAPI connects as postgres
-- and bypasses RLS; RLS is ON with NO policies and anon/authenticated get no
-- grants, so the Data API returns nothing from these tables.
--
-- Apply BEFORE deploying the alerter that reads it. Safe to run more than once.

-- ── Watch list ────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.watched_vids (
    vid         text PRIMARY KEY
                CHECK (vid ~ '^[0-9a-f]+$'),   -- lower case, no 'VID:', no colons
    label       text NOT NULL,
    purpose     text,
    enabled     boolean NOT NULL DEFAULT true,
    created_at  timestamptz NOT NULL DEFAULT now()
);

INSERT INTO public.watched_vids (vid, label, purpose) VALUES
    ('70697ee23d04', 'Rivian R2 (Glennallen 2026-12-19)',
     'Confirm R2 VIDs are unique / non-repeating'),
    ('ac965b5be769', 'Kris Lucid (shared VID)',
     'Count other vehicles on this VID; tie them to users')
ON CONFLICT (vid) DO NOTHING;

-- ── Names for account tokens ──────────────────────────────────────────────────
-- An alert shows the token that started the session (app account, card hash,
-- RFID UID). A token listed here is shown with its name, e.g. "(Kris)".
CREATE TABLE IF NOT EXISTS public.known_id_tags (
    id_tag      text PRIMARY KEY,
    label       text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

INSERT INTO public.known_id_tags (id_tag, label) VALUES
    ('34GHJNQENSNK7767T65P', 'Kris')
ON CONFLICT (id_tag) DO NOTHING;

-- ── Hit log: one row per Authorize that matches a watched VID ─────────────────
CREATE TABLE IF NOT EXISTS public.watched_vid_hits (
    id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    vid                  text NOT NULL REFERENCES public.watched_vids(vid),
    ocpp_event_id        bigint NOT NULL UNIQUE,   -- the Authorize row in ocpp_events
    asset_id             text NOT NULL,
    authorize_at         timestamptz NOT NULL,     -- ocpp_events.received_at (Authorize carries no timestamp)

    -- The session the Authorize led to: the StartTransaction on the same
    -- charger within 10 minutes. Authorize names no connector, so connector
    -- and account come from here.
    start_received_at    timestamptz,
    start_ts             timestamptz,              -- charger clock (StartTransaction.timestamp)
    connector_id         integer,
    id_tag_effective     text,                     -- token that actually started it
    auth_method          text,                     -- App / AutoCharge / CC / RFID
    link_confidence      text CHECK (link_confidence IN ('vid', 'next_start')),
    link_checked_at      timestamptz,              -- linked, or 10 minutes passed with no start

    -- Battery fingerprint, filled once the session has ended.
    transaction_id       bigint,
    session_end_at       timestamptz,
    soc_start            numeric,
    soc_end              numeric,
    kwh                  numeric,
    kwh_per_100pct       numeric,
    vmax                 integer,
    enriched_at          timestamptz,

    notified_at          timestamptz,              -- first alert sent (or skipped)
    summary_notified_at  timestamptz,              -- session summary sent (or skipped)
    created_at           timestamptz NOT NULL DEFAULT now()
);

-- Added the same day, after the first version was applied: whether the first
-- alert actually went out. A retry of the same visit stays quiet when it did.
ALTER TABLE public.watched_vid_hits
    ADD COLUMN IF NOT EXISTS alert_sent boolean NOT NULL DEFAULT false;

CREATE INDEX IF NOT EXISTS watched_vid_hits_open
    ON public.watched_vid_hits (authorize_at)
    WHERE enriched_at IS NULL OR notified_at IS NULL OR summary_notified_at IS NULL;
CREATE INDEX IF NOT EXISTS watched_vid_hits_vid_time
    ON public.watched_vid_hits (vid, authorize_at DESC);

-- ── Lock down ─────────────────────────────────────────────────────────────────
ALTER TABLE public.watched_vids     ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.known_id_tags    ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.watched_vid_hits ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.watched_vids, public.known_id_tags, public.watched_vid_hits
    FROM anon, authenticated;

-- ── Backfill the history ──────────────────────────────────────────────────────
-- Both alert columns are set so the history sends nothing. The alert thread
-- still links and fingerprints these rows on its first run, so the log starts
-- complete. ABB and Alpitronic send the VID in upper case.
INSERT INTO public.watched_vid_hits
       (vid, ocpp_event_id, asset_id, authorize_at, notified_at, summary_notified_at)
SELECT w.vid, e.id, e.asset_id, e.received_at, now(), now()
FROM public.ocpp_events e
JOIN public.watched_vids w
  ON w.vid = replace(regexp_replace(lower(e.action_payload->>'idTag'), '^vid:', ''), ':', '')
WHERE e.action = 'Authorize'
  AND e.message_type = 'CALL'
  AND e.asset_id IS NOT NULL
ON CONFLICT (ocpp_event_id) DO NOTHING;
