-- Admin Deadlines: a deadline can carry a generated report.
--
-- report_kind names a report the API can build for the deadline's period, shown
-- as Report / Email buttons on its card. The first is 'alyeska_passthrough':
-- the month's charging sessions at Alyeska Tire Palmer with OCPP and Stripe
-- fees and the net that ReCharge pays Alyeska Tire by Wells Fargo check
-- (app/passthrough.py). Recurring instances carry it forward.
--
-- Additive only: existing rows get NULL (no report). The table keeps RLS on with
-- no policies and no anon/authenticated grants (20261120_admin_deadlines.sql);
-- the new column inherits that. Safe to run more than once.
--
-- Apply BEFORE deploying the code that reads this column.

ALTER TABLE public.admin_deadlines
    ADD COLUMN IF NOT EXISTS report_kind text
        CHECK (report_kind IS NULL OR report_kind IN ('alyeska_passthrough'));
