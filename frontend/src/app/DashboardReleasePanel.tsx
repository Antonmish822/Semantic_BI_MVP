import { useEffect, useRef, useState } from 'react';
import { DistributionChart, formatNumber } from './DealsDetails';
import { apiJson, type ActivityDistribution } from './api';
import { activityLinks, describeRedDealRule, eventKinds, type ActivityRedRule, type RedDealRule } from './dashboardSchema';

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
const labels = {
  active_deals: 'Всего активных', red_deals_count: 'Красные сделки',
  created_24h: 'Создано за 24 часа', created_7d: 'Создано за 7 дней', created_30d: 'Создано за 30 дней',
} as const;

function releaseApi<T>(action: string, signal: AbortSignal, body: object = {}) {
  return apiJson<T>(basePath + action, {
    method: 'POST', signal, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
}

export function DashboardReleasePanel({ slug, sourceSha, dirty }: {
  slug: string; sourceSha: string | null; dirty: boolean;
}) {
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
  const [history, setHistory] = useState<History>();
  const [feedback, setFeedback] = useState<{ text: string; error?: boolean }>();
  const [busy, setBusy] = useState(false);
  const lifetime = useRef<AbortController | null>(null);
  const saved = !!sourceSha && slug.startsWith('dashboard-') && !dirty;
  const eventsRule = ruleMode === 'events';
  const manualRule = ruleMode === 'manual' || eventsRule;
  const selectedRule = ruleChoices.find((choice) => choice.iri === ruleMode)?.rule;
  const invalidDays = manualRule && (!/^\d+$/.test(minAge) || Number(minAge) > 365 ||
    !/^\d+$/.test(inactivity) || Number(inactivity) < 1 || Number(inactivity) > 365);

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
    const value = await releaseApi<History>('history', signal);
    if (!signal.aborted) setHistory(value);
  }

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
