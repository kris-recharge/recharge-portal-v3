-- One-time: attach the KPB sales tax report to every instance of the
-- "KPB sales tax return (quarterly)" series (app/seeds/20261121_recurring_deadlines.sql),
-- past and future: completing one carries report_kind to the next.
-- Run AFTER app/migrations/20261206_deadline_report_kind_kpb.sql. Safe to re-run.

UPDATE public.admin_deadlines
   SET report_kind = 'kpb_sales_tax', updated_at = now()
 WHERE series_id IN (SELECT series_id FROM public.admin_deadlines
                      WHERE title = 'KPB sales tax return (quarterly)')
   AND report_kind IS DISTINCT FROM 'kpb_sales_tax';
