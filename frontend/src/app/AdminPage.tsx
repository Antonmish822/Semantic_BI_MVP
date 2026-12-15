import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { ApiError, apiJson } from './api';
import { DashboardHeader } from './DashboardChrome';

type Role = 'user' | 'admin';
type User = { email: string; role: Role; bootstrap: boolean };
const roleLabels: Record<Role, string> = { user: 'Пользователь', admin: 'Администратор' };
const endpoint = '/api/admin/users';

export function AdminPage() {
  const [users, setUsers] = useState<User[] | null>(null);
  const [email, setEmail] = useState('');
  const [role, setRole] = useState<Role>('user');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [status, setStatus] = useState<number>();
  const load = useCallback(async () => {
    const result = await apiJson<{ users: User[] }>(endpoint, { credentials: 'same-origin' });
    setUsers(result.users);
  }, []);

  function report(cause: unknown) {
    const code = cause instanceof ApiError ? cause.status : undefined;
    setStatus(code);
    if (code === 401 || code === 403) setUsers(null);
    const messages: Record<number, string> = {
      401: 'Сессия завершена. Войдите снова.',
      403: 'Недостаточно прав или запрос отклонён.',
      409: 'Этот email уже добавлен.',
      503: 'Сервис авторизации недоступен.',
    };
    setError((code && messages[code]) || (cause instanceof Error ? cause.message : 'Не удалось выполнить запрос.'));
  }
  useEffect(() => { void load().catch(report); }, [load]);

  async function change(url: string, method: string, body?: object) {
    setBusy(true);
    setError('');
    setStatus(undefined);
    try {
      await apiJson(url, { method, credentials: 'same-origin',
        ...(body ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}) });
      if (method === 'POST') { setEmail(''); setRole('user'); }
      await load();
    } catch (cause) { report(cause); }
    finally { setBusy(false); }
  }
  function add(event: FormEvent) {
    event.preventDefault();
    void change(endpoint, 'POST', { email, role });
  }

  return <main className="admin-page">
    <DashboardHeader title="Администрирование"/>
    <section className="admin-content" aria-label="Доступ пользователей">
      <h2>Доступ по email</h2>
      {error && <div role="alert" className="admin-error">{error}
        {status === 401 && <> <a href="/auth/login?next=/admin">Войти снова</a></>}
        {status === 403 && <> <a href="/">На главную</a></>}
        <button type="button" className="secondary-button" disabled={busy} onClick={() => {
          setError(''); setStatus(undefined); void load().catch(report);
        }}>Повторить загрузку</button>
      </div>}
      {users === null && !error && <p role="status">Загрузка…</p>}
      {users && <>
        <form className="admin-form" onSubmit={add}>
          <label>Email<input type="email" required value={email} onChange={event => setEmail(event.target.value)} /></label>
          <label>Роль<select value={role} onChange={event => setRole(event.target.value as Role)}>
            <option value="user">{roleLabels.user}</option><option value="admin">{roleLabels.admin}</option>
          </select></label>
          <button type="submit" className="secondary-button" disabled={busy}>Добавить</button>
        </form>
        <div className="admin-list">
          {users.map(user => <div className="admin-row" key={user.email}>
            <div><strong>{user.email}</strong>{user.bootstrap && <small>Первый администратор · управляется конфигурацией</small>}</div>
            {user.bootstrap ? <span>{roleLabels.admin}</span> : <>
              <select aria-label={'Роль для ' + user.email} value={user.role} disabled={busy}
                onChange={event => void change(endpoint + '/' + encodeURIComponent(user.email), 'PATCH', { role: event.target.value })}>
                <option value="user">{roleLabels.user}</option><option value="admin">{roleLabels.admin}</option>
              </select>
              <button type="button" className="secondary-button" disabled={busy} onClick={() => {
                if (window.confirm('Отозвать доступ для ' + user.email + '?')) {
                  void change(endpoint + '/' + encodeURIComponent(user.email), 'DELETE');
                }
              }}>Удалить</button>
            </>}
          </div>)}
        </div>
      </>}
    </section>
  </main>;
}
