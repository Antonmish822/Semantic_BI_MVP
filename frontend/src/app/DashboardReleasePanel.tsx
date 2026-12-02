import { useEffect, useRef, useState } from 'react';
import { DistributionChart, formatNumber } from './DealsDetails';
import { apiJson, type ActivityDistribution } from './api';
import { activityLinks, describeRedDealRule, describeLeadResponse, eventKinds, isHolidayDate, isWorkInterval,
  leadActivityLinks, responseDirections, type ActivityRedRule, type LeadResponseRule, type LeadWorkCalendar,
  type RedDealRule } from './dashboardSchema';
import { formatDuration, TrendChart } from './TrendChart';

type Choice = { iri: string; label: string };
type RuleChoice = Choice & { rule: RedDealRule };
type DefinitionIssue = { label: string; message: string };
type Release = { id: string; label: string | null; slug: string | null; sha: string | null; current_at: number };
type History = { active_release: string; history: Release[] };
type Counts = Record<'active_deals' | 'red_deals_count' | 'created_24h' | 'created_7d' | 'created_30d', number> &
  { red_deals_unknown_count?: number };
type Preview = {
  preview_id: string; before: Counts; after: Counts; before_label: string; candidate_label: string;
  before_rule?: RedDealRule | null; candidate_rule?: RedDealRule | null;
  before_activity_coverage_verified?: boolean | null; candidate_activity_coverage_verified?: boolean | null;
  bundled_metrics: boolean; as_of: string; expires: number; added: string[]; removed: string[];
  distribution: NonNullable<ActivityDistribution['buckets']>;
};
const basePath = '/api/dashboard-classifications/';
const dashboardTitles = { deals: 'Пульс сделок', leads: 'Пульс лидов', employees: 'Сотрудники' } as const;
type DashboardPage = keyof typeof dashboardTitles;
const labels = {
  active_deals: 'Всего активных', red_deals_count: 'Красные сделки',
  created_24h: 'Создано за 24 часа', created_7d: 'Создано за 7 дней', created_30d: 'Создано за 30 дней',
} as const;

function releaseApi<T>(action: string, signal: AbortSignal, body: object = {}, page: DashboardPage = 'deals') {
  return apiJson<T>(basePath + action, {
    method: 'POST', signal, headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(page === 'deals' ? body : { ...body, page }),
  });
}

type ReleaseProps = { slug: string; sourceSha: string | null; dirty: boolean };

function useReleaseWorkflow(page: DashboardPage) {
  const [history, setHistory] = useState<History>();
  const [feedback, setFeedback] = useState<{ text: string; error?: boolean }>();
  const [busy, setBusy] = useState(false);
  const lifetime = useRef<AbortController | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    return () => controller.abort();
  }, []);

  async function run(action: (signal: AbortSignal) => Promise<void>) {
    const signal = lifetime.current?.signal;
    if (!signal || signal.aborted || busy) return;
    setFeedback(undefined);
    setBusy(true);
    try { await action(signal); }
    catch (cause) {
      if (!signal.aborted) setFeedback({ text: cause instanceof Error ? cause.message : 'Ошибка профиля', error: true });
    } finally { if (!signal.aborted) setBusy(false); }
  }

  async function refreshHistory(signal: AbortSignal) {
    const value = await releaseApi<History>('history', signal, {}, page);
    if (!signal.aborted) setHistory(value);
  }

  return { history, feedback, setFeedback, busy, run, refreshHistory };
}

export function DashboardReleasePanel(props: ReleaseProps) {
  const [page, setPage] = useState<DashboardPage>(props.slug.startsWith('dashboard-lead') ? 'leads' :
    props.slug.startsWith('dashboard-employee') ? 'employees' : 'deals');
  return <>
    <label>Дашборд <select value={page} onChange={(event) => setPage(event.target.value as DashboardPage)}>
      {Object.entries(dashboardTitles).map(([value, name]) => <option key={value} value={value}>{name}</option>)}
    </select></label>
    {page === 'deals' ? <DealsReleasePanel {...props}/> : <RoleReleasePanel key={page} page={page} {...props}/>}
  </>;
}

function DealsReleasePanel({ slug, sourceSha, dirty }: ReleaseProps) {
  const [choices, setChoices] = useState<Choice[]>();
  const [iri, setIri] = useState('');
  const [project, setProject] = useState('all');
  const [activityMode, setActivityMode] = useState('inherit');
  const [ruleChoices, setRuleChoices] = useState<RuleChoice[]>([]);
  const [issues, setIssues] = useState<DefinitionIssue[]>([]);
  const [ruleMode, setRuleMode] = useState('inherit');
  const [minAge, setMinAge] = useState('7');
  const [inactivity, setInactivity] = useState('7');
  const [eventKind, setEventKind] = useState<ActivityRedRule['event_kind']>('call_or_meeting');
  const [linkMode, setLinkMode] = useState<ActivityRedRule['link_mode']>('either');
  const [completedOnly, setCompletedOnly] = useState(true);
  const [preview, setPreview] = useState<Preview>();
  const { history, feedback, setFeedback, busy, run, refreshHistory } = useReleaseWorkflow('deals');
  const saved = !!sourceSha && slug.startsWith('dashboard-') && !dirty;
  const eventsRule = ruleMode === 'events';
  const manualRule = ruleMode === 'manual' || eventsRule;
  const selectedRule = ruleChoices.find((choice) => choice.iri === ruleMode)?.rule;
  const invalidDays = manualRule && (!/^\d+$/.test(minAge) || Number(minAge) > 365 ||
    !/^\d+$/.test(inactivity) || Number(inactivity) < 1 || Number(inactivity) > 365);

  const active = history?.history[0];
  return <section className="panel ontology-file-panel" aria-labelledby="dashboard-release-title">
    <div className="panel-heading">
      <div>
        <h2 id="dashboard-release-title" tabIndex={-1}>Классификация «Пульса сделок»</h2>
        <p className="panel-subtitle">Выберите класс из сохранённой онтологии dashboard-… и сравните расчёты перед активацией общего профиля.</p>
      </div>
    </div>
    <div className="header-actions">
      <button type="button" className="secondary-button" disabled={!saved || busy} onClick={() => void run(async (signal) => {
        setPreview(undefined);
        const data = await releaseApi<{ classes: Choice[]; red_rules?: RuleChoice[]; issues?: DefinitionIssue[] }>(
          'classes', signal, { slug, source_sha: sourceSha });
        if (signal.aborted) return;
        setChoices(data.classes);
        setIri(data.classes[0]?.iri ?? '');
        setRuleChoices(data.red_rules ?? []);
        setIssues(data.issues ?? []);
        setRuleMode('inherit');
        await refreshHistory(signal);
      })}>Загрузить классы</button>
      <button type="button" className="secondary-button" disabled={busy} onClick={() => void run(refreshHistory)}>Показать историю выпусков</button>
    </div>
    {saved && issues.length > 0 && <div role="status">
      <p>В сохранённом файле есть определения, которые требуют исправления для выпуска.</p>
      <ul>{issues.map(({ label, message }, index) => <li key={index}>{label} · {message}</li>)}</ul>
    </div>}
    {choices?.length === 0 && <p className="panel-subtitle">В сохранённом файле нет поддерживаемых классов активных сделок.</p>}
    {!!choices?.length && <div className="header-actions ontology-actions">
      <label>Класс <select value={iri} disabled={busy || !saved} onChange={(event) => { setIri(event.target.value); setPreview(undefined); }}>
        {choices.map((item) => <option key={item.iri} value={item.iri}>{item.label}</option>)}
      </select></label>
      <label>Код воронки <input value={project} placeholder="all" disabled={busy || !saved}
        onChange={(event) => { setProject(event.target.value); setPreview(undefined); }}/></label>
      <label>Таблица последних активностей <select value={activityMode} disabled={busy || !saved}
        onChange={(event) => { setActivityMode(event.target.value); setPreview(undefined); }}>
        <option value="inherit">Как в действующем профиле</option>
        <option value="show">Показывать</option><option value="hide">Скрыть</option>
      </select></label>
    </div>}
    {!!choices?.length && <div className="header-actions ontology-actions">
      <label>Правило красных сделок <select value={ruleMode} disabled={busy || !saved}
        onChange={(event) => { setRuleMode(event.target.value); setPreview(undefined); }}>
        <option value="inherit">Как в действующем профиле</option>
        <option value="standard">Стандартное правило</option>
        <option value="manual">Настроить простой по дате из карточки</option>
        <option value="events">Настроить простой по записям CRM Activity</option>
        {ruleChoices.map((rule) => <option key={rule.iri} value={rule.iri}>{rule.label}</option>)}
      </select></label>
      {manualRule && <>
        <label>Минимальный возраст сделки, сут. <input type="number" min={0} max={365} step={1} required value={minAge}
          disabled={busy || !saved} onChange={(event) => { setMinAge(event.target.value); setPreview(undefined); }}/></label>
        <label>Простой, сут. <input type="number" min={1} max={365} step={1} required value={inactivity}
          disabled={busy || !saved} onChange={(event) => { setInactivity(event.target.value); setPreview(undefined); }}/></label>
      </>}
      {eventsRule && <>
        <label>Активности <select value={eventKind} disabled={busy || !saved}
          onChange={(event) => { setEventKind(event.target.value as ActivityRedRule['event_kind']); setPreview(undefined); }}>
          {Object.entries(eventKinds).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select></label>
        <label>Связь со сделкой <select value={linkMode} disabled={busy || !saved}
          onChange={(event) => { setLinkMode(event.target.value as ActivityRedRule['link_mode']); setPreview(undefined); }}>
          {Object.entries(activityLinks).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select></label>
        <label><input type="checkbox" checked={completedOnly} disabled={busy || !saved}
          onChange={(event) => { setCompletedOnly(event.target.checked); setPreview(undefined); }}/> Только завершённые</label>
      </>}
      <button type="button" className="secondary-button" disabled={busy || !saved || !iri || invalidDays} onClick={() => void run(async (signal) => {
        setPreview(undefined);
        const thresholds = { min_age_days: Number(minAge), inactivity_days: Number(inactivity) };
        let redRule: RedDealRule | string = ruleMode;
        if (eventsRule) {
          redRule = { kind: 'activity_inactivity', ...thresholds, event_kind: eventKind, link_mode: linkMode, completed_only: completedOnly };
        } else if (manualRule) {
          redRule = { kind: 'rolling_inactivity', ...thresholds };
        }
        const value = await releaseApi<Preview>('preview', signal, {
          slug, source_sha: sourceSha, class_iri: iri,
          include_activities: activityMode === 'inherit' ? null : activityMode === 'show', project: project.trim() || 'all',
          ...(ruleMode !== 'inherit' && { red_rule: redRule }),
        });
        if (!signal.aborted) setPreview(value);
      })}>Предпросмотр</button>
    </div>}
    {selectedRule && <p className="panel-subtitle">{describeRedDealRule(selectedRule)}</p>}
    {(eventsRule || selectedRule?.kind === 'activity_inactivity') &&
      <p className="panel-subtitle">Проверяется дата создания записи. Для подтверждения отсутствия активности нужна полная история за период.</p>}
    {invalidDays && <p className="panel-subtitle">Укажите возраст от 0 до 365 и простой от 1 до 365 целых суток.</p>}
    {preview && saved && <>
      <h3>Предпросмотр классификации</h3>
      {preview.bundled_metrics && <p className="panel-subtitle">Для сравнения встроенный класс рассчитан тем же способом, что и кандидат.</p>}
      <div className="table-wrap"><table><thead><tr><th>Показатель</th><th>{preview.before_label}</th><th>{preview.candidate_label}</th></tr></thead>
        <tbody>
          {Object.entries(labels).map(([key, label]) => <tr key={key}><th scope="row">{label}</th>
            <td>{formatNumber(preview.before[key as keyof Counts])}</td><td>{formatNumber(preview.after[key as keyof Counts])}</td></tr>)}
          {(preview.before_rule || preview.candidate_rule) && <>
            <tr><th scope="row">Правило красных сделок</th><td>{describeRedDealRule(preview.before_rule)}</td>
              <td>{describeRedDealRule(preview.candidate_rule)}</td></tr>
            <tr><th scope="row">Недостаточно данных для проверки</th>
              <td>{preview.before.red_deals_unknown_count === undefined ? '—' : formatNumber(preview.before.red_deals_unknown_count)}</td>
              <td>{preview.after.red_deals_unknown_count === undefined ? '—' : formatNumber(preview.after.red_deals_unknown_count)}</td></tr>
          </>}
          {(preview.before_rule?.kind === 'activity_inactivity' || preview.candidate_rule?.kind === 'activity_inactivity') &&
            <tr><th scope="row">Полнота истории CRM Activity за период</th>
              {[preview.before_activity_coverage_verified, preview.candidate_activity_coverage_verified].map((value, index) =>
                <td key={index}>{value == null ? '—' : value ? 'Подтверждена' : 'Не подтверждена'}</td>)}
            </tr>}
        </tbody>
      </table></div>
      {preview.added.includes('deals.recent_activities') && <p>Появится таблица последних активностей.</p>}
      {preview.removed.includes('deals.recent_activities') && <p>Таблица последних активностей исчезнет.</p>}
      <DistributionChart buckets={preview.distribution} hidden={preview.after.active_deals === 0}/>
      <p className="panel-subtitle">Предпросмотр действителен до {new Date(preview.expires * 1000).toLocaleTimeString('ru-RU')}.</p>
      <button type="button" className="secondary-button" disabled={busy} onClick={() => {
        if (!window.confirm('Активировать эту классификацию для всех зрителей «Пульса сделок»?')) return;
        void run(async (signal) => {
          await releaseApi('activate', signal, { preview_id: preview.preview_id });
          if (signal.aborted) return;
          setPreview(undefined);
          setFeedback({ text: 'Классификация активирована. Обновите «Пульс сделок».' });
          await refreshHistory(signal);
        });
      }}>Активировать классификацию</button>
    </>}
    {history && <>
      <h3>Выпуски профиля</h3>
      <p>Активный профиль · {active?.label ?? 'Профиль из сборки'}</p>
      {active?.slug === slug && sourceSha && <p className="panel-subtitle">{active.sha === sourceSha ?
        'Классификация использует открытую сохранённую ревизию.' :
        'Классификация использует предыдущую ревизию этого файла. Запустите предпросмотр, чтобы выпустить сохранённые изменения.'}</p>}
      {!!history.history.length && <ul>{history.history.map((release, index) => <li key={release.id}>
        {release.label ?? 'Профиль из сборки'} · {new Date(release.current_at * 1000).toLocaleString('ru-RU')}
        {index > 0 && <button type="button" className="secondary-button" disabled={busy}
          onClick={() => restore(release.id, release.label ?? 'Профиль из сборки')}>Вернуть выпуск</button>}
      </li>)}</ul>}
      {active?.slug && <button type="button" className="secondary-button" disabled={busy}
        onClick={() => restore('bundled', 'Профиль из сборки')}>Вернуть профиль из сборки</button>}
    </>}
    {feedback && <p role={feedback.error ? 'alert' : 'status'}>{feedback.text}</p>}
  </section>;

  function restore(target: string, name: string) {
    if (!history || !window.confirm(`Вернуть «${name}» для всех зрителей дашборда?`)) return;
    void run(async (signal) => {
      await releaseApi('rollback', signal, { target, expected_release: history.active_release });
      if (signal.aborted) return;
      setPreview(undefined);
      setFeedback({ text: 'Профиль восстановлен. Обновите «Пульс сделок».' });
      await refreshHistory(signal);
    });
  }
}

const leadLabels = {
  created_1d: 'Поступило за день', created_7d: 'Поступило за 7 дней', created_30d: 'Поступило за 30 дней',
  average_response_minutes: 'Средняя реакция за 30 дней', sla_met_count: 'Успели в срок',
  sla_eligible_count: 'Лидов с истёкшим сроком SLA', sla_unknown_count: 'Лидов с неопределённым SLA',
  sla_ratio: 'Доля ответов в срок', red_rows: 'Строк в красной очереди (до 10)',
  red_count: 'Подтверждённых красных лидов', red_unknown_count: 'Кандидатов с неполными данными для очереди',
  conversion_sample_size: 'Конверсий в последней точке тренда', average_conversion_minutes: 'Средняя конверсия в последней точке',
} as const;
const employeeLabels = {
  portfolio_rows: 'Строк в таблице портфелей (до 20)', active_deals: 'Сделок в показанных портфелях',
  activities_24h: 'Активностей за 24 часа в показанных портфелях', activities_7d: 'Активностей за 7 дней в показанных портфелях',
  activities_30d: 'Активностей за 30 дней в показанных портфелях', inactive_deals_7d: 'Сделок без активности за 7 дней',
  journal_employees: 'Сотрудников в фильтре журнала', journal_rows: 'Строк в журнале (до 10)',
  trend_employees: 'Сотрудников в фильтре графика', response_sample_size: 'Лидов в последней точке реакции',
  conversion_sample_size: 'Конверсий в последней точке', average_response_minutes: 'Средняя реакция в последней точке',
  average_conversion_minutes: 'Средняя конверсия в последней точке',
} as const;
const leadRoles = [
  ['reportable_lead', 'lead_class_iri', 'Класс лидов'],
  ['conversion_deal', 'conversion_class_iri', 'Класс сделок для конверсии'],
] as const;
const employeeRoles = [
  ['reportable_user', 'user_class_iri', 'Класс сотрудников'],
  ['portfolio_deal', 'portfolio_class_iri', 'Класс портфельных сделок'],
  ['reportable_lead', 'lead_class_iri', 'Класс лидов для графика'],
  ['conversion_deal', 'conversion_class_iri', 'Класс сделок для графика конверсии'],
] as const;
type RoleName = (typeof employeeRoles)[number][0];
type ResponseChoice = Choice & { rule: LeadResponseRule };
type RoleChoices = Record<RoleName, Choice[]> & { response_rules?: ResponseChoice[]; response_issues?: DefinitionIssue[] };
type RolePreview = {
  preview_id: string; expires: number; before: Record<string, number | null>; after: Record<string, number | null>;
  before_classes: Record<RoleName, Choice>; candidate_classes: Record<RoleName, Choice>;
  before_response_rule?: LeadResponseRule | null; candidate_response_rule?: LeadResponseRule | null;
};

const weekdays = ['Понедельник', 'Вторник', 'Среда', 'Четверг', 'Пятница', 'Суббота', 'Воскресенье'];
const slaPercent = new Intl.NumberFormat('ru-RU', { style: 'percent', maximumFractionDigits: 1 });

function WorkCalendarDetails({ calendar }: { calendar?: LeadWorkCalendar }) {
  if (!calendar) return null;
  return <details>
    <summary>Рабочий календарь</summary>
    <ul>{weekdays.map((day, index) => {
      const hours = calendar.intervals.filter((item) => item.weekday === index + 1)
        .map(({ start, end }) => `${start}–${end}`).join(', ');
      return <li key={day}>{day} · {hours || 'выходной'}</li>;
    })}</ul>
    {!!calendar.holidays.length && <p>Праздничные даты · {calendar.holidays.join(', ')}</p>}
  </details>;
}

type SlaPoint = {
  date: string; sla_ratio: number | null; sla_met_count: number; sla_unknown_count: number;
  sla_eligible_count: number; average_response_minutes: number | null; response_sample_size: number;
};
type SlaComparison = {
  as_of: string; cohort: Choice; activity_coverage: { from: string; through: string } | null;
  series: [{ rule: LeadResponseRule; standard: boolean; trend: SlaPoint[] },
    { rule: LeadResponseRule; standard: boolean; trend: SlaPoint[] }];
};

function LeadSlaComparison({ history, busy, run }: {
  history: History; busy: boolean; run: (action: (signal: AbortSignal) => Promise<void>) => Promise<void>;
}) {
  const [first, setFirst] = useState('');
  const [second, setSecond] = useState('');
  const latestDay = new Date(Date.now() - 86400000).toISOString().slice(0, 10);
  const [day, setDay] = useState(latestDay);
  const [result, setResult] = useState<SlaComparison>();
  const options = new Map(history.history.map((release) => [release.id,
    `${release.label ?? 'Профиль из сборки'} · ${new Date(release.current_at * 1000).toLocaleString('ru-RU')} · ${release.id.slice(0, 8)}`]));
  options.set('bundled', 'Профиль из сборки');
  const firstRelease = options.has(first) ? first : history.active_release;
  const secondRelease = options.has(second) ? second : Array.from(options.keys()).find((id) => id !== firstRelease) ?? '';
  const roles = ['Основной выпуск', 'Второй выпуск'];
  const formatSlaRatio = (value: number | null) => value === null ? 'Нет данных' : slaPercent.format(value);

  if (options.size < 2) return null;
  return <section aria-labelledby="lead-sla-comparison-title">
    <h3 id="lead-sla-comparison-title">Сравнение версий SLA</h3>
    <p className="panel-subtitle">Обе формулы считаются для класса лидов основного выпуска. Дедлайны каждой формулы определяют,
      сколько лидов войдёт в расчёт доли.</p>
    <div className="header-actions">
      <label>Основной выпуск <select value={firstRelease} disabled={busy}
        onChange={(event) => { setFirst(event.target.value); setResult(undefined); }}>
        {[...options].map(([id, label]) => <option key={id} value={id}>{label}</option>)}
      </select></label>
      <label>Второй выпуск <select value={secondRelease} disabled={busy}
        onChange={(event) => { setSecond(event.target.value); setResult(undefined); }}>
        {[...options].map(([id, label]) => <option key={id} value={id}>{label}</option>)}
      </select></label>
      <label>Дата среза (UTC) <input type="date" value={day} max={latestDay} disabled={busy}
        onChange={(event) => { setDay(event.target.value); setResult(undefined); }}/></label>
      <button type="button" className="secondary-button"
        disabled={busy || firstRelease === secondRelease || !isHolidayDate(day) || day > latestDay}
        onClick={() => void run(async (signal) => {
          setResult(undefined);
          const value = await releaseApi<SlaComparison>('compare-sla', signal, {
            first_release: firstRelease, second_release: secondRelease, day,
          }, 'leads');
          if (!signal.aborted) setResult(value);
        })}>Сравнить SLA</button>
    </div>
    {result && <>
      <p>Класс лидов · {result.cohort.label} · Срез на конец {result.as_of.slice(0, 10)} по UTC</p>
      <p className="panel-subtitle">Для пересчёта используются события до даты среза и значения полей CRM, доступные сейчас.
        {result.activity_coverage ? ` Покрытие активностей по манифесту · ${result.activity_coverage.from} — ${result.activity_coverage.through}.`
          : ' Подтверждённое покрытие активностей отсутствует. Сравнение показывает найденные реакции и число неизвестных исходов.'}</p>
      {result.series.some(({ standard }) => standard) && <p className="panel-subtitle">
        Штатные два часа пересчитываются по тем же требованиям к полноте данных, что пользовательское правило.
      </p>}
      <div className="table-wrap"><table>
        <caption>Показатели на дату среза за 30 дней</caption>
        <thead><tr><th scope="col">Показатель</th>{roles.map((role) => <th scope="col" key={role}>{role}</th>)}</tr></thead>
        <tbody>
          <tr><th scope="row">Правило</th>{result.series.map(({ rule }, index) => <td key={roles[index]}>
            {formatNumber(rule.deadline_minutes)} {rule.calendar ? 'раб. мин.' : 'мин.'} · {describeLeadResponse(rule)}
            <WorkCalendarDetails calendar={rule.calendar}/>
          </td>)}</tr>
          {([
            ['Доля реакций в срок', (point: SlaPoint) => formatSlaRatio(point.sla_ratio)],
            ['Подтверждённые реакции в срок', (point: SlaPoint) => formatNumber(point.sla_met_count)],
            ['Лиды с истёкшим сроком', (point: SlaPoint) => formatNumber(point.sla_eligible_count)],
            ['Неизвестный исход SLA', (point: SlaPoint) => formatNumber(point.sla_unknown_count)],
            ['Среднее время реакции', (point: SlaPoint) => formatDuration(point.average_response_minutes)],
            ['Лиды в расчёте среднего', (point: SlaPoint) => formatNumber(point.response_sample_size)],
          ] as const).map(([label, format]) => <tr key={label}>
            <th scope="row">{label}</th>
            {result.series.map(({ trend }, index) => <td key={roles[index]}>{format(trend[trend.length - 1])}</td>)}
          </tr>)}
        </tbody>
      </table></div>
      <details>
        <summary>Тренды доли реакций в срок за 90 дней</summary>
        {result.series.map(({ trend }, index) => <div key={roles[index]}>
          <h4>{roles[index]}</h4>
          <TrendChart id={`sla-comparison-${index}`} label={`Доля реакций в срок · ${roles[index]}`}
            empty="Нет подтверждённых долей за период." ceiling={1} tickLabel={formatSlaRatio}
            points={trend.map((point) => ({ date: point.date, value: point.sla_ratio,
              tooltip: (date) => `${date} · ${formatSlaRatio(point.sla_ratio)} · ${point.sla_met_count} из ${point.sla_eligible_count}` }))}/>
        </div>)}
      </details>
    </>}
  </section>;
}

function RoleReleasePanel({ page, slug, sourceSha, dirty }: ReleaseProps & { page: 'leads' | 'employees' }) {
  const [choices, setChoices] = useState<RoleChoices>();
  const [selected, setSelected] = useState<Partial<Record<RoleName, string>>>({});
  const [category, setCategory] = useState('all');
  const [preview, setPreview] = useState<RolePreview>();
  const [responseMode, setResponseMode] = useState('inherit');
  const [minutes, setMinutes] = useState('120');
  const [responseEvent, setResponseEvent] = useState<LeadResponseRule['event_kind']>('call');
  const [responseLink, setResponseLink] = useState<LeadResponseRule['link_mode']>('owner');
  const [responseDone, setResponseDone] = useState(true);
  const [responseDirection, setResponseDirection] = useState<LeadResponseRule['direction']>('outgoing');
  const [workTime, setWorkTime] = useState(false);
  const [timeZone, setTimeZone] = useState('Europe/Moscow');
  const [workHours, setWorkHours] = useState<string[]>(weekdays.map((_, index) => index < 5 ? '09:00–18:00' : ''));
  const [holidays, setHolidays] = useState('');
  const { history, feedback, setFeedback, busy, run, refreshHistory } = useReleaseWorkflow(page);
  const saved = !!sourceSha && slug.startsWith('dashboard-') && !dirty;
  const active = history?.history[0];
  const roles = page === 'employees' ? employeeRoles : leadRoles;
  const hasResponseRule = !!(preview?.before_response_rule || preview?.candidate_response_rule);
  const metrics = Object.entries(page === 'employees' ? employeeLabels : leadLabels).filter(
    ([key]) => hasResponseRule || !['sla_unknown_count', 'red_count', 'red_unknown_count'].includes(key));
  const title = dashboardTitles[page];
  const manualSla = page === 'leads' && responseMode === 'manual';
  const invalidSla = manualSla && (!/^\d+$/.test(minutes) || Number(minutes) < 1 || Number(minutes) > 10080);
  const calendar: LeadWorkCalendar | undefined = manualSla && workTime ? {
    timezone: timeZone.trim(),
    intervals: workHours.flatMap((hours, index) => hours.trim() ? hours.split(',').map((interval) => {
      const [start, end, extra] = interval.split(/[-–—]/).map((part) => part.trim());
      return { weekday: index + 1, start, end: extra === undefined ? end ?? '' : '' };
    }) : []),
    holidays: holidays.trim().split(/[\s,]+/).filter(Boolean),
  } : undefined;
  const invalidCalendar = calendar && (!calendar.timezone || !calendar.intervals.length ||
    calendar.intervals.length > 56 || calendar.intervals.some(({ start, end }) => !isWorkInterval(start, end)) ||
    calendar.holidays.length > 366 || calendar.holidays.some((day) => !isHolidayDate(day)));
  const selectedSla = choices?.response_rules?.find((item) => item.iri === responseMode)?.rule;
  const classLabels = (classes: RolePreview['before_classes']) =>
    roles.map(([role]) => classes[role].label).join(' · ');
  const metric = (key: string, value: number | null) =>
    key.endsWith('_minutes') ? formatDuration(value) : value == null ? '—' :
      key === 'sla_ratio' ? new Intl.NumberFormat('ru-RU', { style: 'percent', maximumFractionDigits: 1 }).format(value) : formatNumber(value);
  const describeSla = (sla?: LeadResponseRule | null) =>
    sla ? `${formatNumber(sla.deadline_minutes)} ${sla.calendar ? 'раб. мин.' : 'мин.'} · ${describeLeadResponse(sla)}`
      : '2 часа · первая CRM Activity по владельцу';

  function commit(action: 'activate' | 'rollback', body: object) {
    if (!window.confirm(action === 'activate' ? `Активировать профиль «${title}» для всех зрителей?` :
      `Восстановить выбранный выпуск «${title}» для всех зрителей?`)) return;
    void run(async (signal) => {
      await releaseApi(action, signal, body, page);
      if (signal.aborted) return;
      setPreview(undefined);
      setFeedback({ text: `Профиль обновлён. Откройте «${title}».` });
      await refreshHistory(signal);
    });
  }

  return <section className="panel ontology-file-panel" aria-labelledby="dashboard-release-title">
    <div className="panel-heading"><div>
      <h2 id="dashboard-release-title" tabIndex={-1}>Классификация дашборда «{title}»</h2>
      <p className="panel-subtitle">{page === 'employees'
        ? 'Класс сотрудников применяется к журналу, портфелям и графику. Выберите классы для портфелей и данных графика.'
        : 'Класс лидов применяется к KPI, очереди и графикам. Класс целевых сделок задаёт выборку для конверсии.'}</p>
    </div></div>
    <div className="header-actions">
      <button type="button" className="secondary-button" disabled={!saved || busy} onClick={() => void run(async (signal) => {
        setPreview(undefined);
        const data = await releaseApi<RoleChoices>('classes', signal, { slug, source_sha: sourceSha }, page);
        if (signal.aborted) return;
        setChoices(data);
        setSelected(Object.fromEntries(roles.map(([role]) => [role, data[role][0]?.iri ?? ''])));
        setResponseMode('inherit');
        await refreshHistory(signal);
      })}>Загрузить классы</button>
      <button type="button" className="secondary-button" disabled={busy} onClick={() => void run(refreshHistory)}>Показать историю выпусков</button>
    </div>
    {choices && <div className="header-actions ontology-actions">
      {roles.map(([role, , label]) => <label key={role}>{label} <select value={selected[role]} disabled={busy || !saved}
        onChange={(event) => { setSelected({ ...selected, [role]: event.target.value }); setPreview(undefined); }}>
        {choices[role].map((item) => <option key={item.iri} value={item.iri}>{item.label}</option>)}
      </select></label>)}
      <label>{page === 'employees' ? 'Код воронки для портфелей и журнала' : 'Код воронки для предпросмотра конверсии'}
        <input value={category} placeholder="all" disabled={busy || !saved}
        onChange={(event) => { setCategory(event.target.value); setPreview(undefined); }}/></label>
      {page === 'leads' && <label>Определение первой реакции и SLA <select value={responseMode} disabled={busy || !saved}
        onChange={(event) => { setResponseMode(event.target.value); setPreview(undefined); }}>
        <option value="inherit">Как в действующем профиле</option>
        <option value="standard">Штатные 2 часа</option>
        <option value="manual">Настроить реакцию и срок</option>
        {choices.response_rules?.map((item) => <option key={item.iri} value={item.iri}>{item.label}</option>)}
      </select></label>}
      {manualSla && <>
        <label>Срок SLA, мин. <input type="number" min={1} max={10080} step={1} value={minutes} disabled={busy || !saved}
          onChange={(event) => { setMinutes(event.target.value); setPreview(undefined); }}/></label>
        <label>Как считать срок <select value={workTime ? 'working' : 'elapsed'} disabled={busy || !saved}
          onChange={(event) => { setWorkTime(event.target.value === 'working'); setPreview(undefined); }}>
          <option value="elapsed">Календарные минуты</option><option value="working">Рабочие минуты</option>
        </select></label>
        <label>Событие реакции <select value={responseEvent} disabled={busy || !saved} onChange={(event) => {
          const value = event.target.value as LeadResponseRule['event_kind'];
          setResponseEvent(value);
          if (value !== 'call') setResponseDirection('any');
          setPreview(undefined);
        }}>
          {Object.entries(eventKinds).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select></label>
        <label>Связь с лидом <select value={responseLink} disabled={busy || !saved}
          onChange={(event) => { setResponseLink(event.target.value as LeadResponseRule['link_mode']); setPreview(undefined); }}>
          {Object.entries(leadActivityLinks).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select></label>
        {responseEvent === 'call' && <label>Направление звонка <select value={responseDirection} disabled={busy || !saved}
          onChange={(event) => { setResponseDirection(event.target.value as LeadResponseRule['direction']); setPreview(undefined); }}>
          {Object.entries(responseDirections).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select></label>}
        <label><input type="checkbox" checked={responseDone} disabled={busy || !saved}
          onChange={(event) => { setResponseDone(event.target.checked); setPreview(undefined); }}/> Только завершённые</label>
      </>}
      {calendar && <fieldset className="sla-calendar" disabled={busy || !saved}>
        <legend>Рабочий календарь</legend>
        <p className="panel-subtitle">Для перерыва укажите несколько интервалов через запятую, например 09:00–13:00, 14:00–18:00.
          Пустое поле означает выходной.</p>
        <label>Часовой пояс <input value={timeZone} maxLength={128} placeholder="Europe/Moscow"
          onChange={(event) => { setTimeZone(event.target.value); setPreview(undefined); }}/></label>
        <div className="sla-week">
          {weekdays.map((day, index) => <label key={day}>{day}
            <input value={workHours[index]} onChange={(event) => {
              const hours = event.target.value;
              setWorkHours((current) => current.map((item, currentIndex) => currentIndex === index ? hours : item));
              setPreview(undefined);
            }}/>
          </label>)}
        </div>
        <label>Праздничные даты <textarea value={holidays} rows={2} placeholder="2027-01-01"
          onChange={(event) => { setHolidays(event.target.value); setPreview(undefined); }}/></label>
        <p className="panel-subtitle">Укажите даты в формате ГГГГ-ММ-ДД. В эти дни часы работы целиком исключаются из расчёта.</p>
      </fieldset>}
      <button type="button" className="secondary-button" disabled={busy || !saved || invalidSla || invalidCalendar || roles.some(([role]) => !selected[role])}
        onClick={() => void run(async (signal) => {
          setPreview(undefined);
          const value = await releaseApi<RolePreview>('preview', signal, {
            slug, source_sha: sourceSha, category: category.trim() || 'all',
            ...Object.fromEntries(roles.map(([role, key]) => [key, selected[role]])),
            ...(page === 'leads' && responseMode !== 'inherit' && { response_rule: manualSla ? {
              deadline_minutes: Number(minutes), event_kind: responseEvent, link_mode: responseLink,
              completed_only: responseDone, direction: responseDirection, ...(calendar && { calendar }),
            } : responseMode }),
          }, page);
          if (!signal.aborted) setPreview(value);
        })}>Предпросмотр</button>
    </div>}
    {invalidSla && <p className="panel-subtitle">Введите целый срок от 1 до 10 080 минут.</p>}
    {invalidCalendar && <p className="panel-subtitle">Проверьте часовой пояс, часы работы и формат праздничных дат.
      Укажите хотя бы один рабочий интервал.</p>}
    {selectedSla && <>
      <p className="panel-subtitle">{describeSla(selectedSla)}</p>
      <WorkCalendarDetails calendar={selectedSla.calendar}/>
    </>}
    {(manualSla || selectedSla) && <p className="panel-subtitle">
      Реакция считается по дате создания записи. Для подтверждения просрочки нужна полная история за срок ответа.
    </p>}
    {!!choices?.response_issues?.length && <ul>
      {choices.response_issues.map(({ label, message }, index) => <li key={index}>{label} · {message}</li>)}
    </ul>}
    {preview && saved && <>
      <h3>Предпросмотр классификации</h3>
      <div className="table-wrap"><table>
        <thead><tr><th>Показатель</th><th>{classLabels(preview.before_classes)}</th><th>{classLabels(preview.candidate_classes)}</th></tr></thead>
        <tbody>{hasResponseRule && <tr><th scope="row">Первая реакция и SLA</th>
          <td>{describeSla(preview.before_response_rule)}<WorkCalendarDetails calendar={preview.before_response_rule?.calendar}/></td>
          <td>{describeSla(preview.candidate_response_rule)}<WorkCalendarDetails calendar={preview.candidate_response_rule?.calendar}/></td></tr>}
          {metrics.map(([key, label]) => <tr key={key}>
          <th scope="row">{label}</th><td>{metric(key, preview.before[key])}</td><td>{metric(key, preview.after[key])}</td>
        </tr>)}</tbody>
      </table></div>
      <p className="panel-subtitle">Предпросмотр действителен до {new Date(preview.expires * 1000).toLocaleTimeString('ru-RU')}.</p>
      <button type="button" className="secondary-button" disabled={busy}
        onClick={() => commit('activate', { preview_id: preview.preview_id })}>Активировать классификацию</button>
    </>}
    {history && <>
      <h3>Выпуски профиля</h3>
      <p>Активный профиль · {active?.label ?? 'Профиль из сборки'}</p>
      {!!history.history.length && <ul>{history.history.map((release, index) => <li key={release.id}>
        {release.label ?? 'Профиль из сборки'} · {new Date(release.current_at * 1000).toLocaleString('ru-RU')}
        {index > 0 && <button type="button" className="secondary-button" disabled={busy}
          onClick={() => commit('rollback', { target: release.id, expected_release: history.active_release })}>Вернуть выпуск</button>}
      </li>)}</ul>}
      {active?.slug && <button type="button" className="secondary-button" disabled={busy}
        onClick={() => commit('rollback', { target: 'bundled', expected_release: history.active_release })}>Вернуть профиль из сборки</button>}
      {page === 'leads' && <LeadSlaComparison key={history.active_release} history={history} busy={busy} run={run}/>}
    </>}
    {feedback && <p role={feedback.error ? 'alert' : 'status'}>{feedback.text}</p>}
  </section>;
}
