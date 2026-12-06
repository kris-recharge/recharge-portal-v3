-- One-time seed: the Alyeska Tire passthrough, monthly, for Admin → Deadlines.
-- Run once in the Supabase SQL Editor AFTER
-- app/migrations/20261206_deadline_report_kind.sql. Safe to re-run: skipped if a
-- live one with the same title already exists.
--
-- Drivers pay ReCharge for charging at Alyeska Tire Palmer (AT Charger #1);
-- ReCharge passes the month's revenue, less OCPP (5%) and Stripe (3.5%) fees,
-- to Alyeska Tire by Wells Fargo bank check. Due the end of the month plus 7
-- calendar days, which is always the 7th of the next month (Nov 30 + 7 = Dec 7,
-- Feb 28 + 7 = Mar 7), so it's a monthly series anchored on the 7th, with no
-- weekend/holiday roll and no mail-time lead (the month's total isn't known
-- until it ends, so the 7th is the send date).
--
-- First instance: Mon Dec 7 2026, for November's usage. If November is already
-- paid, Mark done and January's appears. The amount starts blank: the card's
-- report panel shows the month's net and fills it in with one click.

INSERT INTO public.admin_deadlines
    (title, category, vendor, amount, due_date, notes, recurrence, alert_offsets,
     lead_business_days, anchor_day, roll_to_business_day, report_kind, source, created_by)
SELECT 'Alyeska Tire passthrough', 'payable', 'Alyeska Tire', NULL, DATE '2026-12-07',
       'Last month''s charging revenue at Alyeska Tire Palmer, less OCPP (5%) and Stripe (3.5%) '
       || 'fees. Pay the net by Wells Fargo bank check.' || chr(10)
       || 'Email the report to: Accounting <accounting@alyeskatire.com>, '
       || 'Bethany Wortham <bethany@alyeskatire.com>',
       'monthly', '{7,3,1,0}'::int[], 0, 7, false, 'alyeska_passthrough', 'manual',
       'kris.hall@rechargealaska.net'
WHERE NOT EXISTS (
    SELECT 1 FROM public.admin_deadlines d
    WHERE d.title = 'Alyeska Tire passthrough' AND d.status <> 'cancelled'
);
