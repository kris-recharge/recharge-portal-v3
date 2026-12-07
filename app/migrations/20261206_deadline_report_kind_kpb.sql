-- Admin Deadlines: a second report kind, 'kpb_sales_tax'.
--
-- The KPB quarterly sales tax return's card gets a Download report button: the
-- quarter's charging sessions and revenue at every KPB site (Three Bears Cooper
-- Landing; Moose Pass once it's registered). See app/kpb_sales_tax.py.
--
-- Widens the CHECK from 20261206_deadline_report_kind.sql; nothing else
-- changes. Safe to run more than once. Apply BEFORE deploying the code that
-- uses it, then run app/seeds/20261206_kpb_sales_tax_report.sql.

ALTER TABLE public.admin_deadlines
    DROP CONSTRAINT IF EXISTS admin_deadlines_report_kind_check;
ALTER TABLE public.admin_deadlines
    ADD CONSTRAINT admin_deadlines_report_kind_check
        CHECK (report_kind IS NULL OR report_kind IN ('alyeska_passthrough', 'kpb_sales_tax'));
