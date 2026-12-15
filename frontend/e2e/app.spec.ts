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

test('the Leads release sends one generation to both existing data paths', async ({ page }) => {
  const slug = 'dashboard-leads-test';
  const sha = 'a'.repeat(64);
  const generation = 'b'.repeat(64);
  const asOf = '2026-11-30T12:00:00+00:00';
  const lead = { iri: 'urn:crm-pulse:dashboard-class:WebsiteLead', label: 'Лиды с сайта' };
  const deal = { iri: 'urn:crm-pulse:dashboard-class:WonDeal', label: 'Успешные сделки' };
  const classes = { reportable_lead: lead, conversion_deal: deal };
  const responseRule = {
    deadline_minutes: 90, event_kind: 'call', link_mode: 'owner', completed_only: true, direction: 'outgoing',
    calendar: {
      timezone: 'Europe/Moscow',
      intervals: [{ weekday: 1, start: '09:00', end: '12:00' }, { weekday: 1, start: '13:00', end: '18:00' },
        ...[2, 3, 4, 5].map(weekday => ({ weekday, start: '09:00', end: '18:00' }))],
      holidays: ['2027-01-01'],
    },
  };
  let active = false;
  await page.route('**/api/ontologies', route => route.fulfill({ json: {
    dashboard_releases_enabled: true, ontologies: [{ slug, filename: `${slug}.ttl` }],
  } }));
  await page.route(`**/api/ontologies/${slug}`, route => route.fulfill({ json: {
    slug, filename: `${slug}.ttl`, sha256: sha, text: '# Saved definitions',
  } }));
  await page.route('**/api/ontologies/quarantine', route => route.fulfill({ json: { items: [] } }));
  await page.route('**/api/ontology-assistant/config', route => route.fulfill({ json: { enabled: false } }));
  await page.route('**/api/dashboard-classifications/*', route => {
    const action = new URL(route.request().url()).pathname.split('/').at(-1);
    const body = route.request().postDataJSON();
    expect(body.page).toBe('leads');
    if (action === 'classes') return route.fulfill({ json: {
      reportable_lead: [{ iri: 'builtin-lead', label: 'Все лиды' }, lead],
      conversion_deal: [{ iri: 'builtin-deal', label: 'Сделки стадии P' }, deal],
    } });
    if (action === 'preview') {
      expect(body).toEqual({ page: 'leads', slug, source_sha: sha, category: 'all',
        lead_class_iri: lead.iri, conversion_class_iri: deal.iri, response_rule: responseRule });
      return route.fulfill({ json: { preview_id: 'c'.repeat(64), expires: 2200000000,
        before: { created_30d: 20 }, after: { created_30d: 8, sla_unknown_count: 2 },
        candidate_response_rule: responseRule, before_classes: classes, candidate_classes: classes } });
    }
    if (action === 'activate') {
      active = true;
      return route.fulfill({ json: { release_id: generation } });
    }
    if (action === 'compare-sla') {
      expect(body).toEqual({ page: 'leads', first_release: generation, second_release: 'bundled', day: '2025-11-30' });
      const point = { date: body.day, sla_ratio: null, sla_met_count: 1, sla_eligible_count: 3,
        sla_unknown_count: 2, average_response_minutes: null, response_sample_size: 0 };
      return route.fulfill({ json: { as_of: '2025-11-30T23:59:59.999999+00:00', cohort: lead, activity_coverage: null,
        series: [
          { rule: responseRule, standard: false, trend: [point] },
          { rule: { deadline_minutes: 120, event_kind: 'any', link_mode: 'owner', completed_only: false, direction: 'any' },
            standard: true, trend: [{ ...point, sla_ratio: 0.5, sla_met_count: 2, sla_eligible_count: 4, sla_unknown_count: 0 }] },
        ] } });
    }
    return route.fulfill({ json: { active_release: active ? generation : 'bundled',
      history: active ? [{ id: generation, label: 'Лиды с сайта · Успешные сделки', slug, sha, current_at: 1700000000 }] : [] } });
  });
  await page.route('**/api/dashboard-schema?page=leads', route => route.fulfill({ json: {
    schema_version: 1, page: 'leads', generation, classifications: classes, response_rule: responseRule,
  } }));
  await page.route('**/api/lead-pulse*', route => {
    expect(new URL(route.request().url()).searchParams.get('generation')).toBe(generation);
    return route.fulfill({ json: { as_of: asOf,
      summary: { created_30d: 8, sla_met_count: 1, sla_eligible_count: 3, sla_unknown_count: 2, red_count: 1 },
      red_leads: [{ uri: 'urn:test:lead', title: 'Лид из класса' }] } });
  });
  const conversionCategories: string[] = [];
  await page.route('**/api/lead-conversion-trend?*', route => {
    const params = new URL(route.request().url()).searchParams;
    expect(params.get('generation')).toBe(generation);
    expect(params.get('as_of')).toBe(asOf);
    conversionCategories.push(params.get('category')!);
    return route.fulfill({ json: { categories: [{ id: '7', name: 'Продажи' }], conversion_trend: [] } });
  });
  page.on('dialog', dialog => dialog.accept());
  await page.goto('/ontologies');
  await page.getByRole('button', { name: `${slug}.ttl` }).click();
  await page.getByRole('combobox', { name: 'Дашборд', exact: true }).selectOption('leads');
  await page.getByRole('button', { name: 'Загрузить классы' }).click();
  await page.getByRole('combobox', { name: 'Класс лидов', exact: true }).selectOption(lead.iri);
  await page.getByRole('combobox', { name: 'Класс сделок для конверсии', exact: true }).selectOption(deal.iri);
  await page.getByRole('combobox', { name: 'Определение первой реакции и SLA', exact: true }).selectOption('manual');
  await page.getByRole('spinbutton', { name: 'Срок SLA, мин.' }).fill('90');
  await page.getByRole('combobox', { name: 'Как считать срок' }).selectOption('working');
  await page.getByLabel('Понедельник', { exact: true }).fill('09:00–12:00, 13:00–18:00');
  await page.getByLabel('Праздничные даты').fill('2027-02-29');
  await expect(page.getByRole('button', { name: 'Предпросмотр', exact: true })).toBeDisabled();
  await page.getByLabel('Праздничные даты').fill('2027-01-01');
  await page.getByRole('button', { name: 'Предпросмотр', exact: true }).click();
  await expect(page.getByRole('row', { name: 'Поступило за 30 дней 20 8' })).toBeVisible();
  await expect(page.getByRole('row', { name: /Лидов с неопределённым SLA.+2/ })).toBeVisible();
  await page.getByRole('button', { name: 'Активировать классификацию' }).click();
  await expect(page.getByText('Активный профиль · Лиды с сайта · Успешные сделки')).toBeVisible();
  await page.getByLabel('Дата среза (UTC)').fill('2025-11-30');
  await page.getByRole('button', { name: 'Сравнить SLA' }).click();
  await expect(page.getByText('Класс лидов · Лиды с сайта · Срез на конец 2025-11-30 по UTC')).toBeVisible();
  await expect(page.getByRole('row', { name: /Доля реакций в срок Нет данных 50/ })).toBeVisible();
  await expect(page.getByRole('row', { name: 'Неизвестный исход SLA 2 0' })).toBeVisible();
  await page.getByText('Тренды доли реакций в срок за 90 дней', { exact: true }).click();
  await expect(page.getByRole('img', { name: 'Доля реакций в срок · Второй выпуск' })).toBeVisible();

  await page.goto('/leads');
  await expect(page.locator('#leads-title')).toContainText(lead.label);
  await expect(page.getByText('Лид из класса')).toBeVisible();
  await expect(page.locator('#created-30d')).toHaveText('8');
  await expect(page.getByText('Первая активность за 90 раб. мин.', { exact: true })).toBeVisible();
  await expect(page.locator('#sla-within-2h')).toHaveText('Нет данных');
  await page.getByRole('combobox', { name: 'Фильтр по воронке' }).selectOption('7');
  await expect.poll(() => conversionCategories).toEqual(['all', '7']);
  await page.locator('#summaries-tab').click();
  await expect(page.locator('#leads-conversion-trend')).toContainText(deal.label);
  await expect(page.locator('#response-trend-title')).toContainText('90 раб. мин.');
});

test('the Employees release feeds the journal, portfolio and chart with one profile', async ({ page }) => {
  const slug = 'dashboard-employees-test';
  const sha = 'a'.repeat(64);
  const generation = 'e'.repeat(64);
  const asOf = '2026-11-30T12:00:00+00:00';
  const activeUsers = { iri: 'urn:crm-pulse:dashboard-class:ActiveUser', label: 'Действующие сотрудники' };
  const standardUser = { iri: 'builtin-user', label: 'Все сотрудники' };
  const classes = {
    reportable_user: activeUsers, portfolio_deal: { iri: 'builtin-portfolio', label: 'Сделки стадии P' },
    reportable_lead: { iri: 'builtin-lead', label: 'Все лиды' },
    conversion_deal: { iri: 'builtin-target', label: 'Сделки для конверсии' },
  };
  let active = false;
  await page.route('**/api/ontologies', route => route.fulfill({ json: {
    dashboard_releases_enabled: true, ontologies: [{ slug, filename: `${slug}.ttl` }],
  } }));
  await page.route(`**/api/ontologies/${slug}`, route => route.fulfill({ json: {
    slug, filename: `${slug}.ttl`, sha256: sha, text: '# Saved definitions',
  } }));
  await page.route('**/api/ontologies/quarantine', route => route.fulfill({ json: { items: [] } }));
  await page.route('**/api/ontology-assistant/config', route => route.fulfill({ json: { enabled: false } }));
  await page.route('**/api/dashboard-classifications/*', route => {
    const action = new URL(route.request().url()).pathname.split('/').at(-1);
    const body = route.request().postDataJSON();
    expect(body.page).toBe('employees');
    if (action === 'classes') return route.fulfill({ json: {
      reportable_user: [standardUser, activeUsers], portfolio_deal: [classes.portfolio_deal],
      reportable_lead: [classes.reportable_lead], conversion_deal: [classes.conversion_deal],
    } });
    if (action === 'preview') {
      expect(body).toEqual({ page: 'employees', slug, source_sha: sha, category: 'all', user_class_iri: activeUsers.iri,
        portfolio_class_iri: classes.portfolio_deal.iri, lead_class_iri: classes.reportable_lead.iri,
        conversion_class_iri: classes.conversion_deal.iri });
      return route.fulfill({ json: { preview_id: 'c'.repeat(64), expires: 2200000000,
        before: { journal_employees: 20 }, after: { journal_employees: 8 },
        before_classes: { ...classes, reportable_user: standardUser }, candidate_classes: classes } });
    }
    if (action === 'activate') {
      active = true;
      return route.fulfill({ json: { release_id: generation } });
    }
    return route.fulfill({ json: { active_release: active ? generation : 'bundled',
      history: active ? [{ id: generation, label: activeUsers.label, slug, sha, current_at: 1700000000 }] : [] } });
  });
  await page.route('**/api/dashboard-schema?page=employees', route => route.fulfill({ json: {
    schema_version: 1, page: 'employees', generation: active ? generation : 0, classifications: classes,
  } }));
  await page.route('**/api/employee-portfolio?*', route => {
    expect(new URL(route.request().url()).searchParams.get('generation')).toBe(generation);
    return route.fulfill({ json: { available: true, as_of: asOf, categories: [], employees: [
      { uri: 'urn:test:user', name: 'Сотрудник из класса', active_deals: 3 },
    ] } });
  });
  await page.route('**/api/employee-recent-activities?*', route => {
    expect(new URL(route.request().url()).searchParams.get('generation')).toBe(generation);
    return route.fulfill({ json: { employees: [], activities: [{ uri: 'urn:activity', subject: 'Звонок сотрудника' }] } });
  });
  await page.route('**/api/lead-employee-pulse?*', route => {
    const params = new URL(route.request().url()).searchParams;
    expect(params.get('generation')).toBe(generation);
    expect(params.get('as_of')).toBe(asOf);
    return route.fulfill({ json: { employees: [], employee_trend: [] } });
  });

  page.on('dialog', dialog => dialog.accept());
  await page.goto('/ontologies');
  await page.getByRole('button', { name: `${slug}.ttl` }).click();
  await page.getByRole('combobox', { name: 'Дашборд', exact: true }).selectOption('employees');
  await page.getByRole('button', { name: 'Загрузить классы' }).click();
  await page.getByRole('combobox', { name: 'Класс сотрудников', exact: true }).selectOption(activeUsers.iri);
  await page.getByRole('button', { name: 'Предпросмотр', exact: true }).click();
  await expect(page.getByRole('row', { name: 'Сотрудников в фильтре журнала 20 8' })).toBeVisible();
  await page.getByRole('button', { name: 'Активировать классификацию' }).click();
  await expect(page.getByText('Активный профиль · Действующие сотрудники')).toBeVisible();
  await page.goto('/employees');
  await expect(page.getByText('Сотрудник из класса')).toBeVisible();
  await page.locator('#toggle-employee-activities').click();
  await expect(page.getByText('Звонок сотрудника')).toBeVisible();
  await page.locator('#summaries-tab').click();
  await expect(page.locator('#employees-pulse')).toContainText(activeUsers.label);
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
