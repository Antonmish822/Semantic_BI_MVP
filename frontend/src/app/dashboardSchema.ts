import { ApiError, apiJson } from './api';

export const standardDealTabs = {
  main: ['deals.kpi', 'deals.red_deals', 'deals.recent_activities'],
  summaries: ['deals.activity_distribution'],
} as const;

export type DealBlockId = (typeof standardDealTabs)[keyof typeof standardDealTabs][number];
type DealTab = keyof typeof standardDealTabs;
type DealTabs = Record<DealTab, readonly DealBlockId[]>;
export const eventKinds = {
  any: 'любые активности', call: 'системные звонки', meeting: 'системные встречи',
  call_or_meeting: 'системные звонки или встречи',
} as const;
export const activityLinks = {
  either: 'по любой из двух связей', owner: 'сделка — владелец записи', binding: 'привязка к сделке',
} as const;
type RedThresholds = { min_age_days: number; inactivity_days: number };
export type ActivityRedRule = RedThresholds & {
  kind: 'activity_inactivity'; event_kind: keyof typeof eventKinds;
  link_mode: keyof typeof activityLinks; completed_only: boolean;
};
export type LeadWorkCalendar = {
  timezone: string;
  intervals: Array<{ weekday: number; start: string; end: string }>;
  holidays: string[];
};
export type LeadResponseRule = {
  deadline_minutes: number; event_kind: ActivityRedRule['event_kind']; link_mode: ActivityRedRule['link_mode'];
  completed_only: boolean; direction: 'any' | 'incoming' | 'outgoing'; calendar?: LeadWorkCalendar;
};
export const leadActivityLinks = { either: 'по любой связи', owner: 'лид — владелец записи', binding: 'привязка к лиду' } as const;
export const responseDirections = { any: 'любое направление', incoming: 'входящие', outgoing: 'исходящие' } as const;
export function describeLeadResponse(rule: LeadResponseRule) {
  return [eventKinds[rule.event_kind], leadActivityLinks[rule.link_mode],
    rule.completed_only ? 'только завершённые' : '',
    rule.direction === 'any' ? '' : responseDirections[rule.direction], rule.calendar?.timezone].filter(Boolean).join(' · ');
}
const workTime = /^(?:[01]\d|2[0-3]):[0-5]\d$/;
export const isWorkInterval = (start: unknown, end: unknown) =>
  typeof start === 'string' && typeof end === 'string' && workTime.test(start) &&
  (workTime.test(end) || end === '24:00') && start < end;
export const isHolidayDate = (day: unknown) =>
  typeof day === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(day) && !Number.isNaN(Date.parse(day)) &&
  new Date(day).toISOString().slice(0, 10) === day && !day.startsWith('0000-');
export type RedDealRule = (RedThresholds & { kind: 'rolling_inactivity' }) | ActivityRedRule;
type DealsDashboardSchema = { tabs: DealTabs; generation?: string; activeDealLabel?: string; redRule?: RedDealRule };

export const requiredDealTabs: DealTabs = {
  main: ['deals.kpi', 'deals.red_deals'],
  summaries: standardDealTabs.summaries,
};

const componentIds: Record<DealBlockId, string> = {
  'deals.kpi': 'deal_kpi',
  'deals.red_deals': 'red_deals',
  'deals.recent_activities': 'recent_activities',
  'deals.activity_distribution': 'deal_activity_distribution',
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value);
}

function invalidSchema(): never {
  throw new ApiError('Сервер вернул некорректную схему дашборда.', 'invalid-response');
}

export function describeRedDealRule(rule?: RedDealRule | null) {
  if (!rule) return 'Старше 10 дней · активности только в первые сутки';
  const thresholds = `Возраст от ${rule.min_age_days} сут. · простой от ${rule.inactivity_days} сут.`;
  if (rule.kind === 'rolling_inactivity') return `${thresholds} по дате из карточки`;
  return `${thresholds} · ${eventKinds[rule.event_kind]} · ${activityLinks[rule.link_mode]}${
    rule.completed_only ? ' · только завершённые' : ''}`;
}

function readRedRule(value: unknown): RedDealRule | undefined {
  if (value === undefined) return undefined;
  if (!isRecord(value) ||
    typeof value.min_age_days !== 'number' || !Number.isInteger(value.min_age_days) ||
    value.min_age_days < 0 || value.min_age_days > 365 ||
    typeof value.inactivity_days !== 'number' || !Number.isInteger(value.inactivity_days) ||
    value.inactivity_days < 1 || value.inactivity_days > 365) invalidSchema();
  const thresholds = { min_age_days: value.min_age_days, inactivity_days: value.inactivity_days };
  if (value.kind === 'rolling_inactivity') return { kind: value.kind, ...thresholds };
  if (value.kind !== 'activity_inactivity' || typeof value.event_kind !== 'string' ||
    !Object.prototype.hasOwnProperty.call(eventKinds, value.event_kind) || typeof value.link_mode !== 'string' ||
    !Object.prototype.hasOwnProperty.call(activityLinks, value.link_mode) || typeof value.completed_only !== 'boolean') invalidSchema();
  return { kind: value.kind, ...thresholds, event_kind: value.event_kind as ActivityRedRule['event_kind'],
    link_mode: value.link_mode as ActivityRedRule['link_mode'], completed_only: value.completed_only };
}

function readTab(tabs: unknown[], id: DealTab): DealBlockId[] {
  const matching = tabs.filter((tab) => isRecord(tab) && tab.id === id);
  const tab = matching[0];
  if (matching.length !== 1 || !isRecord(tab) || !Array.isArray(tab.blocks)) invalidSchema();

  const allowed: readonly DealBlockId[] = standardDealTabs[id];
  const blocks: DealBlockId[] = [];
  for (const block of tab.blocks) {
    if (!isRecord(block)) invalidSchema();
    const blockId = allowed.find((candidate) => candidate === block.id);
    if (!blockId || block.component_id !== componentIds[blockId] || blocks.includes(blockId)) invalidSchema();
    blocks.push(blockId);
  }
  if (!requiredDealTabs[id].every((block) => blocks.includes(block))) invalidSchema();
  return blocks;
}

export async function loadDealsDashboardSchema(page: string, signal: AbortSignal): Promise<DealsDashboardSchema> {
  const value = await apiJson<unknown>(`/api/dashboard-schema?page=${encodeURIComponent(page)}`, {
    signal: AbortSignal.any([signal, AbortSignal.timeout(3000)]),
  });
  if (!isRecord(value) || value.schema_version !== 1 || value.page !== 'deals' ||
      !Array.isArray(value.tabs) || value.tabs.length !== 2) invalidSchema();
  const tabs = { main: readTab(value.tabs, 'main'), summaries: readTab(value.tabs, 'summaries') };
  if (value.generation === 0) return { tabs };
  if (typeof value.generation !== 'string' || !/^[a-f0-9]{64}$/.test(value.generation)) invalidSchema();
  const main = value.tabs.find((tab: Record<string, unknown>) => tab.id === 'main');
  const kpi: unknown = main.blocks.find((block: Record<string, unknown>) => block.id === 'deals.kpi');
  if (!isRecord(kpi) || !Array.isArray(kpi.classifications)) invalidSchema();
  const active: unknown = kpi.classifications.find((item: unknown) => isRecord(item) && item.role === 'active_deal');
  if (!isRecord(active) || typeof active.label !== 'string' || !active.label.trim()) invalidSchema();
  return { tabs, generation: value.generation, activeDealLabel: active.label, redRule: readRedRule(value.red_rule) };
}

export function dealDataUrl(block: DealBlockId, legacyPath: string, project: string, generation?: string, asOf?: string, coverageRev?: string) {
  const params = new URLSearchParams({ project });
  if (!generation) return `${legacyPath}?${params}`;
  params.set('generation', generation);
  if (asOf) params.set('as_of', asOf);
  if (coverageRev) params.set('coverage_rev', coverageRev);
  return `/api/dashboard-blocks/${block}?${params}`;
}

const profileRoles = {
  leads: ['reportable_lead', 'conversion_deal'],
  employees: ['reportable_user', 'portfolio_deal', 'reportable_lead', 'conversion_deal'],
} as const;
export type RoleProfile = { generation?: string; labels?: Record<string, string>; responseRule?: LeadResponseRule;
  employeeCards?: boolean };

function validWorkCalendar(value: unknown) {
  return isRecord(value) && typeof value.timezone === 'string' && !!value.timezone.trim() &&
    Array.isArray(value.intervals) && !!value.intervals.length && value.intervals.length <= 56 &&
    value.intervals.every((item) => isRecord(item) && typeof item.weekday === 'number' &&
      Number.isInteger(item.weekday) && item.weekday >= 1 && item.weekday <= 7 && isWorkInterval(item.start, item.end)) &&
    Array.isArray(value.holidays) && value.holidays.length <= 366 && value.holidays.every(isHolidayDate);
}

function readLeadResponseRule(value: unknown): LeadResponseRule | undefined {
  if (value === undefined) return undefined;
  if (!isRecord(value) || typeof value.deadline_minutes !== 'number' || !Number.isInteger(value.deadline_minutes) ||
      value.deadline_minutes < 1 || value.deadline_minutes > 10080 ||
      typeof value.event_kind !== 'string' || !Object.hasOwn(eventKinds, value.event_kind) ||
      typeof value.link_mode !== 'string' || !Object.hasOwn(leadActivityLinks, value.link_mode) ||
      typeof value.completed_only !== 'boolean' || typeof value.direction !== 'string' ||
      !Object.hasOwn(responseDirections, value.direction) || (value.direction !== 'any' && value.event_kind !== 'call') ||
      (value.calendar !== undefined && !validWorkCalendar(value.calendar))) invalidSchema();
  return value as LeadResponseRule;
}

export async function loadRoleProfile(page: keyof typeof profileRoles, signal: AbortSignal): Promise<RoleProfile> {
  try {
    const schema = await apiJson<{ schema_version?: number; page?: string; generation?: string | number;
      classifications?: Record<string, { label?: string }>; response_rule?: unknown;
      employee_cards_enabled?: boolean }>(`/api/dashboard-schema?page=${page}`, {
      signal: AbortSignal.any([signal, AbortSignal.timeout(3000)]),
    });
    if (schema.schema_version === 1 && schema.page === page) {
      const employeeCards = page === 'employees' && schema.employee_cards_enabled === true;
      if (schema.generation === 0) return employeeCards ? { employeeCards } : {};
      if (typeof schema.generation === 'string' && /^[a-f0-9]{64}$/.test(schema.generation)) {
        const labels: Record<string, string> = {};
        for (const role of profileRoles[page]) {
          const label = schema.classifications?.[role]?.label;
          if (typeof label !== 'string' || !label.trim()) invalidSchema();
          labels[role] = label;
        }
        return { generation: schema.generation, labels, employeeCards,
          responseRule: page === 'leads' ? readLeadResponseRule(schema.response_rule) : undefined };
      }
    }
    invalidSchema();
  } catch (cause) {
    if (cause instanceof ApiError && cause.status === 404) return {};
    throw cause;
  }
}
