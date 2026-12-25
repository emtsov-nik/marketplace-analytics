import assert from 'node:assert/strict';
import { spawn, execFileSync } from 'node:child_process';
import { mkdtemp, rm } from 'node:fs/promises';
import { createServer } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium, firefox } from 'playwright';

const root = fileURLToPath(new URL('../../', import.meta.url));
const python = process.env.EXPIM_PYTHON || 'python';
const browserName = process.argv[2] || 'chromium';
assert(['chromium', 'firefox'].includes(browserName));
const clean = text => text.replace(/\s/g, '');
const seed = ['6900₽','4000₽','1290₽','1610₽','23,33%','2800₽'];
const received = [...seed.slice(0, 5), '4000₽'];
const sold = ['8400₽','5000₽','1590₽','1810₽','21,55%','3000₽'];
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));

async function freePort() {
  const socket = createServer();
  await new Promise(resolve => socket.listen(0, '127.0.0.1', resolve));
  const port = socket.address().port;
  await new Promise(resolve => socket.close(resolve));
  return port;
}

async function main() {
  const dir = await mkdtemp(join(tmpdir(), 'expim-e2e-'));
  let server;
  let browser;
  let logs = '';
  const port = await freePort();
  const url = 'http://127.0.0.1:' + port;
  async function start() {
    server = spawn(python, ['-m', 'uvicorn', 'backend.main:app', '--port', String(port)],
      { cwd: root, env: { ...process.env, EXPIM_DATA_DIR: dir } });
    server.on('error', error => { logs += String(error); });
    server.stderr.on('data', chunk => { logs += chunk; });
    server.stdout.on('data', chunk => { logs += chunk; });
    for (let attempt = 0; attempt < 100; attempt++) {
      if (server.exitCode !== null) break;
      if (await fetch(url + '/api/health').then(r => r.ok).catch(() => false)) return;
      await delay(120);
    }
    throw new Error('Isolated server did not start\n' + logs);
  }
  async function stop() {
    if (server?.exitCode === null) {
      const exited = new Promise(resolve => server.once('exit', resolve));
      server.kill();
      await exited;
    }
  }
  try {
    await start();
    browser = browserName === 'chromium'
      ? await chromium.launch({ headless: true, ...(process.env.EXPIM_CHROME_CHANNEL ? {channel:process.env.EXPIM_CHROME_CHANNEL} : {}) })
      : await firefox.launch({ headless: true });
    const page = await browser.newPage({viewport:{width:1440,height:1000}});
    const unexpected = [];
    const statuses = [];
    const posts = [];
    page.on('pageerror', e => unexpected.push(e.message));
    page.on('console', m => {
      if (['warning','error'].includes(m.type()) && !/409|422|503/.test(m.text())) unexpected.push(m.text());
    });
    page.on('requestfailed', r => {
      if (!/ABORT|ERR_ABORTED/i.test(r.failure()?.errorText ?? '')) unexpected.push(r.url());
    });
    page.on('response', r => {
      if (r.request().method() === 'POST') posts.push(r.status());
      if (r.status() >= 400) statuses.push([r.status(), new URL(r.url()).pathname]);
    });
    await page.goto(url);
    const button = name => page.getByRole('button',{name, exact:true});
    const form = page.locator('#operation');
    const section = name => page.getByRole('heading', {name, exact:true}).locator('..');
    async function expectMetrics(values) {
      await page.waitForFunction(expected => {
        const actual = [...document.querySelectorAll('.metric strong')].map(item => item.textContent.replace(/\s/g, ''));
        return JSON.stringify(actual) === JSON.stringify(expected);
      }, values);
    }
    const select = (scope, name, label) => scope.getByLabel(name,{exact:true}).selectOption({label});
    const date = (scope, name, value) => scope.getByLabel(name,{exact:true}).fill(value);
    const row = (name, text) => section(name).getByRole('row').filter({hasText:text});
    const cell = async (name, text, index) => clean(await row(name,text).getByRole('cell').nth(index).innerText());
    async function receipt() {
      await button('+ Поступление').click();
      await select(form,'Товар','Товар А');
      await date(form,'Дата','2026-12-17');
      await form.getByLabel('Количество').fill('1');
      await form.getByLabel(/Цена закупки/).fill('1200');
    }
    async function sale(quantity) {
      await button('+ Продажа').click();
      await select(form,'Товар','Товар А');
      await select(form,'Площадка','Ozon');
      await date(form,'Дата','2026-12-17');
      await form.getByLabel('Количество').fill(String(quantity));
      await form.getByLabel(/Цена продажи/).fill('1500');
      await form.getByLabel(/Комиссия/).fill('150');
      await form.getByLabel(/Логистика/).fill('50');
      await form.getByLabel(/Реклама/).fill('100');
    }
    await expectMetrics(seed);
    assert.equal(await page.locator('.chart-day').count(),3);
    // N1. Moving a sale between marketplaces leaves its financial formula unchanged.
    await select(page,'Площадка','Ozon');
    await expectMetrics(['5400₽','3000₽','990₽','1410₽','26,11%','2800₽']);
    const originalSale = {product_id:1, marketplace_id:1, occurred_on:'2026-12-05', quantity:2,
      unit_price_cents:150000, commission:30000, logistics:10000, advertising:15000};
    const moved = await page.request.put(url + '/api/sales/1', {data:{...originalSale, marketplace_id:2}});
    assert.equal(moved.status(), 200);
    await button('Расчёт продажи №1').click();
    const movedDetail = page.getByRole('region',{name:'Детализация продажи'});
    await movedDetail.getByRole('status').filter({hasText:'данные продажи изменились'}).waitFor();
    assert.equal(clean(await movedDetail.locator('p').filter({hasText:'Выручка'}).innerText()),
      'Выручка3000₽−FIFO1800₽−расходы550₽=650₽');
    await movedDetail.getByRole('button',{name:'Обновить отчёт'}).click();
    await expectMetrics(['2400₽','1200₽','440₽','760₽','31,67%','2800₽']);
    assert.equal(await page.getByLabel('Площадка',{exact:true}).inputValue(), '1');
    assert.equal(await button('Расчёт продажи №1').count(), 0);
    assert.equal(await button('Расчёт продажи №3').count(), 1);
    const restored = await page.request.put(url + '/api/sales/1', {data:originalSale});
    assert.equal(restored.status(), 200);
    await button('Сбросить').click();
    await expectMetrics(seed);
    console.log(browserName + ': N1 marketplace-only change detected and filter preserved');

    await date(page,'Начало периода','2026-12-06');
    await date(page,'Конец периода','2026-12-06');
    await select(page,'Товар','Товар А');
    await select(page,'Площадка','Wildberries');
    await expectMetrics(['1500₽','1000₽','300₽','200₽','13,33%','1000₽']);
    await date(page,'Начало периода','2026-12-07');
    await page.getByRole('alert').filter({hasText:'Дата начала позже даты окончания'}).waitFor();
    await button('Сбросить').click();
    await expectMetrics(seed);
    await receipt();
    await form.getByLabel(/Цена закупки/).fill('1200,001');
    await button('Сохранить').click();
    await form.getByRole('alert').filter({hasText:'точностью до копейки'}).waitFor();
    await form.getByLabel(/Цена закупки/).fill('1200');
    await form.getByLabel('Количество').fill('0');
    assert.equal(await form.getByLabel('Количество').evaluate(input => input.validity.rangeUnderflow), true);
    await form.getByLabel('Количество').fill('1');
    await form.locator('form').evaluate(element => {
      element.dispatchEvent(new Event('submit', {bubbles:true, cancelable:true}));
      element.dispatchEvent(new Event('submit', {bubbles:true, cancelable:true}));
    });
    await expectMetrics(received);
    await page.getByRole('status').filter({hasText:'Отчёт обновлён'}).waitFor();
    assert.deepEqual(posts, [201]);
    assert.equal(await cell('Остатки','Товар А',2), '2200₽');
    assert.equal(await cell('Остатки','Товар А',1), '2');
    assert.equal(await cell('Остатки','Товар Б',1), '3');
    assert.equal(await cell('Остатки','Товар Б',2), '1800₽');
    await sale(1);
    await button('Сохранить').click();
    await expectMetrics(sold);
    await row('Поступления','17.12.2026').waitFor();
    assert.equal(await cell('Остатки','Товар А',2), '1200₽');
    assert.equal(await cell('Остатки','Товар А',1), '1');
    assert.equal(await cell('Остатки','Товар Б',1), '3');
    assert.equal(await cell('Остатки','Товар Б',2), '1800₽');
    for (const [table, key, amount] of [['Маркетплейсы','Ozon','1610₽'],['Маркетплейсы','Wildberries','200₽'],
      ['Товары','Товар А','1050₽'],['Товары','Товар Б','760₽']]) assert.equal(await cell(table,key,4),amount);
    const chart = page.locator('.chart-day').filter({hasText:'17.12.2026'});
    assert.equal(clean(await chart.locator('.chart-values span').nth(0).innerText()),'200₽');
    assert.equal(clean(await chart.locator('.chart-values span').nth(1).innerText()),'300₽');
    await button('Расчёт продажи №4').click();
    const detail = page.getByRole('region',{name:'Детализация продажи'});
    await detail.getByRole('heading',{name:'Партии FIFO'}).waitFor();
    assert.equal(clean(await detail.getByRole('row').filter({hasText:'03.12.2026'}).getByRole('cell').last().innerText()), '1000₽');
    await detail.getByRole('button',{name:'Закрыть'}).click();
    await sale(2);
    await form.getByRole('button',{name:'Сохранить'}).click();
    await form.getByRole('alert').filter({hasText:'Недостаточно остатка'}).waitFor();
    await form.getByRole('button',{name:'Закрыть'}).click();
    await page.reload();
    await expectMetrics(sold);
    for (const width of [1440,768,390]) {
      await page.setViewportSize({width,height:900});
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    }
    await page.route('**/api/analytics/summary?*', route => route.fulfill({
      status: 503, contentType:'application/json', body:JSON.stringify({detail:'Тестовый сбой сервера'}),
    }), {times:1});
    await button('Сбросить').click();
    await page.getByRole('alert').filter({hasText:'Тестовый сбой сервера'}).waitFor();
    await button('Повторить').click();
    await expectMetrics(sold);
    const api = await fetch(url + '/api/analytics/summary').then(r => r.json());
    assert.deepEqual([api.revenue_cents,api.cogs_cents,api.expenses_cents,api.profit_cents,api.stock_value_cents],
      [840000,500000,159000,181000,300000]);
    const snapshot = JSON.parse(execFileSync(python, ['-c',
      "import sqlite3,sys,json; c=sqlite3.connect(sys.argv[1]); print(json.dumps([c.execute('select count(*) from receipts').fetchone()[0],c.execute('select count(*) from sales').fetchone()[0],c.execute('select kind,sum(amount_cents) from financial_operations group by kind order by kind').fetchall(),c.execute('select receipt_id,unit_cost_cents from fifo_allocations where sale_id=4').fetchall(),c.execute('pragma integrity_check').fetchone()[0]]))",
      join(dir,'expim.db')], {encoding:'utf8'}));
    assert.deepEqual(snapshot,[4,4,[['advertising',43000],['commission',84000],['logistics',32000]],[[2,100000]],'ok']);
    await stop();
    await start();
    await page.reload();
    await expectMetrics(sold);
    await row('Поступления','17.12.2026').waitFor();
    assert.deepEqual(posts,[201,201,409]);
    assert.deepEqual(statuses.sort(),[[409,'/api/sales'],[422,'/api/analytics/summary'],[503,'/api/analytics/summary']].sort());
    let committed;
    await page.route('**/api/receipts', async route => {
      const response = await route.fetch();
      committed = await response.json();
      await route.abort('aborted');
    }, {times:1});
    await receipt();
    await form.getByRole('button',{name:'Сохранить'}).click();
    await form.getByRole('alert').filter({hasText:'Нет связи с сервером'}).waitFor();
    assert.equal(typeof committed.id, 'number');
    await page.reload();
    await button('Повторить сохранение').click();
    await expectMetrics([...sold.slice(0,5),'4200₽']);
    const afterReplay = await fetch(url + '/api/receipts').then(r => r.json());
    assert.equal(afterReplay.length, 5);
    assert.equal(afterReplay.at(-1).id, committed.id);

    const markup = '<b>Товар как текст</b>';
    await page.route('**/api/products', async route => {
      const response = await route.fetch();
      const items = await response.json();
      items[0].name = markup;
      await route.fulfill({response, json:items});
    }, {times:1});
    await page.reload();
    await section('Товары').getByRole('cell', {name:markup, exact:true}).waitFor();
    assert.equal(await page.locator('b').filter({hasText:'Товар как текст'}).count(), 0);

    await date(page,'Начало периода','2026-12-06');
    await date(page,'Конец периода','2026-12-06');
    await button('Сбросить').click();
    await expectMetrics([...sold.slice(0,5),'4200₽']);
    await page.route('**/api/analytics/summary?*', async route => {
      const response = await route.fetch();
      const report = await response.json();
      report.revenue_cents = '10000000000000001';
      await route.fulfill({response, json:report});
    }, {times:1});
    await button('Сбросить').click();
    await expectMetrics(['100000000000000,01₽',...sold.slice(1,5),'4200₽']);

    // D1. Another client commits a backdated receipt while this tab keeps its report.
    await page.reload();
    await expectMetrics([...sold.slice(0,5),'4200₽']);
    const backdated = await page.request.post(url + '/api/receipts', {data:{
      product_id:1, occurred_on:'2026-11-30', quantity:1, unit_cost_cents:50000,
    }});
    assert.equal(backdated.status(), 201);
    await button('Расчёт продажи №1').click();
    await detail.getByRole('heading',{name:'Партии FIFO'}).waitFor();
    assert.deepEqual(await detail.getByRole('table').first().locator('tbody tr td:last-child')
      .allTextContents().then(values => values.map(clean)), ['500₽','800₽']);
    assert.equal(clean(await detail.locator('p').filter({hasText:'Выручка'}).innerText()),
      'Выручка3000₽−FIFO1300₽−расходы550₽=1150₽');
    await detail.getByRole('status').filter({hasText:'данные продажи изменились'}).waitFor();
    await detail.getByRole('button',{name:'Обновить отчёт'}).click();
    await expectMetrics(['8400₽','4500₽','1590₽','2310₽','27,5%','5200₽']);
    assert.equal(await cell('Продажи','05.12.2026',7),'1150₽');
    console.log(browserName + ': D1 consistent sale details and explicit dashboard refresh passed');

    // D6. Keep enough room for the placeholder and native select arrow at 390 px.
    await page.setViewportSize({width:390,height:900});
    await button('+ Продажа').click();
    const marketplace = form.getByLabel('Площадка',{exact:true});
    const placeholder = await marketplace.evaluate(el => {
      const css = getComputedStyle(el);
      const context = document.createElement('canvas').getContext('2d');
      context.font = [css.fontWeight,css.fontSize,css.fontFamily].join(' ');
      const option = el.options[el.selectedIndex];
      const available = el.clientWidth - parseFloat(css.paddingLeft) - parseFloat(css.paddingRight) - 24;
      return {text:option.text, valid:el.validity.valid, fits:context.measureText(option.text).width <= available};
    });
    assert.deepEqual(placeholder, {text:'Выберите', valid:false, fits:true});
    await select(form,'Площадка','Wildberries');
    assert.equal(await marketplace.evaluate(el => el.validity.valid), true);
    await form.getByRole('button',{name:'Закрыть'}).click();
    console.log(browserName + ': D6 mobile placeholder and valid selection passed');

    // D5. Use real API data at the permitted quantity and price boundaries.
    const large = await page.request.post(url + '/api/receipts', {data:{
      product_id:1, occurred_on:'2026-12-09', quantity:1000000, unit_cost_cents:2000000000,
    }});
    assert.equal(large.status(), 201);
    await page.reload();
    await expectMetrics(['8400₽','4500₽','1590₽','2310₽','27,5%','20000000005200₽']);
    for (const width of [320,390,768,1280]) {
      await page.setViewportSize({width,height:900});
      const bounds = await page.locator('.metric').last().evaluate(card => {
        const range = document.createRange();
        range.selectNodeContents(card.querySelector('strong'));
        const text = range.getBoundingClientRect();
        const box = card.getBoundingClientRect();
        return {inside:text.left >= box.left - 1 && text.right <= box.right + 1,
          document:document.documentElement.scrollWidth, viewport:innerWidth};
      });
      assert(bounds.inside && bounds.document <= bounds.viewport, JSON.stringify({width,...bounds}));
    }
    console.log(browserName + ': D5 exact large amount fits its card at four viewport widths');
    assert.deepEqual(unexpected,[]);
    console.log(browserName + ': browser, financial figures, double submission, rollback, reload and restart passed');
  } finally {
    await browser?.close();
    await stop();
    await rm(dir,{recursive:true,force:true});
  }
}
await main();

