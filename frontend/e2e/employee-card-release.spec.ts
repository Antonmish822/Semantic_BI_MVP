import { expect, test } from '@playwright/test';

test('ontology editor previews a saved employee card and publishes the pinned request', async ({ page }) => {
  const slug = 'dashboard-employee-42';
  const sha = 'a'.repeat(64);
  const preview = 'b'.repeat(64);
  const release = 'c'.repeat(64);
  const source = 'd'.repeat(32);
  const employee = { iri: 'https://example.org/bitrix24/user/42', label: 'Анна Иванова' };
  const card = { label: 'Активности', employee,
    blocks: [{ iri: 'urn:block', kind: 'number', label: 'Количество активностей', source_id: source },
      { iri: 'urn:response', kind: 'number', label: 'Средняя реакция', source_id: 'f'.repeat(32), format: 'minutes' }],
    sources: [{ id: source, title: 'Счётчик активностей', revision: 'e'.repeat(64), columns: { count: 'integer' },
      parameters: { employee_id: 'employee_id' }, effective_limit: 100 },
      { id: 'f'.repeat(32), title: 'Средняя реакция', revision: 'e'.repeat(64), columns: { response_minutes: 'number' },
        parameters: { date_from: 'dateTime', date_to: 'dateTime' }, effective_limit: 1,
        mode: 'repository', period_origin: 'query', period: { kind: 'relative', days: 10 } }],
  };
  let published = false;
  let assistantRequests = 0;
  await page.route('**/api/ontologies', route => route.fulfill({ json: {
    admin_enabled: true, dashboard_releases_enabled: true, employee_card_releases_enabled: true,
    ontologies: [{ slug, filename: `${slug}.ttl` }],
  } }));
  await page.route(`**/api/ontologies/${slug}`, route => route.fulfill({ json: {
    slug, filename: `${slug}.ttl`, sha256: sha, text: '# Saved definitions',
  } }));
  await page.route('**/api/ontologies/quarantine', route => route.fulfill({ json: { items: [] } }));
  await page.route('**/api/ontology-assistant/config', route => route.fulfill({ json: { enabled: true } }));
  await page.route('**/api/ontology-assistant/suggest', route => {
    assistantRequests++;
    return route.fulfill({ status: 500, json: {} });
  });
  await page.route('**/api/dashboard-classifications/employee-card-*', route => {
    const body = route.request().postDataJSON();
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith('-preview')) {
      expect(body).toEqual({ slug, source_sha: sha });
      return route.fulfill({ json: { preview_id: preview, card } });
    }
    if (path.endsWith('-activate')) {
      expect(body).toEqual({ slug, source_sha: sha, preview_id: preview });
      published = true;
      return route.fulfill({ json: { release_id: release } });
    }
    expect(path.endsWith('-history')).toBe(true);
    return route.fulfill({ json: { employee, card: published ? card : null,
      active_release: published ? release : 'bundled',
      history: published ? [{ id: release, label: card.label, current_at: 1700000000 }] : [],
    } });
  });
  await page.goto('/tools/ontology');
  await page.getByRole('button', { name: `${slug}.ttl` }).click();
  await page.getByRole('button', { name: 'Создать карточку сотрудника' }).click();
  await expect(page.locator('#assistant-prompt')).toHaveValue(/Сотрудник и ID запроса/);
  expect(assistantRequests).toBe(0);
  await page.getByRole('button', { name: 'Предпросмотр карточки' }).click();
  await expect(page.getByText('Количество активностей', { exact: false })).toBeVisible();
  await expect(page.getByText('count (integer)', { exact: true })).toBeVisible();
  await expect(page.getByText('Последние 10 дней', { exact: true })).toBeVisible();
  await expect(page.getByText('Период, записанный в запросе, заменяется периодом из TTL карточки.')).toBeVisible();
  await page.getByRole('button', { name: 'Опубликовать карточку' }).click();
  await expect(page.getByText('Карточка опубликована.')).toBeVisible();
  await expect(page.getByText(/активный выпуск/)).toBeVisible();
  await page.getByRole('textbox', { name: 'Редактор Turtle' }).fill('# Draft changes');
  await expect(page.getByRole('button', { name: 'Предпросмотр карточки' })).toBeDisabled();
});
