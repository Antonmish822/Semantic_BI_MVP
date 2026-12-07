import { useEffect, useState } from 'react';
import { ApiError, apiJson } from './api';
import { TableDownloads } from './TableDownloads';

export type ResultTable = { columns: string[]; rows: string[][] };

export function ChatResultTable({ initial, resultRef, onError }: {
  initial?: ResultTable; resultRef?: string; onError: (message: string) => void;
}) {
  const [table, setTable] = useState(initial);
  const [error, setError] = useState('');
  const [expired, setExpired] = useState(false);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    if (initial || !resultRef) return;
    const controller = new AbortController();
    apiJson<ResultTable>('/api/agent/result', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ result_ref: resultRef }), signal: controller.signal,
    }).then((snapshot) => {
      if (!controller.signal.aborted) setTable(snapshot);
    }).catch((cause) => {
      if (controller.signal.aborted) return;
      if (cause instanceof ApiError && cause.status === 404) {
        setExpired(true);
        setError('Сохранённая таблица недоступна. Чтобы получить актуальные данные, задайте вопрос ещё раз.');
      } else {
        setError(cause instanceof Error ? cause.message : 'Не удалось загрузить таблицу.');
      }
    });
    return () => controller.abort();
  }, [initial, resultRef, attempt]);

  if (!table) return <div role="status">{error || 'Загружаю таблицу…'}{' '}
    {error && !expired && <button type="button" className="secondary-button" onClick={() => {
      setError('');
      setAttempt(n => n + 1);
    }}>Повторить загрузку таблицы</button>}
  </div>;
  if (!table.rows.length) return null;
  return <TableDownloads prefix="agent-result" onError={onError}>
    <thead><tr>{table.columns.map((column) => <th key={column}>{column}</th>)}</tr></thead>
    <tbody>{table.rows.map((row, i) => <tr key={i}>
      {row.map((cell, j) => <td data-t="s" key={j}>{cell}</td>)}
    </tr>)}</tbody>
  </TableDownloads>;
}
