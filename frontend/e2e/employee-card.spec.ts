import { expect, test } from '@playwright/test';

test('employee card loads a single data response and displays each block independently', async ({ page }) => {
  const uri = 'https://example.org/bitrix24/user/42';
  const release = 'a'.repeat(64);
  const schema = {
    label: 'Карточка активности', employee: { iri: uri, label: 'Анна Иванова' },
    card_release: release, profile_generation: 0,
    blocks: [{ iri: 'urn:number', kind: 'number', label: 'За последнюю дату', format: 'minutes' },
      { iri: 'urn:empty-number', kind: 'number', label: 'Период без реакций', format: 'minutes' },
      { iri: 'urn:table', kind: 'table', label: 'По дням', columns: [{ column: 'day', label: 'Дата' },
        { column: 'subject', label: 'Тема' }, { column: 'leadTitle', label: 'Лид' }] },
      { iri: 'urn:trend', kind: 'line', label: 'Динамика' },
      { iri: 'urn:other', kind: 'table', label: 'Сделки', columns: [] }],
  };
  let schemas = 0;
  let loads = 0;
  let outdated = false;
  await page.route('**/api/dashboard-schema?page=employees', route => route.fulfill({ json: {
    schema_version: 1, page: 'employees', generation: 0, employee_cards_enabled: true,
  } }));
  await page.route('**/api/employee-portfolio?*', route => {
    expect(new URL(route.request().url()).searchParams.get('generation')).toBe('0');
    return route.fulfill({ json: {
      available: true, backend: 'graphdb', categories: [], employees: [
        { uri, name: 'Анна Иванова', card_available: true },
        { uri: 'https://example.org/bitrix24/user/73', name: 'Мария Петрова' },
      ],
    } });
  });
  await page.route('**/api/employee-recent-activities?*', route => route.fulfill({ json: { employees: [], activities: [] } }));
  await page.route('**/api/lead-employee-pulse?*', route => route.fulfill({ json: { employees: [], employee_trend: [] } }));
  await page.route('**/api/view-state?*', route => route.fulfill({ json: {
    available: true, active_situations: [], categories: [], view_profile: { block_order: [], highlights: [] },
  } }));
  await page.route('**/api/employee-cards/42/schema', route => {
    schemas++;
    return route.fulfill({ json: schema });
  });
  await page.route('**/api/employee-cards/42/data', route => {
    expect(route.request().postDataJSON()).toEqual({ card_release: release, profile_generation: 0 });
    loads++;
    if (outdated) {
      outdated = false;
      return route.fulfill({ status: 409, json: { error: 'Выпуск изменился' } });
    }
    return route.fulfill({ json: { card_release: release, profile_generation: 0, as_of: '2026-12-07T12:00:00Z',
      blocks: [{ iri: 'urn:number', status: 'ok', data: { value: 0, date: '2026-12-07' } },
        { iri: 'urn:empty-number', status: 'empty' },
        { iri: 'urn:table', status: 'ok', data: [['2026-12-07', '<img src=x onerror=alert(1)>', 'Лид Шульгина'],
          ['2026-12-06', '', '']], truncated: true },
        { iri: 'urn:trend', status: 'ok', data: [{ label: '2026-12-04', value: 12 }, { label: '2026-12-07', value: 15 }] },
        { iri: 'urn:other', status: 'source_unavailable' }],
    } });
  });

  await page.goto('/employees');
  const open = page.getByRole('button', { name: 'Открыть карточку · Анна Иванова' });
  await expect(open).toBeVisible();
  await expect(page.getByRole('button', { name: 'Открыть карточку · Мария Петрова' })).toHaveCount(0);
  expect(schemas).toBe(0);
  expect(loads).toBe(0);
  await open.click();
  const card = page.getByRole('region', { name: 'Карточка активности' });
  await expect(card).toBeVisible();
  await expect(card.locator('.employee-card-number')).toHaveText('0');
  await expect(card.getByText('мин.', { exact: true })).toBeVisible();
  await expect(card.getByText('Нет доступных данных', { exact: true })).toBeVisible();
  await expect(card.getByRole('table', { name: 'По дням' }).getByText('2026-12-07')).toBeVisible();
  await expect(card.getByText('Лид Шульгина', { exact: true })).toBeVisible();
  await expect(card.getByText('<img src=x onerror=alert(1)>', { exact: true })).toBeVisible();
  await expect(card.getByRole('table', { name: 'По дням' }).locator('img')).toHaveCount(0);
  await expect(card.getByText('Показана часть результата')).toBeVisible();
  await expect(card.getByRole('img', { name: 'Динамика' })).toBeVisible();
  await expect(card.locator('.employee-conversion-line')).toHaveCount(0);
  await expect(card.getByText('Источник недоступен')).toBeVisible();
  expect(schemas).toBe(1);
  expect(loads).toBe(1);
  outdated = true;
  await card.getByRole('button', { name: 'Обновить карточку' }).click();
  await expect.poll(() => loads).toBe(3);
  await expect(card).toBeVisible();
  expect(schemas).toBe(3);
  expect(loads).toBe(3);
  await card.getByRole('button', { name: 'Закрыть карточку' }).click();
  await expect(card).toHaveCount(0);
  await expect(open).toBeFocused();
});
