import { useEffect, useRef, useState } from 'react';
import { apiJson } from './api';

type Employee = { iri: string; label: string };
type Card = {
  label: string; employee: Employee;
  sources: Array<{ id: string; key?: string; period_origin?: string; period?: { kind: string; days?: number; start?: string; end?: string };
    title: string; revision: string; projection_id?: string; mode?: string; columns: Record<string, string>;
    effective_limit: number; parameters: Record<string, string> }>;
  blocks: Array<{ iri: string; label: string; kind: 'number' | 'table' | 'bar' | 'line'; source_id: string;
    value_column?: string; date_column?: string; category_column?: string; row_selection?: string; format?: string;
    columns?: Array<{ column: string; label: string }> }>;
};
type History = {
  employee: Employee; active_release: string; card: Card | null;
  history: Array<{ id: string; current_at: number; label: string | null }>;
};
type Preview = { preview_id: string; card: Card; previous_card: Card | null };
const kinds = { number: 'Число', table: 'Таблица', bar: 'Диаграмма', line: 'График' };

function CardSummary({ card }: { card: Card }) {
  return <>
    <h3>{card.label}</h3>
    <p>{card.employee.label} · <code>{card.employee.iri}</code></p>
    <ol>{card.blocks.map((block) =>
      <li key={block.iri}>{block.label} · {kinds[block.kind]} · <code>{block.source_id}</code>
        <div>{block.columns ? block.columns.map(({ column, label }) => `${label} (${column})`).join(', ') :
          [block.value_column, block.date_column, block.category_column,
            block.row_selection === 'latest_date' ? 'за последнюю дату' : block.row_selection === 'single_value' ? 'одна строка' : '',
            block.format === 'integer' ? 'целое число' : block.format === 'minutes' ? 'минуты' : ''].filter(Boolean).join(' · ')}</div>
      </li>)}</ol>
    <ul>{card.sources.map((source) => <li key={source.key ?? source.id}>
      {source.title} · <code>{source.id}</code> · версия <code>{source.revision.slice(0, 12)}</code> · до {source.effective_limit} строк
      <div>{Object.entries(source.columns).map(([name, type]) => `${name} (${type})`).join(', ')}</div>
      {source.mode === 'repository' && <div>Используется RDF-подключение приложения. Область данных закрепляется автоматически.</div>}
      {source.period && <div>{source.period.kind === 'relative' ? `Последние ${source.period.days} дней` :
        `С ${source.period.start} до ${source.period.end} (конец не включён)`}</div>}
      {source.period_origin === 'query' && <div>Период, записанный в запросе, заменяется периодом из TTL карточки.</div>}
      {source.parameters.employee_id && <div><code>employee_id</code> берётся из карточки сотрудника.</div>}
      {source.projection_id && <details><summary>Идентификатор проекции</summary>
        <code>{source.projection_id}</code>
      </details>}
    </li>)}</ul>
  </>;
}

export function EmployeeCardReleasePanel({ slug, sourceSha, dirty }: {
  slug: string; sourceSha: string | null; dirty: boolean;
}) {
  const [history, setHistory] = useState<History>();
  const [preview, setPreview] = useState<Preview>();
  const [notice, setNotice] = useState<{ text: string; error?: boolean }>();
  const [busy, setBusy] = useState(false);
  const request = useRef<AbortController | null>(null);
  const saved = !!sourceSha && !dirty;
  useEffect(() => () => request.current?.abort(), []);

  function call<T>(action: string, signal: AbortSignal, extra: object = {}) {
    return apiJson<T>(`/api/dashboard-classifications/employee-card-${action}`, {
      method: 'POST', signal, headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ slug, source_sha: sourceSha, ...extra }),
    });
  }

  async function run(action: 'preview' | 'history' | 'activate' | 'rollback', extra?: object) {
    if (!saved || request.current) return;
    const controller = new AbortController();
    const { signal } = controller;
    request.current = controller;
    setBusy(true);
    setNotice(undefined);
    if (action !== 'history') setPreview(undefined);
    try {
      if (action === 'preview') {
        const result = await call<Preview>(action, signal);
        if (!signal.aborted) setPreview(result);
      } else {
        if (action !== 'history') {
          await call(action, signal, extra);
          if (!signal.aborted) setNotice({ text: action === 'activate' ? 'Карточка опубликована.' : 'Выпуск карточки восстановлен.' });
        }
        const result = await call<History>('history', signal);
        if (!signal.aborted) setHistory(result);
      }
    } catch (error) {
      if (!signal.aborted) setNotice({ text: error instanceof Error ? error.message : 'Операция с карточкой не выполнена.', error: true });
    } finally {
      if (!signal.aborted) setBusy(false);
      request.current = null;
    }
  }

  return <section className="panel ontology-file-panel" aria-labelledby="dashboard-release-title">
    <div className="panel-heading"><div>
      <h2 id="dashboard-release-title" tabIndex={-1}>Выпуск карточки сотрудника</h2>
      <p className="panel-subtitle">Предпросмотр проверяет сотрудника, блоки и версии запросов из сохранённого Turtle.</p>
    </div></div>
    <div className="header-actions">
      <button className="secondary-button" type="button" disabled={!saved || busy}
        onClick={() => void run('preview')}>Предпросмотр карточки</button>
      <button className="secondary-button" type="button" disabled={!saved || busy}
        onClick={() => void run('history')}>История карточки</button>
    </div>
    {notice && <p role={notice.error ? 'alert' : 'status'} className={notice.error ? 'error-banner' : 'panel-subtitle'}>{notice.text}</p>}
    {saved && preview && <div>
      {preview.previous_card && <details>
        <summary>Сравнить с текущим выпуском</summary>
        <CardSummary card={preview.previous_card}/>
      </details>}
      <h3>Предлагаемый выпуск</h3>
      <CardSummary card={preview.card}/>
      <button className="refresh" type="button" disabled={busy}
        onClick={() => void run('activate', { preview_id: preview.preview_id })}>Опубликовать карточку</button>
    </div>}
    {saved && history && <div>
      <h3>История · {history.employee.label}</h3>
      {history.card ? <CardSummary card={history.card}/> : <p className="panel-subtitle">Активной карточки нет.</p>}
      <ul>{history.history.map((release) => <li key={release.id}>
        {release.label ?? 'Без карточки'} · {new Date(release.current_at * 1000).toLocaleString()}
        {release.id === history.active_release ? ' · активный выпуск' :
          <button type="button" className="secondary-button" disabled={busy}
            onClick={() => void run('rollback', { target: release.id, expected_release: history.active_release })}>Восстановить выпуск</button>}
      </li>)}</ul>
      {history.card && <button type="button" className="secondary-button" disabled={busy}
        onClick={() => void run('rollback', { target: 'bundled', expected_release: history.active_release })}>Вернуться к состоянию без карточки</button>}
    </div>}
  </section>;
}
