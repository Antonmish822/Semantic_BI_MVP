import { expect, test } from '@playwright/test';

test('dashboard loads data, filters a funnel and refreshes it', async ({ page }) => {
  const projects: string[] = [];
  await page.route('**/api/pulse?*', async route => {
    const project = new URL(route.request().url()).searchParams.get('project')!;
    projects.push(project);
    await route.fulfill({ json: {
      available: true, backend: 'graphdb', categories: [{ id: '7', name: 'Продажи' }],
      summary: { active_deals: project === '7' ? 12 : 42, created_24h: 1,
        created_7d: 3, created_30d: 5, red_deals_count: 0 },
    } });
  });
  await page.route('**/api/view-state?*', route => route.fulfill({ json: {
    available: true, active_situations: [], categories: [],
    view_profile: { block_order: [], highlights: [] },
  } }));
  await page.goto('/');
  await expect(page.getByRole('heading', { name: 'Пульс сделок', exact: true })).toBeVisible();
  await expect(page.locator('#active-deals')).toHaveText('42');
  await page.getByRole('combobox', { name: 'Фильтр дашборда по воронке' }).selectOption('7');
  await expect(page.locator('#active-deals')).toHaveText('12');
  await page.getByRole('button', { name: 'Обновить данные' }).click();
  await expect.poll(() => projects.filter(project => project === '7').length).toBe(2);
});

test('chat sends a question, restores the answer after reload and resets it', async ({ page }) => {
  await page.route('**/api/agent/progress?*', route => route.fulfill({ json: { stage: 'done' } }));
  await page.route('**/api/agent/profile', route => route.fulfill({ json: {} }));
  await page.route('**/api/agent', async route => {
    expect(route.request().method()).toBe('POST');
    expect(route.request().postDataJSON().message).toBe('Сколько сделок?');
    await route.fulfill({ json: {
      reply: 'Активных сделок: **42**', session_id: 'e2e-session',
      history: [{ role: 'user', content: 'Сколько сделок?' },
        { role: 'assistant', content: 'Активных сделок: **42**' }],
    } });
  });
  await page.goto('/agent');
  await page.locator('#chat-input').fill('Сколько сделок?');
  await page.getByRole('button', { name: 'Отправить', exact: true }).click();
  await expect(page.locator('.chat-assistant')).toContainText('Активных сделок: 42');
  await page.reload();
  await expect(page.locator('.chat-assistant')).toContainText('Активных сделок: 42');
  await page.getByRole('button', { name: 'Сбросить чат' }).click();
  await page.reload();
  await expect(page.locator('.chat-message')).toHaveCount(0);
});

test('chat shows an API error and re-enables sending', async ({ page }) => {
  await page.route('**/api/agent/progress?*', route => route.fulfill({ json: { stage: 'done' } }));
  await page.route('**/api/agent/profile', route => route.fulfill({ json: {} }));
  await page.route('**/api/agent', route => route.fulfill({ status: 503, json: { error: 'Агент временно недоступен' } }));
  await page.goto('/agent');
  await page.locator('#chat-input').fill('Сколько сделок?');
  await page.getByRole('button', { name: 'Отправить', exact: true }).click();
  await expect(page.getByRole('alert')).toHaveText('Агент временно недоступен');
  await expect(page.getByRole('button', { name: 'Отправить', exact: true })).toBeEnabled();
});

test('theme survives reload', async ({ page }) => {
  await page.goto('/agent');
  const toggle = page.getByRole('switch', { name: 'Светлая тема' });
  await toggle.click();
  await expect(toggle).toBeChecked();
  await page.reload();
  await expect(toggle).toBeChecked();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light');
});

test('query templates can be saved without MCP execution and after a blocked check', async ({ page }) => {
  const template = 'SELECT * WHERE { ?s ?p {{value}} } LIMIT 5';
  const saved: Array<{ title: string; description: string; query: string }> = [];
  let executions = 0;
  await page.addInitScript(({ template }) => {
    localStorage.setItem('agentSavedPrompts', JSON.stringify([{ prompt: 'Запрос агента', sparql: template }]));
    localStorage.setItem('crm-pulse-tools-admin-token', 'e2e-admin-token');
  }, { template });
  await page.route('**/api/agent/query', async route => {
    executions++;
    await route.fulfill({ status: 403, json: { error: 'Выполнение запросов отключено на стейдже' } });
  });
  await page.route('**/api/published-queries', async route => {
    expect(route.request().method()).toBe('POST');
    expect(route.request().headers().authorization).toMatch(/^Bearer-UTF8 /);
    saved.push(route.request().postDataJSON());
    await route.fulfill({ status: 201, json: { query: { id: `saved-${saved.length}` } } });
  });
  await page.goto('/tools/queries');
  await page.locator('#saved-query-list button').first().click();
  await page.getByText('Сохранить запрос в общем каталоге', { exact: true }).click();
  await page.locator('#query-publish-title').fill('Шаблон без выполнения');
  await page.getByRole('button', { name: 'Сохранить в каталоге', exact: true }).click();
  await expect(page.locator('#query-publish-status')).toContainText('Запрос сохранён');
  expect(executions).toBe(0);
  expect(saved).toEqual([{ title: 'Шаблон без выполнения', description: '', query: template }]);
  await expect(page.locator('#query-publish')).toBeDisabled();

  const changed = 'SELECT * WHERE { ?s ?p ?o } LIMIT 2';
  await page.locator('#saved-query-editor').fill(changed);
  await expect(page.locator('#query-publish')).toBeEnabled();
  await page.getByRole('button', { name: 'Проверить через MCP', exact: true }).click();
  await expect(page.locator('#query-editor-status')).toContainText('Выполнение запросов отключено');
  await page.locator('#query-publish-title').fill('После отказа MCP');
  await page.locator('#query-publish').click();
  await expect.poll(() => saved.length).toBe(2);
  expect(executions).toBe(1);
  expect(saved[1]).toEqual({ title: 'После отказа MCP', description: '', query: changed });
});

test('catalog saving still requires a nonempty template, title and admin token', async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem('agentSavedPrompts', JSON.stringify([{ prompt: 'Запрос агента', sparql: 'SELECT * WHERE {}' }]));
  });
  let saves = 0;
  await page.route('**/api/published-queries', route => {
    saves++;
    return route.fulfill({ status: 201, json: { query: { id: 'unexpected' } } });
  });
  await page.goto('/tools/queries');
  await page.locator('#saved-query-list button').first().click();
  await page.getByText('Сохранить запрос в общем каталоге', { exact: true }).click();
  await page.locator('#saved-query-editor').fill('  ');
  await expect(page.locator('#query-publish')).toBeDisabled();
  await page.locator('#saved-query-editor').fill('SELECT * WHERE {}');
  await page.locator('#query-publish').click();
  await expect(page.locator('#query-publish-status')).toHaveText('Укажите название запроса.');
  await page.locator('#query-publish-title').fill('Нужен токен');
  await page.locator('#query-publish').click();
  await expect(page.locator('#query-admin-token')).toBeFocused();
  await expect(page.locator('#query-publish-status')).toContainText('Введите ONTOLOGY_ADMIN_TOKEN');
  expect(saves).toBe(0);
});

test('private SELECT renders text cells and excludes their values from follow-up requests', async ({ page }) => {
  const marker = 'CRM_CANARY [link](https://example.invalid)';
  await page.route('**/api/agent/progress?*', route => route.fulfill({ json: { stage: 'done' } }));
  await page.route('**/api/agent/profile', route => route.fulfill({ json: {} }));
  const table = (ref: string) => ({ columns: ['Сделка'], rows: [[marker + ' ' + ref]] });
  let requests = 0;
  let unavailable = false;
  await page.route('**/api/agent/result', route => {
    const { result_ref } = route.request().postDataJSON();
    expect(['ref-1', 'ref-2']).toContain(result_ref);
    if (unavailable) return route.fulfill({ status: result_ref === 'ref-1' ? 404 : 503, json: {} });
    return route.fulfill({ json: table(result_ref) });
  });
  await page.route('**/api/agent', async route => {
    expect(route.request().postData()).not.toContain('CRM_CANARY');
    expect(route.request().postData()).not.toContain('ref-');
    const ref = 'ref-' + ++requests;
    await route.fulfill({ json: { reply: 'Строк в результате: 1.', history: [],
      result_ref: ref, result_table: table(ref) } });
  });
  await page.goto('/agent');
  for (const [i, question] of ['Покажи одну сделку', 'А сколько сделок?'].entries()) {
    await page.locator('#chat-input').fill(question);
    await page.locator('#chat-send').click();
    await expect(page.getByRole('cell', { name: marker + ' ref-' + (i + 1) })).toBeVisible();
  }
  await page.reload();
  await expect(page.getByRole('cell', { name: marker + ' ref-1' })).toBeVisible();
  await page.goto('/tools/queries');
  await page.goto('/agent');
  const answers = page.locator('.chat-assistant');
  for (const i of [0, 1]) {
    await expect(answers.nth(i).getByRole('cell')).toHaveText(marker + ' ref-' + (i + 1));
  }
  await expect(page.locator('.chat-assistant table a')).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Скачать CSV' })).toHaveCount(2);
  for (const [label, ext] of [['Скачать CSV', '.csv'], ['Скачать Excel', '.xlsx']]) {
    const download = page.waitForEvent('download');
    await answers.first().getByRole('button', { name: label }).click();
    expect((await download).suggestedFilename().endsWith(ext)).toBe(true);
  }
  expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]))).not.toContain('CRM_CANARY');

  unavailable = true;
  await page.reload();
  await expect(answers.first()).toContainText('Сохранённая таблица недоступна');
  const retry = answers.last().getByRole('button', { name: 'Повторить загрузку таблицы' });
  await expect(retry).toBeVisible();
  unavailable = false;
  await retry.click();
  await expect(answers.last().getByRole('cell')).toHaveText(marker + ' ref-2');
  await page.getByRole('button', { name: 'Сбросить чат' }).click();
  await page.reload();
  await expect(answers).toHaveCount(0);
  expect(requests).toBe(2);
});

test('saved SELECT is executed again through MCP and rendered as a table', async ({ page }) => {
  const query = 'SELECT ?title WHERE { GRAPH ?g { ?s <https://example.org/bitrix24#title> ?title } } LIMIT 1';
  await page.addInitScript(({ query }) => {
    localStorage.setItem('agentSavedPrompts', JSON.stringify([{ prompt: 'Сделка', sparql: query }]));
  }, { query });
  let executions = 0;
  await page.route('**/api/agent/query', async route => {
    expect(route.request().postDataJSON()).toEqual({ query });
    executions++;
    await route.fulfill({ json: { tool_result: { content: [{ type: 'text', text: JSON.stringify({
      status: 'ok', mode: 'server_result', truncated: false, effective_limit: 1,
      bindings: [{ title: { type: 'literal', value: 'Сделка из MCP ' + executions } }],
    }) }] } } });
  });
  await page.goto('/tools/queries');
  await page.locator('#saved-query-list button').first().click();
  for (const n of [1, 2]) {
    await page.getByRole('button', { name: 'Проверить через MCP', exact: true }).click();
    await expect(page.getByText('Сделка из MCP ' + n, { exact: true })).toBeVisible();
  }
  expect(executions).toBe(2);
  await expect(page.getByRole('button', { name: 'Скачать CSV' })).toBeVisible();
});
