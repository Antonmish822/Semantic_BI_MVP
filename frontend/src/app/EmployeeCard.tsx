import { useEffect, useRef, useState } from 'react';
import { ApiError, apiJson } from './api';
import { useApiRequest } from './useApiRequest';

type CardBlock = { iri: string; label: string } & (
  { kind: 'number'; format?: 'integer' | 'minutes' } |
  { kind: 'table'; columns: Array<{ column: string; label: string }> } |
  { kind: 'bar' | 'line' }
);
type Point = { label: string; value: number };
type State = { iri: string; truncated?: boolean } & (
  { status: 'ok'; data: { value: number; date?: string } | Array<Array<string | number>> | Point[] } |
  { status: 'empty' | 'incompatible' | 'source_unavailable' }
);
type Schema = { label: string; employee: { label: string }; card_release: string; profile_generation: string | number;
  blocks: CardBlock[] };
type Data = Pick<Schema, 'card_release' | 'profile_generation'> & { as_of: string; blocks: State[] };
const number = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 3 });
const humanDay = (day: string) => day.split('-').reverse().join('.');
const messages = {
  empty: 'Нет доступных данных',
  incompatible: 'Результат не соответствует настройкам блока',
  source_unavailable: 'Источник недоступен',
} as const;

async function readCard(id: string, signal: AbortSignal) {
  const url = `/api/employee-cards/${encodeURIComponent(id)}`;
  const schema = await apiJson<Schema>(url + '/schema', { signal, cache: 'no-store' });
  const { card_release, profile_generation } = schema;
  const data = await apiJson<Data>(url + '/data', {
    method: 'POST', signal, cache: 'no-store', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ card_release, profile_generation }),
  });
  if (data.card_release !== card_release || data.profile_generation !== profile_generation) {
    throw new Error('Выпуск изменился. Обновите карточку.');
  }
  return { schema, data };
}

async function loadCard(id: string, signal: AbortSignal) {
  try {
    return await readCard(id, signal);
  } catch (error) {
    if (!signal.aborted && error instanceof ApiError && error.status === 409) {
      return readCard(id, signal);
    }
    throw error;
  }
}

function DateChart({ points, label }: { points: Point[]; label: string }) {
  const days = points.map((point) => Date.parse(`${point.label}T00:00:00Z`) / 86400000);
  const start = days[0];
  const span = Math.max(1, days[days.length - 1] - start);
  const low = Math.min(0, ...points.map((point) => point.value));
  const high = Math.max(1, ...points.map((point) => point.value));
  const positions = points.map((point, index) => ({
    x: 70 + 610 * (days[index] - start) / span,
    y: 120 - 100 * (point.value - low) / (high - low),
  }));
  return <>
    <svg className="employee-card-chart" viewBox="0 0 710 158" role="img" aria-label={label}>
      <line className="chart-gridline" x1={70} x2={680} y1={120} y2={120}/>
      <text className="chart-axis-label" x={64} y={24} textAnchor="end">{number.format(high)}</text>
      <text className="chart-axis-label" x={64} y={124} textAnchor="end">{number.format(low)}</text>
      {positions.map(({ x, y }, index) => {
        const previous = positions[index - 1];
        const point = points[index];
        return <g key={point.label}>
          {previous && days[index] - days[index - 1] === 1 &&
            <line className="employee-conversion-line" x1={previous.x} y1={previous.y} x2={x} y2={y}/>}
          <circle className="employee-conversion-point" cx={x} cy={y} r={4}>
            <title>{humanDay(point.label)} · {number.format(point.value)}</title>
          </circle>
        </g>;
      })}
      <text className="chart-axis-label" x={70} y={145}>{humanDay(points[0].label)}</text>
      {points.length > 1 && <text className="chart-axis-label" x={680} y={145} textAnchor="end">
        {humanDay(points[points.length - 1].label)}
      </text>}
    </svg>
    <details><summary>Значения графика</summary>
      <ul>{points.map((point) => <li key={point.label}>{humanDay(point.label)} · {number.format(point.value)}</li>)}</ul>
    </details>
  </>;
}

function BlockContent({ block, result }: { block: CardBlock; result?: State }) {
  if (!result || result.status !== 'ok') return <p className="empty-state">{result ? messages[result.status] : messages.source_unavailable}</p>;
  if (block.kind === 'number') {
    const value = result.data as { value: number; date?: string };
    return <p><strong className="employee-card-number">{number.format(value.value)}</strong>
      {block.format === 'minutes' && <span> мин.</span>}
      {value.date && <span> · {humanDay(value.date)}</span>}</p>;
  }
  if (block.kind === 'table') return <div className="table-wrap">
    <table aria-label={block.label}><thead><tr>{block.columns.map((col) => <th scope="col" key={col.column}>{col.label}</th>)}</tr></thead>
      <tbody>{(result.data as Array<Array<string | number>>).map((row, index) =>
        <tr key={index}>{row.map((cell, col) => <td key={block.columns[col].column}>
          {typeof cell === 'number' ? number.format(cell) : cell}</td>)}</tr>)}</tbody>
    </table>
  </div>;
  const points = result.data as Point[];
  if (block.kind === 'line') return <DateChart points={points} label={block.label}/>;
  const max = Math.max(1, ...points.map((point) => Math.abs(point.value)));
  return <ul className="employee-card-bars">
    {points.map(({ label, value }) => <li key={label}>
      <span>{label}</span><meter aria-label={label} min={0} max={max} value={Math.abs(value)}/>
      <strong>{number.format(value)}</strong>
    </li>)}
  </ul>;
}

export function EmployeeCard({ employeeId, close }: { employeeId: string; close: () => void }) {
  const [revision, setRevision] = useState(0);
  const request = useApiRequest(employeeId, loadCard, revision);
  const title = useRef<HTMLHeadingElement>(null);
  useEffect(() => { title.current?.focus(); }, [employeeId]);
  const data = request.status === 'success' ? request.data : undefined;
  const byBlock = new Map(data?.data.blocks.map((block) => [block.iri, block]));
  return <section className="panel employee-card" aria-labelledby="employee-card-heading">
    <div className="panel-heading">
      <div>
        <h2 id="employee-card-heading" tabIndex={-1} ref={title}>{data ? data.schema.label : 'Карточка сотрудника'}</h2>
        {data && <p className="panel-subtitle">{data.schema.employee.label}</p>}
      </div>
      <div className="header-actions">
        <button type="button" className="secondary-button" disabled={request.status === 'loading'}
          onClick={() => setRevision((value) => value + 1)}>Обновить карточку</button>
        <button type="button" className="secondary-button" onClick={close}>Закрыть карточку</button>
      </div>
    </div>
    {request.status === 'error' && <p role="alert" className="error-banner">{request.error}</p>}
    {(request.status === 'loading' || request.status === 'idle') && <p role="status" className="empty-state">Загружаю карточку…</p>}
    {data && <>
      {data.schema.blocks.map((block) => <section key={block.iri} className="employee-card-block">
        <h3>{block.label}</h3>
        <BlockContent block={block} result={byBlock.get(block.iri)}/>
        {byBlock.get(block.iri)?.truncated && <p className="panel-subtitle">Показана часть результата</p>}
      </section>)}
      <p className="panel-subtitle">Начало чтения · {new Date(data.data.as_of).toLocaleString('ru-RU')}</p>
    </>}
  </section>;
}
