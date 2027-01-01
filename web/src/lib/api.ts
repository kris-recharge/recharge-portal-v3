/**
 * Thin API client — wraps fetch with Supabase Bearer token auth.
 * Gets the current session token from the Supabase client and sends it
 * as Authorization: Bearer so the backend can validate it regardless of
 * whether the browser has a Supabase cookie set.
 */

import { supabase } from './supabase'

const BASE = import.meta.env.VITE_API_BASE ?? ''

async function doFetch<T>(path: string, init: RequestInit | undefined, token: string | null): Promise<Response> {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(init?.headers as Record<string, string> ?? {}),
  }
  if (token) {
    headers['Authorization'] = `Bearer ${token}`
  }
  return fetch(`${BASE}${path}`, {
    credentials: 'include',
    headers,
    ...init,
  })
}

async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  // Get the current session token from Supabase (stored in localStorage)
  const { data: { session } } = await supabase.auth.getSession()

  let res = await doFetch<T>(path, init, session?.access_token ?? null)

  if (res.status === 401) {
    // The access token may simply be stale (it expires hourly). Try a
    // refresh and retry once before treating the session as dead — a
    // transient blip here must not log the user out.
    const { data: refreshed, error } = await supabase.auth.refreshSession()
    if (refreshed?.session?.access_token) {
      res = await doFetch<T>(path, init, refreshed.session.access_token)
    } else if (error?.message?.match(/refresh.*(token|session)|invalid|revoked|not.?found/i)) {
      // Refresh token is definitively invalid — sign out so
      // onAuthStateChange fires and App.tsx shows the LoginScreen.
      await supabase.auth.signOut()
    }
  }

  if (!res.ok) {
    throw new Error(`API error ${res.status}: ${path}`)
  }
  return res.json() as Promise<T>
}

// ── Sessions ──────────────────────────────────────────────────────────────────

export interface ChargingSession {
  status: 'completed' | 'failed_start'
  transaction_id: string
  station_id: string
  evse_name: string
  location: string
  connector_id: number | null
  connector_type: string
  start_dt: string
  end_dt: string | null
  duration_min: number | null
  max_power_kw: number | null
  energy_kwh: number | null
  soc_start: number | null
  soc_end: number | null
  id_tag: string | null
  est_revenue_usd: number | null
  // v3.3: committed CCR amount (replaces the estimate when present) and the
  // card entry mode. Both come from the cross-vendor card_transactions view —
  // Payter and Nayax terminals alike — and the entry mode arrives already
  // normalised to "Contactless" | "Contact" | "Magstripe", ready to render.
  actual_revenue_usd: number | null
  card_entry_mode: string | null
  // v3.3: how the driver authenticated. Null for failed starts (they never
  // authenticated) and for sessions with no StartTransaction on record.
  // v3.5 adds 'RFID' (a driver card — these used to be reported as CC, which
  // put money in the bucket that gets tied out against Payter/Nayax with no
  // settlement behind it) and 'Unknown' (a credential in neither registry).
  auth_method: 'CC' | 'App' | 'AutoCharge' | 'RFID' | 'Unknown' | null
  // v3.5: a card settled for this session AND an app credential was presented
  // in the ten minutes before it started without ever opening a session. Twice
  // in August 2026 that meant the driver was billed by both the card and their
  // LynkWell app account. Needs a human to check against LynkWell.
  double_charge_suspect: boolean
}

export interface SessionsResponse {
  sessions: ChargingSession[]
  total: number
  completed_count?: number
  failed_count?: number
  /** v3.5: rows on this page carrying double_charge_suspect. */
  review_count?: number
  page: number
  page_size: number
  total_energy_kwh: number
  total_revenue_usd: number
  avg_duration_min: number | null
}

export function fetchSessions(params?: {
  page?: number
  page_size?: number
  start_date?: string
  end_date?: string
  station_id?: string[]
}): Promise<SessionsResponse> {
  const qs = new URLSearchParams()
  if (params?.page)       qs.set('page', String(params.page))
  if (params?.page_size)  qs.set('page_size', String(params.page_size))
  if (params?.start_date) qs.set('start_date', params.start_date)
  if (params?.end_date)   qs.set('end_date', params.end_date)
  params?.station_id?.forEach(s => qs.append('station_id', s))
  return apiFetch<SessionsResponse>(`/api/sessions?${qs}`)
}

// ── Status ────────────────────────────────────────────────────────────────────

export interface StatusEvent {
  id: number
  station_id: string
  evse_name: string
  connector_id: number | null
  status: string
  error_code: string | null
  vendor_error_code: string | null
  vendor_error_description: string | null
  received_at: string
  received_at_ak: string
}

export interface StatusHistoryResponse {
  events: StatusEvent[]
  total: number
}

export function fetchStatusHistory(params?: {
  limit?: number
  station_id?: string[]
  include_no_error?: boolean
}): Promise<StatusHistoryResponse> {
  const qs = new URLSearchParams()
  if (params?.limit)            qs.set('limit', String(params.limit))
  if (params?.include_no_error) qs.set('include_no_error', 'true')
  params?.station_id?.forEach(s => qs.append('station_id', s))
  return apiFetch<StatusHistoryResponse>(`/api/status?${qs}`)
}

// ── Connectivity ──────────────────────────────────────────────────────────────

export interface ConnectivityRecord {
  station_id: string
  evse_name: string
  location: string
  last_seen_utc: string | null
  last_seen_ak: string | null
  last_action: string | null
  connection_id: string | null
  minutes_since_last_message: number | null
  is_online: boolean
}

export interface ConnectivityResponse {
  chargers: ConnectivityRecord[]
  as_of_utc: string
}

export function fetchConnectivity(): Promise<ConnectivityResponse> {
  return apiFetch<ConnectivityResponse>('/api/connectivity')
}

// ── Connector Count (cord-life plug-in odometer) ──────────────────────────────

export interface ConnectorCount {
  connector_id: number
  connector_type: string
  attempts: number
  previous_cord_attempts: number | null
  last_reset_ak: string | null
}

export interface ConnectorCountCard {
  station_id: string
  evse_name: string
  manufacturer: string
  location: string
  connectors: ConnectorCount[]
}

export interface ConnectorCountResponse {
  chargers: ConnectorCountCard[]
  as_of_utc: string
}

export function fetchConnectorCount(): Promise<ConnectorCountResponse> {
  return apiFetch<ConnectorCountResponse>('/api/connector-count')
}

export function resetConnectorCord(
  stationId: string,
  connectorId: number,
  note: string,
): Promise<ConnectorCount> {
  return apiFetch<ConnectorCount>(
    `/api/connector-count/${encodeURIComponent(stationId)}/${connectorId}/reset`,
    { method: 'POST', body: JSON.stringify({ note }) },
  )
}

// ── Session Detail (meter value time-series) ──────────────────────────────────

export interface MeterValuePoint {
  ts_ak: string
  power_kw: number | null
  power_offered_kw: number | null
  current_offered_a: number | null
  soc: number | null
  energy_kwh_delta: number | null
  voltage_v: number | null
}

export interface SessionDetailResponse {
  station_id: string
  evse_name: string
  transaction_id: string
  start_dt: string
  end_dt: string | null
  points: MeterValuePoint[]
}

export function fetchSessionDetail(params: {
  station_id: string
  transaction_id: string
  connector_id?: number | null
}): Promise<SessionDetailResponse> {
  const qs = new URLSearchParams({
    station_id:     params.station_id,
    transaction_id: params.transaction_id,
  })
  if (params.connector_id != null) qs.set('connector_id', String(params.connector_id))
  return apiFetch<SessionDetailResponse>(`/api/sessions/detail?${qs}`)
}

// ── Analytics (daily totals + start density) ──────────────────────────────────

export interface DailyTotal {
  date: string        // "YYYY-MM-DD"
  count: number
  energy_kwh: number
}

export interface DensityPoint {
  dow: number         // 0 = Sun … 6 = Sat
  hour: number        // 0–23
  count: number
}

export interface AnalyticsResponse {
  daily_totals: DailyTotal[]
  density: DensityPoint[]
  // YTD peak 24h energy — EVSE-filtered, NOT date-filtered. null until first session of the year.
  max_daily_energy_kwh: number | null
  max_daily_energy_date: string | null   // "YYYY-MM-DD" (Alaska local)
}

export function fetchAnalytics(params?: {
  start_date?: string
  end_date?: string
  station_id?: string[]
}): Promise<AnalyticsResponse> {
  const qs = new URLSearchParams()
  if (params?.start_date) qs.set('start_date', params.start_date)
  if (params?.end_date)   qs.set('end_date', params.end_date)
  params?.station_id?.forEach(s => qs.append('station_id', s))
  return apiFetch<AnalyticsResponse>(`/api/analytics?${qs}`)
}

// ── EVSE options (shared between SessionsTab & ExportTab) ───────────────────────
// Fetched live from /api/evses so newly-onboarded chargers (registered via the
// Admin tab) show up in the filter pills without a frontend redeploy. The static
// list below is only an initial-render fallback while the request is in flight.

export interface EvseOption {
  id: string
  name: string
  location: string
}

export const EVSE_OPTIONS_FALLBACK: EvseOption[] = [
  { id: 'as_c8rCuPHDd7sV1ynHBVBiq', name: 'ARG - Right',   location: 'ARG' },
  { id: 'as_cnIGqQ0DoWdFCo7zSrN01', name: 'ARG - Left',    location: 'ARG' },
  { id: 'as_oXoa7HXphUu5riXsSW253', name: 'Delta - Right', location: 'Delta Jct' },
  { id: 'as_xTUHfTKoOvKSfYZhhdlhT', name: 'Delta - Left',  location: 'Delta Jct' },
  { id: 'as_LYHe6mZTRKiFfziSNJFvJ', name: 'Glennallen',    location: 'Glennallen' },
]

export const fetchEvseOptions = (): Promise<EvseOption[]> =>
  apiFetch<EvseOption[]>('/api/evses')

// ── Export ────────────────────────────────────────────────────────────────────

export function buildExportUrl(params: {
  start_date: string
  end_date: string
  format?: 'csv' | 'xlsx'
  station_id?: string[]
}): string {
  const qs = new URLSearchParams({
    start_date: params.start_date,
    end_date:   params.end_date,
    format:     params.format ?? 'csv',
  })
  params.station_id?.forEach(s => qs.append('station_id', s))
  return `${BASE}/api/export?${qs}`
}

// v3.2: Maintenance Activities export — PM logs, every Q&A, and parts replaced.
// Same date + EVSE filtering as buildExportUrl; server enforces portal_users
// allowed_evse_ids so a user can't reach logs for unapproved EVSEs.
export function buildMaintenanceExportUrl(params: {
  start_date: string
  end_date: string
  station_id?: string[]
}): string {
  const qs = new URLSearchParams({
    start_date: params.start_date,
    end_date:   params.end_date,
    format:     'xlsx',
  })
  params.station_id?.forEach(s => qs.append('station_id', s))
  return `${BASE}/api/export/maintenance?${qs}`
}

// ── Alerts Config & History ────────────────────────────────────────────────

export type AlertType = 'offline_idle' | 'offline_mid_session' | 'fault' | 'suspicious_vid' | 'pm_due_14d' | 'pm_overdue'
  | 'feed_down'  // ReCharge staff only — the server leaves it out for everyone else
  | 'deadlines'  // ReCharge staff only
  | 'watched_vid'  // ReCharge staff only

export interface AlertSubscription {
  alert_type: AlertType
  /** Master switch: subscribed at all? Drives history + in-app banner. */
  enabled: boolean
  /** Deliver by email. */
  email_enabled: boolean
  /** Deliver by Web Push to registered devices. */
  push_enabled: boolean
}

export interface PushDevice {
  id: string
  user_agent: string
  label: string
  created_at_ak: string
  last_seen_at_ak: string
  endpoint_hash: string
  is_current: boolean
}

export interface AlertSubscriptionsResponse {
  email: string
  subscriptions: AlertSubscription[]
  push_supported: boolean
  vapid_public_key: string
  push_devices: PushDevice[]
  banner_all_alert_types: boolean
}

export interface PushSubscribePayload {
  endpoint: string
  p256dh: string
  auth: string
  user_agent: string
  device_label: string
}

export interface FiredAlert {
  id: string
  fired_at_ak: string
  alert_type: string
  evse_name: string
  message: string
}

export interface AlertHistoryResponse {
  alerts: FiredAlert[]
}

export function fetchAlertSubscriptions(): Promise<AlertSubscriptionsResponse> {
  return apiFetch<AlertSubscriptionsResponse>('/api/alerts/subscriptions')
}

export function saveAlertSubscriptions(
  subscriptions: AlertSubscription[],
): Promise<AlertSubscriptionsResponse> {
  return apiFetch<AlertSubscriptionsResponse>('/api/alerts/subscriptions', {
    method:  'POST',
    body:    JSON.stringify(subscriptions),
  })
}

export function fetchAlertHistory(): Promise<AlertHistoryResponse> {
  return apiFetch<AlertHistoryResponse>('/api/alerts/history')
}

export function setBannerScope(bannerAllAlertTypes: boolean): Promise<AlertSubscriptionsResponse> {
  return apiFetch<AlertSubscriptionsResponse>('/api/alerts/banner-scope', {
    method: 'POST',
    body:   JSON.stringify({ banner_all_alert_types: bannerAllAlertTypes }),
  })
}

// ── Web Push device registration ───────────────────────────────────────────

export function subscribePush(payload: PushSubscribePayload): Promise<{ ok: boolean }> {
  return apiFetch<{ ok: boolean }>('/api/alerts/push/subscribe', {
    method: 'POST',
    body:   JSON.stringify(payload),
  })
}

export function unsubscribePush(payload: PushSubscribePayload): Promise<{ ok: boolean }> {
  return apiFetch<{ ok: boolean }>('/api/alerts/push/unsubscribe', {
    method: 'POST',
    body:   JSON.stringify(payload),
  })
}

export function sendTestPush(): Promise<{ ok: boolean; delivered: number; devices: number }> {
  return apiFetch<{ ok: boolean; delivered: number; devices: number }>(
    '/api/alerts/push/test',
    { method: 'POST' },
  )
}

// ── Current user (capabilities) ─────────────────────────────────────────────────

export interface Me {
  email: string
  name: string
  is_admin: boolean
  /** Any @rechargealaska.net account — sees Admin → Deadlines. */
  is_staff: boolean
  can_submit_pm: boolean
  allowed_evse_ids: string[] | null
}

export const fetchMe = (): Promise<Me> => apiFetch<Me>('/api/me')

// ── Admin ──────────────────────────────────────────────────────────────────────

export interface AdminUser {
  id: string
  email: string
  name: string | null
  allowed_evse_ids: string[] | null
  active: boolean
  can_submit_pm: boolean
  created_at: string
}

export interface AdminPricing {
  id: string
  station_id: string
  connection_fee: number | null
  price_per_kwh: number | null
  price_per_min: number | null
  idle_fee_per_min: number | null
  effective_start: string | null
  effective_end: string | null
}

export interface AdminEvse {
  station_id: string
  display_name: string
  location: string
  platform: string
  archived: boolean
}

export interface AdminUnidentifiedEvse {
  station_id: string
  last_seen_ak: string
}

// Users
export const fetchAdminUsers = (): Promise<AdminUser[]> =>
  apiFetch<AdminUser[]>('/api/admin/users')

export const createAdminUser = (body: {
  email: string; name?: string; allowed_evse_ids?: string[] | null; active?: boolean; can_submit_pm?: boolean
}): Promise<AdminUser> =>
  apiFetch<AdminUser>('/api/admin/users', { method: 'POST', body: JSON.stringify(body) })

export const updateAdminUser = (
  id: string,
  body: Partial<{ email: string; name: string; allowed_evse_ids: string[] | null; active: boolean; can_submit_pm: boolean }>,
): Promise<AdminUser> =>
  apiFetch<AdminUser>(`/api/admin/users/${id}`, { method: 'PATCH', body: JSON.stringify(body) })

// Pricing
export const fetchAdminPricing = (): Promise<AdminPricing[]> =>
  apiFetch<AdminPricing[]>('/api/admin/pricing')

export const createAdminPricing = (body: {
  station_id: string; connection_fee?: number | null; price_per_kwh?: number | null
  price_per_min?: number | null; idle_fee_per_min?: number | null
  effective_start: string; effective_end?: string | null
}): Promise<AdminPricing> =>
  apiFetch<AdminPricing>('/api/admin/pricing', { method: 'POST', body: JSON.stringify(body) })

export const updateAdminPricing = (
  id: string,
  body: Partial<{ connection_fee: number | null; price_per_kwh: number | null
    price_per_min: number | null; idle_fee_per_min: number | null
    effective_start: string; effective_end: string | null }>,
): Promise<AdminPricing> =>
  apiFetch<AdminPricing>(`/api/admin/pricing/${id}`, { method: 'PATCH', body: JSON.stringify(body) })

// EVSEs
export const fetchAdminEvse = (): Promise<AdminEvse[]> =>
  apiFetch<AdminEvse[]>('/api/admin/evse')

export const fetchAdminUnidentifiedEvse = (): Promise<AdminUnidentifiedEvse[]> =>
  apiFetch<AdminUnidentifiedEvse[]>('/api/admin/evse/unidentified')

export const upsertAdminEvse = (body: {
  station_id: string; display_name?: string; location?: string
  archived?: boolean
}): Promise<{ ok: boolean; station_id: string }> =>
  apiFetch('/api/admin/evse', { method: 'PUT', body: JSON.stringify(body) })

// ── Connectivity History ───────────────────────────────────────────────────────

export interface ConnectivityEvent {
  station_id: string
  evse_name: string
  location: string
  connector_id: number | null
  connection_id: string | null
  received_at_ak: string
  event: string
}

export interface ConnectivityHistoryResponse {
  events: ConnectivityEvent[]
  total: number
}

export function fetchConnectivityHistory(params: {
  start_date: string
  end_date: string
  station_id?: string[]
}): Promise<ConnectivityHistoryResponse> {
  const q = new URLSearchParams()
  q.set('start_date', params.start_date)
  q.set('end_date',   params.end_date)
  params.station_id?.forEach(s => q.append('station_id', s))
  return apiFetch<ConnectivityHistoryResponse>(`/api/connectivity/history?${q}`)
}

// ── Utility Accounts & Credentials ────────────────────────────────────────────

export type UtilityName = 'gvea' | 'cvea' | 'cea'

export const UTILITY_LABELS: Record<UtilityName, string> = {
  gvea: 'GVEA (SmartHub)',
  cvea: 'CVEA (SmartHub)',
  cea:  'CEA (mymeterQ)',
}

export interface UtilityAccount {
  id: number
  utility: UtilityName
  account_number: string
  display_name: string
  service_location_number: string | null
  customer_number: string | null
  system_of_record: string
  meter_group_id: string | null
  site_id: string | null      // v3.2: meter→site link
  site_name: string | null    // v3.2: resolved site name
  charger_id: string | null   // v3.2: optional single-unit narrowing
  unit_name: string | null    // v3.2: resolved charger name
  enabled: boolean
  last_collected: string | null
  last_error: string | null
  created_at: string
}

// v3.2: Daily site efficiency (dispensed ÷ metered) per meter.
export interface UtilityEfficiencyDay {
  date: string
  metered_kwh: number
  dispensed_kwh: number | null   // null on metered-only meters (no chargers)
  efficiency_pct: number | null
}

export interface UtilityEfficiencyMeter {
  account_number: string
  utility: string
  display_name: string
  site_name: string | null    // null when the meter has no site mapping
  unit_name: string | null    // v3.2: set when meter narrows to a single unit
  metered_only: boolean       // true = no chargers behind this meter (kWh-only chart)
  days: UtilityEfficiencyDay[]
}

export interface UtilityCredential {
  utility: UtilityName
  username: string
  updated_at: string
}

export interface UtilityUsageRow {
  utility: string
  account_number: string
  meter_id: string | null
  interval_start: string
  interval_end: string
  kwh: number | null
  is_estimated: boolean
  granularity_min: number
  collected_at: string
}

// Accounts
export const fetchUtilityAccounts = (): Promise<UtilityAccount[]> =>
  apiFetch<UtilityAccount[]>('/api/utility/accounts')

export const createUtilityAccount = (body: {
  utility: string
  account_number: string
  display_name?: string
  service_location_number?: string | null
  customer_number?: string | null
  meter_group_id?: string | null
  site_id?: string | null
  charger_id?: string | null
  enabled?: boolean
}): Promise<UtilityAccount> =>
  apiFetch<UtilityAccount>('/api/utility/accounts', {
    method: 'POST', body: JSON.stringify(body),
  })

export const updateUtilityAccount = (
  id: number,
  body: Partial<{
    display_name: string
    service_location_number: string | null
    customer_number: string | null
    meter_group_id: string | null
    site_id: string | null
    charger_id: string | null
    enabled: boolean
  }>,
): Promise<UtilityAccount> =>
  apiFetch<UtilityAccount>(`/api/utility/accounts/${id}`, {
    method: 'PATCH', body: JSON.stringify(body),
  })

// v3.2: per-meter daily efficiency, scoped to the caller's unit access.
export const fetchUtilityEfficiency = (
  startDate?: string, endDate?: string,
): Promise<{ meters: UtilityEfficiencyMeter[] }> => {
  const qs = new URLSearchParams()
  if (startDate) qs.set('start_date', startDate)
  if (endDate)   qs.set('end_date', endDate)
  const suffix = qs.toString() ? `?${qs}` : ''
  return apiFetch<{ meters: UtilityEfficiencyMeter[] }>(`/api/utility/efficiency${suffix}`)
}

export const deleteUtilityAccount = (id: number): Promise<void> =>
  apiFetch<void>(`/api/utility/accounts/${id}`, { method: 'DELETE' })

// Credentials
export const fetchUtilityCredentials = (): Promise<UtilityCredential[]> =>
  apiFetch<UtilityCredential[]>('/api/utility/credentials')

export const upsertUtilityCredentials = (
  utility: string,
  body: { username: string; password: string },
): Promise<UtilityCredential> =>
  apiFetch<UtilityCredential>(`/api/utility/credentials/${utility}`, {
    method: 'PUT', body: JSON.stringify(body),
  })

// ── Maintenance Tracker ────────────────────────────────────────────────────────

export interface WarrantyStatus {
  status: 'in_warranty' | 'expiring_soon' | 'out_of_warranty' | 'warranty_unknown' | 'no_warranty'
  label: string
  color: 'green' | 'amber' | 'gray'
  days_remaining?: number
  asterisk?: boolean
}

export interface MaintenanceUnit {
  id: string
  external_id: string | null
  name: string
  serial_number: string | null
  status: 'active' | 'retired'
  site_name: string | null
  site_id: string | null
  unit_type_id: string | null
  unit_type_name: string | null
  manufacturer: string | null
  hyperdoc_required: boolean
  maintenance_responsibility: string
  network_platform: string | null
  owner_name: string | null
  warranty_end: string | null
  warranty_start: string | null
  warranty_notes: string | null
  warranty: WarrantyStatus
  commission_date: string | null
  retired_at: string | null
  retired_reason: string | null
  // PM status
  last_pm_quarterly: string | null
  last_pm_semi_annual: string | null
  last_pm_annual: string | null
  next_pm_quarterly_due: string | null
  next_pm_semi_annual_due: string | null
  next_pm_annual_due: string | null
  next_pm_due_date: string | null
  next_pm_due_type: 'quarterly' | 'semi_annual' | 'annual' | null
  pm_overdue: boolean
  // Alert badges
  service_needed: boolean
  parts_on_order: boolean
  hyperdoc_pending: boolean
  pm_template_pending: boolean
  // Full editable detail (for the Add/Edit EVSE form)
  display_name: string | null
  make: string | null
  model: string | null
  connector_types: Record<string, string>
  network_platform_notes: string | null
  port_count: number | null
}

export interface MaintenanceOverviewResponse {
  chargers: MaintenanceUnit[]
}

export interface PartReplaced {
  id?: string
  part_name: string
  part_number: string | null
  // material = consumable/hardware purchase; service = contract labor / remote support
  action_taken: 'replaced' | 'repaired' | 'cleaned' | 'adjusted' | 'material' | 'service'
  notes: string | null
  quantity: number
  unit_cost: number | null      // null = not priced yet
  warranty: boolean             // covered: shown, not counted as a cost
  vendor: string | null
  invoice_number: string | null
}

export interface MaintenanceRecord {
  id: string
  record_timestamp: string
  record_type: string
  overall_result: 'pass' | 'conditional' | 'fail' | null
  firmware_version: string | null
  technician_name: string
  work_description: string | null
  onsite_hours: number | null
  mobilized_hours: number | null
  labor_rate: number            // $/hr over onsite + mobilized hours
  additional_work_needed: boolean
  planned_future_work: string | null
  hyperdoc_required: boolean
  hyperdoc_submitted: boolean
  hyperdoc_submitted_at: string | null
  pm_template_version: string | null
  created_at: string | null     // when the record was entered (record_timestamp = when work was done)
  site_name: string | null
  parts: PartReplaced[]
}

export interface MaintenanceUnitDetail {
  charger: MaintenanceUnit & {
    interval_quarterly_months: number | null
    interval_semiannual_months: number | null
    interval_annual_months: number | null
    network_platform_notes: string | null
    port_count: number | null
  }
  maintenance_records: MaintenanceRecord[]
  location_history: { id: string; assigned_at: string; site_name: string | null; notes: string | null }[]
}

export interface PMTemplateTask {
  id: string
  task_code: string
  task_order: number
  task_category: string
  task_name: string
  task_description: string
  input_type: 'pass_fail' | 'completed' | 'measured_value' | 'text' | 'pass_fail_action'
  unit_of_measure: string | null
  is_required: boolean
  is_conditional: boolean
  conditional_label: string | null
  critical_fail: boolean
  fail_guidance: string | null
}

export interface PMTemplateResponse {
  template: { id: string; template_name: string; pm_interval: string; template_version: string } | null
  tasks: PMTemplateTask[]
  fallback: 'general_inspection' | null
}

export interface TaskResult {
  task_id: string
  result_pass_fail?: 'pass' | 'fail' | 'na' | null
  result_completed?: boolean | null
  result_measured_value?: string | null
  result_text?: string | null
  task_notes?: string | null
}

export interface SubmitRecordBody {
  charger_id: string
  record_type: string
  pm_template_id?: string | null
  pm_template_version?: string | null
  overall_result?: 'pass' | 'conditional' | 'fail' | null
  firmware_version?: string | null
  technician_name: string
  work_description?: string | null
  onsite_hours?: number | null
  mobilized_hours?: number | null
  labor_rate?: number
  additional_work_needed: boolean
  planned_future_work?: string | null
  task_results: TaskResult[]
  parts: PartReplaced[]
  /** When the work was done (Alaska time, YYYY-MM-DDTHH:mm). Omit for "now". */
  performed_at?: string | null
}

export interface FleetUnitType {
  id: string
  type_name: string
  manufacturer: string
  mirror_type_id: string | null
  default_pm_template_id: string | null
  interval_quarterly_months: number | null
  interval_semiannual_months: number | null
  interval_annual_months: number
  hyperdoc_required: boolean
  notes: string | null
  is_active: boolean
  annual_template_name: string | null
  effective_template_name: string | null
  unit_count: number
}

export interface Site {
  id: string
  name: string
}

// Maintenance overview
export const fetchMaintenanceOverview = (showRetired = false): Promise<MaintenanceOverviewResponse> =>
  apiFetch<MaintenanceOverviewResponse>(`/api/maintenance/overview?show_retired=${showRetired}`)

// Unit detail
export const fetchMaintenanceUnit = (chargerId: string): Promise<MaintenanceUnitDetail> =>
  apiFetch<MaintenanceUnitDetail>(`/api/maintenance/units/${chargerId}`)

// PM template tasks
export const fetchPMTemplate = (chargerId: string, pmType: string): Promise<PMTemplateResponse> =>
  apiFetch<PMTemplateResponse>(`/api/maintenance/templates/${chargerId}/${pmType}`)

// Submit maintenance record
export const submitMaintenanceRecord = (body: SubmitRecordBody): Promise<{ id: string; record_timestamp: string }> =>
  apiFetch('/api/maintenance/records', { method: 'POST', body: JSON.stringify(body) })

// Update Hyperdoc submission
export const updateHyperdocSubmission = (recordId: string, submittedAt: string): Promise<{ ok: boolean }> =>
  apiFetch(`/api/maintenance/records/${recordId}/hyperdoc`, {
    method: 'PATCH', body: JSON.stringify({ submitted_at: submittedAt }),
  })

// Labor rate + part/material/service costs on a submitted record (admin)
export const updateMaintenanceRecordCosts = (
  recordId: string,
  body: { labor_rate: number; parts: (PartReplaced & { delete?: boolean })[] },
): Promise<{ id: string; labor_rate: number; parts: PartReplaced[] }> =>
  apiFetch(`/api/maintenance/records/${recordId}/costs`, { method: 'PUT', body: JSON.stringify(body) })

// Sites list
export const fetchSites = (): Promise<Site[]> =>
  apiFetch<Site[]>('/api/maintenance/sites')

// Add a site (admin). Returns the existing site if the name is already taken.
export const createSite = (name: string): Promise<Site> =>
  apiFetch<Site>('/api/admin/fleet/sites', { method: 'POST', body: JSON.stringify({ name }) })

// Admin fleet — unit types
export const fetchFleetUnitTypes = (): Promise<FleetUnitType[]> =>
  apiFetch<FleetUnitType[]>('/api/admin/fleet/unit-types')

export const createFleetUnitType = (body: {
  type_name: string; manufacturer: string; mirror_type_id?: string | null
  interval_quarterly_months?: number | null; interval_semiannual_months?: number | null
  interval_annual_months: number; hyperdoc_required?: boolean
  notes?: string | null; is_active?: boolean
}): Promise<{ id: string; type_name: string }> =>
  apiFetch('/api/admin/fleet/unit-types', { method: 'POST', body: JSON.stringify(body) })

export const updateFleetUnitType = (
  id: string,
  body: Partial<{ type_name: string; manufacturer: string; mirror_type_id: string | null
    interval_quarterly_months: number | null; interval_semiannual_months: number | null
    interval_annual_months: number; hyperdoc_required: boolean
    notes: string | null; is_active: boolean }>,
): Promise<{ id: string; type_name: string }> =>
  apiFetch(`/api/admin/fleet/unit-types/${id}`, { method: 'PATCH', body: JSON.stringify(body) })

// Admin fleet — onboard unit
export const onboardFleetUnit = (body: {
  serial_number: string; name: string; unit_type_id: string; site_id: string
  external_id?: string | null; display_name?: string | null
  make?: string | null; model?: string | null; parts_on_order?: boolean
  connector_1?: string | null; connector_2?: string | null
  commission_date?: string | null; warranty_start?: string | null; warranty_end?: string | null
  warranty_notes?: string | null; owner_name?: string | null
  maintenance_responsibility?: string; network_platform?: string | null
  network_platform_notes?: string | null; port_count?: number | null
}): Promise<{ id: string; name: string; serial_number: string }> =>
  apiFetch('/api/admin/fleet/onboard', { method: 'POST', body: JSON.stringify(body) })

// Admin fleet — move / retire
export const moveFleetUnit = (chargerId: string, body: { site_id: string; notes?: string | null }) =>
  apiFetch(`/api/admin/fleet/units/${chargerId}/move`, { method: 'POST', body: JSON.stringify(body) })

export const retireFleetUnit = (chargerId: string, reason: string) =>
  apiFetch(`/api/admin/fleet/units/${chargerId}/retire`, {
    method: 'POST', body: JSON.stringify({ retired_reason: reason }),
  })

export const patchFleetUnit = (
  chargerId: string,
  body: Partial<{
    name: string; display_name: string | null; external_id: string | null
    serial_number: string | null; unit_type_id: string; site_id: string
    make: string | null; model: string | null
    connector_1: string | null; connector_2: string | null
    commission_date: string | null; warranty_start: string | null; warranty_end: string | null
    warranty_notes: string | null; owner_name: string | null
    maintenance_responsibility: string; network_platform: string | null
    network_platform_notes: string | null; port_count: number | null; parts_on_order: boolean
  }>,
) =>
  apiFetch(`/api/admin/fleet/units/${chargerId}`, { method: 'PATCH', body: JSON.stringify(body) })

// ── Admin → Deadlines (ReCharge staff only) ───────────────────────────────────

export type DeadlineCategory =
  'payable' | 'state_filing' | 'tax' | 'insurance' | 'permit' | 'grant' | 'maintenance' | 'other'
export type DeadlineRecurrence = 'none' | 'monthly' | 'quarterly' | 'yearly' | 'biennial'
export type DeadlineStatus = 'open' | 'scheduled' | 'done' | 'cancelled'
export type DeadlineUrgency = 'overdue' | 'critical' | 'soon' | 'later'

export interface Deadline {
  id: string
  series_id: string
  title: string
  category: DeadlineCategory
  vendor: string | null
  amount: number | null
  due_date: string            // YYYY-MM-DD, an Anchorage calendar date
  notes: string | null
  link_url: string | null
  document_url: string | null   // invoice file, e.g. a OneDrive share link
  external_ref: string | null
  status: DeadlineStatus
  scheduled_on: string | null
  completed_at: string | null
  snoozed_until: string | null
  recurrence: DeadlineRecurrence
  alert_offsets: number[]
  source: 'manual' | 'email_ingest' | 'recurrence'
  created_by: string | null
  /** Business days in transit (7 for a Wells Fargo mailed check, 0 if paid online). */
  lead_business_days: number
  /** Weekend/holiday due dates move to the next business day (KPB sales tax). */
  roll_to_business_day: boolean
  /** Day of the month a recurring series is meant to fall on. */
  anchor_day: number | null
  /** A report the server builds for this deadline's period (Report / Email buttons). */
  report_kind: 'alyeska_passthrough' | 'kpb_sales_tax' | null
  /** When it must be DONE: the mail-by date for a check, else the due date. */
  action_date: string
  days_remaining: number      // to action_date, against today in Anchorage
  days_to_due: number
  urgency: DeadlineUrgency
  /** A scheduled check: when it should land, and whether that's after the due date. */
  expected_arrival: string | null
  arrives_late: boolean
}

export interface DeadlinesResponse {
  today: string
  items: Deadline[]
}

export interface DeadlineInput {
  title: string
  category: DeadlineCategory
  vendor: string | null
  amount: number | null
  due_date: string
  notes: string | null
  link_url: string | null
  document_url: string | null
  external_ref: string | null
  recurrence: DeadlineRecurrence
  alert_offsets: number[]
  lead_business_days: number
  roll_to_business_day: boolean
}

export function fetchDeadlines(statuses: DeadlineStatus[], category?: DeadlineCategory | null) {
  const qs = new URLSearchParams({ status: statuses.join(',') })
  if (category) qs.set('category', category)
  return apiFetch<DeadlinesResponse>(`/api/admin/deadlines?${qs}`)
}

export const createDeadline = (body: DeadlineInput) =>
  apiFetch<Deadline>('/api/admin/deadlines', { method: 'POST', body: JSON.stringify(body) })

export const updateDeadline = (id: string, body: Partial<DeadlineInput> & { status?: 'open' }) =>
  apiFetch<Deadline>(`/api/admin/deadlines/${id}`, { method: 'PATCH', body: JSON.stringify(body) })

export const completeDeadline = (id: string) =>
  apiFetch<{ item: Deadline; next: Deadline | null }>(`/api/admin/deadlines/${id}/complete`, { method: 'POST' })

export const scheduleDeadline = (id: string, scheduled_on: string) =>
  apiFetch<Deadline>(`/api/admin/deadlines/${id}/schedule`, {
    method: 'POST', body: JSON.stringify({ scheduled_on }),
  })

export const snoozeDeadline = (id: string, until: string | null) =>
  apiFetch<Deadline>(`/api/admin/deadlines/${id}/snooze`, {
    method: 'POST', body: JSON.stringify({ until }),
  })

export const cancelDeadline = (id: string) =>
  apiFetch<Deadline>(`/api/admin/deadlines/${id}`, { method: 'DELETE' })

/** A passthrough deadline's month: what ReCharge owes the site host. */
export interface DeadlineReportSummary {
  kind: string
  client: string
  site: string
  evses: string[]
  period_start: string
  period_end: string
  month_label: string        // "November 2026"
  month_complete: boolean    // false while the month is still running
  filename: string           // "Alyeska Tire 202611.xlsx"
  recipients: { name: string; email: string }[]
  payment: string
  ocpp_fee_rate: number
  stripe_fee_rate: number
  completed_sessions: number
  gross: number
  returned: number
  ocpp_fees: number
  stripe_fees: number
  net: number
}

export const fetchDeadlineReportSummary = (id: string) =>
  apiFetch<DeadlineReportSummary>(`/api/admin/deadlines/${id}/report/summary`)

/** The KPB sales tax deadline's quarter: every session at a KPB site. */
export interface KpbReportSummary {
  kind: 'kpb_sales_tax'
  period_start: string
  period_end: string
  quarter_label: string       // "Q4 2026"
  quarter_complete: boolean   // false while the quarter is still running
  filename: string            // "KPB Sales Tax 2026 Q4.xlsx"
  sites: string[]
  /** Where the return is filed: the deadline's link, else https://salestax.kpb.us/ */
  filing_url: string
  /** Only when asked for: the quarter's session query takes a few seconds. */
  totals: {
    completed_sessions: number
    revenue: number
    by_site: { site: string; completed_sessions: number; revenue: number }[]
  } | null
}

export const fetchKpbReportSummary = (id: string, withTotals: boolean) =>
  apiFetch<KpbReportSummary>(`/api/admin/deadlines/${id}/report/summary?totals=${withTotals}`)

/** Download a deadline's report workbook under `filename`. */
export async function downloadDeadlineReport(id: string, filename: string): Promise<void> {
  const path = `/api/admin/deadlines/${id}/report`
  const { data: { session } } = await supabase.auth.getSession()
  let res = await fetch(`${BASE}${path}`, {
    headers: session?.access_token ? { Authorization: `Bearer ${session.access_token}` } : {},
  })
  if (res.status === 401) {
    const { data: refreshed } = await supabase.auth.refreshSession()
    if (refreshed?.session?.access_token) {
      res = await fetch(`${BASE}${path}`, {
        headers: { Authorization: `Bearer ${refreshed.session.access_token}` },
      })
    }
  }
  if (!res.ok) throw new Error(`API error ${res.status}: ${path}`)
  const blob = await res.blob()
  const link = document.createElement('a')
  link.href = URL.createObjectURL(blob)
  link.download = filename
  document.body.appendChild(link)
  link.click()
  document.body.removeChild(link)
  URL.revokeObjectURL(link.href)
}
