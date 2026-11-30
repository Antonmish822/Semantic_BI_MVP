import { expect, test } from '@playwright/test';
import { fileURLToPath } from 'node:url';

test('dashboard loads data, filters a funnel and refreshes it', async ({ page }) => {
  const projects: string[] = [];
  await page.route('**/api/dashboard-schema?*', route => route.fulfill({ status: 404, json: {} }));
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

for (const hasActivityClass of [true, false]) {
  test(`deals schema controls the existing blocks with activity class ${hasActivityClass}`, async ({ page }) => {
    const activityProjects: string[] = [];
    const distributionProjects: string[] = [];
    const mainBlocks = [
      { id: 'deals.red_deals', component_id: 'red_deals' },
      { id: 'deals.kpi', component_id: 'deal_kpi' },
    ];
    if (hasActivityClass) mainBlocks.push({ id: 'deals.recent_activities', component_id: 'recent_activities' });
    await page.route('**/api/dashboard-schema?*', route => route.fulfill({ json: {
      schema_version: 1, page: 'deals', generation: 0, tabs: [
        { id: 'main', blocks: mainBlocks },
        { id: 'summaries', blocks: [{ id: 'deals.activity_distribution', component_id: 'deal_activity_distribution' }] },
      ],
    } }));
    await page.route('**/api/view-state?*', route => route.fulfill({ json: {
      available: true, active_situations: [], categories: [],
      view_profile: { block_order: ['red_deals'], highlights: [] },
    } }));
    await page.route('**/api/pulse?*', route => route.fulfill({ json: {
      available: true, categories: [{ id: '7', name: 'Продажи' }],
      summary: { active_deals: 42, created_24h: 0, created_7d: 0, created_30d: 0, red_deals_count: 0 },
    } }));
    await page.route('**/api/recent-activities?*', route => {
      activityProjects.push(new URL(route.request().url()).searchParams.get('project')!);
      return route.fulfill({ json: { activities: [] } });
    });
    await page.route('**/api/deal-activity-distribution?*', route => {
      distributionProjects.push(new URL(route.request().url()).searchParams.get('project')!);
      return route.fulfill({ json: { total_deals: 0, buckets: [] } });
    });

    await page.goto('/');
    await expect(page.locator('#active-deals')).toBeVisible();
    await expect(page.locator('#page-blocks > section').first()).toHaveAttribute('id', 'deals-red');
    expect(activityProjects).toEqual([]);
    expect(distributionProjects).toEqual([]);

    await page.getByRole('combobox', { name: 'Фильтр дашборда по воронке' }).selectOption('7');
    if (hasActivityClass) {
      await page.locator('#toggle-activities').click();
      await expect(page.locator('#activities-empty')).toBeVisible();
      expect(activityProjects).toEqual(['7']);
    } else {
      await expect(page.locator('#deals-activities')).toHaveCount(0);
    }
    await page.locator('#summaries-tab').click();
    await expect(page.getByText('Нет сделок для распределения.')).toBeVisible();
    expect(distributionProjects).toEqual(['7']);
    if (!hasActivityClass) expect(activityProjects).toEqual([]);
  });
}

test('a custom deal classification supplies the same generation and time to all three blocks', async ({ page }) => {
  const generation = 'c'.repeat(64);
  const asOf = '2026-11-27T12:00:00+00:00';
  const classification = { role: 'active_deal', label: 'Сделки на согласовании' };
  const redRule = { kind: 'activity_inactivity', min_age_days: 7, inactivity_days: 21,
    event_kind: 'call', link_mode: 'owner', completed_only: true };
  const seen: string[] = [];
  await page.route('**/api/dashboard-schema?*', route => route.fulfill({ json: {
    schema_version: 1, page: 'deals', generation, red_rule: redRule, tabs: [
      { id: 'main', blocks: [
        { id: 'deals.kpi', component_id: 'deal_kpi', classifications: [classification] },
        { id: 'deals.red_deals', component_id: 'red_deals' },
      ] },
      { id: 'summaries', blocks: [{ id: 'deals.activity_distribution', component_id: 'deal_activity_distribution' }] },
    ],
  } }));
  await page.route(/\/api\/(pulse|red-deals|deal-activity-distribution|view-state)\?/, route => {
    throw new Error(`Legacy data requested for custom classification: ${route.request().url()}`);
  });
  await page.route('**/api/dashboard-blocks/*?*', route => {
    const url = new URL(route.request().url());
    const block = url.pathname.split('/').at(-1);
    expect(url.searchParams.get('generation')).toBe(generation);
    seen.push(block!);
    if (block === 'deals.kpi') return route.fulfill({ json: {
      available: true, as_of: asOf, coverage_revision: 'd'.repeat(64), activity_coverage_verified: false,
      categories: [], summary: { active_deals: 6, red_deals_count: 1, red_deals_unknown_count: 2 },
    } });
    expect(url.searchParams.get('as_of')).toBe(asOf);
    if (block === 'deals.red_deals') {
      expect(url.searchParams.get('coverage_rev')).toBe('d'.repeat(64));
      return route.fulfill({ json: { red_deals: [{ uri: 'urn:deal:one', title: 'Первая сделка' }] } });
    }
    return route.fulfill({ json: { total_deals: 0, buckets: [] } });
  });
  await page.goto('/');
  await expect(page.locator('#active-deals')).toHaveText('6');
  await expect(page.locator('#pulse-title .stage-pill')).toHaveText(classification.label);
  await expect(page.locator('#red-deals-count')).toHaveText('1');
  await expect(page.locator('#red-count')).toHaveText('1');
  await expect(page.locator('#deals-red')).toContainText('простой от 21 сут.');
  await expect(page.locator('#deals-red')).toContainText('звонки');
  await expect(page.locator('#deals-red')).toContainText('Полнота истории CRM Activity за весь период не подтверждена.');
  await expect(page.getByText('Недостаточно данных для проверки · 2')).toBeVisible();
  expect(seen).toEqual(['deals.kpi']);
  await page.locator('#toggle-red').click();
  await expect(page.getByText('Первая сделка')).toBeVisible();
  await page.locator('#summaries-tab').click();
  await expect(page.getByText('Нет сделок для распределения.')).toBeVisible();
  expect(seen).toEqual(['deals.kpi', 'deals.red_deals', 'deals.activity_distribution']);
});

test('a signed-in viewer can preview, activate and roll back without the ontology administrator token', async ({ page }) => {
  const slug = 'dashboard-contract';
  const graphSlug = 'deal-classification';
  const sha = 'c'.repeat(64);
  const iri = 'urn:crm-pulse:dashboard-class:ContractDeal';
  const ruleIri = 'urn:crm-pulse:dashboard-class:Inactivity14d';
  const rule = { kind: 'rolling_inactivity', min_age_days: 7, inactivity_days: 14 };
  const eventRule = { kind: 'activity_inactivity', min_age_days: 7, inactivity_days: 7,
    event_kind: 'call', link_mode: 'binding', completed_only: false };
  const activation = 'a'.repeat(64);
  let active = false;
  const counts = { active_deals: 9, red_deals_count: 2, created_24h: 1, created_7d: 2, created_30d: 5 };
  await page.route('**/api/ontologies', route => route.fulfill({ json: {
    admin_enabled: true, dashboard_releases_enabled: true, ontologies: [
      { slug: graphSlug, filename: `${graphSlug}.ttl` }, { slug, filename: `${slug}.ttl` },
    ],
  } }));
  await page.route('**/api/ontologies/quarantine', route => route.fulfill({ json: { items: [] } }));
  await page.route(`**/api/ontologies/${slug}`, route => route.fulfill({ json: {
    slug, filename: `${slug}.ttl`, uri: `urn:bitrix24:ontology:${slug}`, sha256: sha, text: '# Saved test ontology',
  } }));
  await page.route(`**/api/ontologies/${graphSlug}`, route => route.fulfill({ json: {
    slug: graphSlug, filename: `${graphSlug}.ttl`, uri: `urn:bitrix24:ontology:${graphSlug}`, sha256: sha, text: '# Graph test ontology',
  } }));
  await page.route('**/api/ontology-assistant/config', route => route.fulfill({ json: { enabled: false } }));
  await page.route('**/api/dashboard-classifications/classes', route => {
    expect(route.request().headers()['authorization']).toBeUndefined();
    expect(route.request().postDataJSON()).toEqual({ slug, source_sha: sha });
    return route.fulfill({ json: { classes: [{ iri, label: 'На согласовании' }],
      red_rules: [{ iri: ruleIri, label: 'Две недели простоя', rule }],
      issues: [{ label: 'dashclass:PulseDeals_ActiveDeal', message: 'Вместо переменной в b24:stageSemantic укажите код стадии.' }] } });
  });
  await page.route('**/api/dashboard-classifications/preview', route => {
    const draft = route.request().postDataJSON();
    const byEvent = draft.red_rule?.kind === 'activity_inactivity';
    expect(route.request().postDataJSON()).toEqual({
      slug, source_sha: sha, class_iri: iri, project: 'all', include_activities: true,
      red_rule: byEvent ? eventRule : typeof draft.red_rule === 'string' ? ruleIri : rule,
    });
    return route.fulfill({ json: { preview_id: 'b'.repeat(64), before: counts,
      after: { ...counts, active_deals: 6, red_deals_count: 3, red_deals_unknown_count: 1 },
      candidate_rule: byEvent ? eventRule : rule, candidate_activity_coverage_verified: byEvent ? false : null,
      before_label: 'Активные сделки', candidate_label: 'На согласовании', bundled_metrics: true,
      expires: 2200000000, added: ['deals.recent_activities'], removed: [], distribution: [] } });
  });
  await page.route('**/api/dashboard-classifications/activate', route => {
    expect(route.request().headers()['authorization']).toBeUndefined();
    expect(route.request().postDataJSON()).toEqual({ preview_id: 'b'.repeat(64) });
    active = true;
    return route.fulfill({ json: { release_id: activation } });
  });
  await page.route('**/api/dashboard-classifications/history', route => route.fulfill({ json: {
    active_release: active ? activation : 'bundled',
    history: active ? [{ id: activation, slug, sha, label: 'На согласовании', current_at: 1700000000 }] : [],
  } }));
  await page.route('**/api/dashboard-classifications/rollback', route => {
    expect(route.request().postDataJSON()).toEqual({ target: 'bundled', expected_release: activation });
    active = false;
    return route.fulfill({ json: { release_id: 'd'.repeat(64) } });
  });
  page.on('dialog', dialog => dialog.accept());
  await page.goto('/ontologies');
  await page.getByRole('button', { name: `${graphSlug}.ttl` }).click();
  await expect(page.locator('#publish')).toBeEnabled();
  await page.getByRole('button', { name: `${slug}.ttl` }).click();
  await expect(page.locator('#publish')).toHaveCount(0);
  await page.getByRole('link', { name: 'Перейти к выпуску дашборда' }).click();
  await expect(page).toHaveURL(/#dashboard-release-title$/);
  await page.getByRole('button', { name: 'Загрузить классы' }).click();
  await page.getByRole('combobox', { name: 'Таблица последних активностей' }).selectOption('show');
  const ruleSelect = page.getByRole('combobox', { name: 'Правило красных сделок' });
  const preview = page.getByRole('button', { name: 'Предпросмотр', exact: true });
  await ruleSelect.selectOption('events');
  await page.getByRole('combobox', { name: 'Активности', exact: true }).selectOption('call');
  await page.getByRole('combobox', { name: 'Связь со сделкой', exact: true }).selectOption('binding');
  await page.getByRole('checkbox', { name: 'Только завершённые', exact: true }).uncheck();
  await preview.click();
  await expect(page.getByRole('row', { name: /Полнота истории CRM Activity.+Не подтверждена/ })).toBeVisible();
  await ruleSelect.selectOption(ruleIri);
  await expect(page.getByText(/dashclass:PulseDeals_ActiveDeal · Вместо переменной/)).toBeVisible();
  await expect(page.getByText(/простой от 14 сут./)).toBeVisible();
  await preview.click();
  await expect(page.getByRole('row', { name: 'Красные сделки 2 3' })).toBeVisible();
  await ruleSelect.selectOption('manual');
  const inactivity = page.getByRole('spinbutton', { name: 'Простой, сут.' });
  await inactivity.fill('0');
  await expect(preview).toBeDisabled();
  await inactivity.fill('14');
  await preview.click();
  await expect(page.getByRole('row', { name: 'Всего активных 9 6' })).toBeVisible();
  await expect(page.getByRole('row', { name: 'Красные сделки 2 3' })).toBeVisible();
  await expect(page.getByRole('row', { name: 'Недостаточно данных для проверки — 1' })).toBeVisible();
  await inactivity.fill('15');
  await expect(page.getByRole('button', { name: 'Активировать классификацию' })).toHaveCount(0);
  await inactivity.fill('14');
  await preview.click();
  await expect(page.getByText('Появится таблица последних активностей.')).toBeVisible();
  await page.getByRole('button', { name: 'Активировать классификацию' }).click();
  await expect(page.getByText('Активный профиль · На согласовании')).toBeVisible();
  await expect(page.getByText('Классификация использует открытую сохранённую ревизию.')).toBeVisible();
  await page.getByRole('button', { name: 'Вернуть профиль из сборки' }).click();
  await expect(page.getByText('Активный профиль · Профиль из сборки')).toBeVisible();
});

for (const mode of ['react', 'legacy'] as const) {
  test(`ontology quick task fills an editable prompt and waits for submission (${mode})`, async ({ page }) => {
    if (mode === 'legacy') {
      for (const asset of ['ontologies.html', 'ontologies.js', 'styles.css']) {
        const path = fileURLToPath(new URL(`../static/${asset}`, import.meta.url));
        await page.route(`**/${asset}`, route => route.fulfill({ path }));
      }
    }
    await page.route('**/api/ontologies', route => route.fulfill({ json: { ontologies: [] } }));
    await page.route('**/api/ontologies/quarantine', route => route.fulfill({ json: { items: [] } }));
    await page.route('**/api/ontology-assistant/config', route => route.fulfill({ json: { enabled: true, model: 'test' } }));
    const messages: string[] = [];
    await page.route('**/api/ontology-assistant/suggest', route => {
      const draft = route.request().postDataJSON();
      messages.push(draft.message);
      return route.fulfill({ json: { summary: 'Запрос получен', model: 'test', editor_sha256: draft.editor_sha256 } });
    });

    await page.goto(mode === 'legacy' ? '/ontologies.html' : '/ontologies');
    await expect(page.locator('#assistant-state')).toHaveText('Готов');
    await page.locator('#new-slug').fill('dashboard-quick-task');
    const task = mode === 'legacy' ? 'Создать аксиому' : 'Правило красных сделок';
    const template = page.getByRole('button', { name: task, exact: true });
    const prompt = page.getByLabel('Задача помощнику');
    await template.click();
    await expect(prompt).toBeFocused();
    const text = await template.getAttribute('data-prompt');
    expect(text).toBeTruthy();
    await expect(prompt).toHaveValue(text!);
    expect(messages).toEqual([]);

    const edited = `${text} Используй пороги 20 и 10 суток.`;
    await prompt.fill(edited);
    await page.getByRole('button', { name: 'Спросить', exact: true }).click();
    await expect(page.getByRole('heading', { name: 'Запрос получен' })).toBeVisible();
    expect(messages).toEqual([edited]);
  });
}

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
