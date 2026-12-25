import { useEffect, useRef, useState, type FormEvent } from 'react';
import { createRoot } from 'react-dom/client';
import './style.css';

type Item = { id: number; name: string };
type Money = number | string;
type Metrics = {
  revenue_cents: Money; cogs_cents: Money; expenses_cents: Money;
  profit_cents: Money; margin_percent: number;
};
type Sale = Metrics & {
  id: number; product_id: number; marketplace_id: number; occurred_on: string;
  quantity: number; unit_price_cents: number;
};
type Receipt = { id: number; product_id: number; occurred_on: string; quantity: number; unit_cost_cents: number };
type Report = Metrics & {
  stock_quantity: number; stock_value_cents: Money; sales: Sale[]; receipts: Receipt[];
  sales_count: number; receipts_count: number; chart_interval: 'day' | 'month' | 'year' | 'period';
  stock: { product_id: number; quantity: number; value_cents: Money }[];
  by_product: (Metrics & { product_id: number })[];
  by_marketplace: (Metrics & { marketplace_id: number })[];
  daily: (Metrics & { occurred_on: string })[];
};
const saleFields = ['occurred_on', 'product_id', 'marketplace_id', 'quantity', 'unit_price_cents'] as const;
type Detail = Pick<Sale, typeof saleFields[number]> & {
  metrics: Metrics;
  allocations: { receipt_id: number; occurred_on: string; quantity: number; unit_cost_cents: number; total_cents: number }[];
  expenses: { kind: string; amount_cents: number }[];
};
type Filters = { start: string; end: string; product_id: string; marketplace_id: string };
const emptyFilters: Filters = { start: '', end: '', product_id: '', marketplace_id: '' };
const wholeFormatter = new Intl.NumberFormat('ru-RU');
function money(value: Money) {
  const cents = BigInt(value);
  const abs = cents < 0n ? -cents : cents;
  const rest = abs % 100n;
  const fraction = rest ? ',' + rest.toString().padStart(2, '0') : '';
  return (cents < 0n ? '−' : '') + wholeFormatter.format(abs / 100n) + fraction + '\u00a0₽';
}
const day = (value: string) => value.split('-').reverse().join('.');
const labels: Record<string, string> = { commission: 'Комиссия', logistics: 'Логистика', advertising: 'Реклама' };
type Mode = 'receipts' | 'sales';
type Pending = { mode: Mode; key: string; body: string };
const pendingKey = 'expim.pending-operation';
const pageSize = 50;

class ApiError extends Error {
  constructor(message: string, readonly status: number) { super(message); }
}

function pendingOperation(): Pending | null {
  const entry = sessionStorage.getItem(pendingKey);
  return entry ? JSON.parse(entry) as Pending : null;
}

async function sendOperation(operation: Pending) {
  sessionStorage.setItem(pendingKey, JSON.stringify(operation));
  try {
    await api(operation.mode, { method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Idempotency-Key': operation.key }, body: operation.body });
  } catch (failure) {
    if (failure instanceof ApiError && [404, 409, 422].includes(failure.status)) sessionStorage.removeItem(pendingKey);
    throw failure;
  }
  sessionStorage.removeItem(pendingKey);
}

async function api<T>(path: string, options?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch('/api/' + path, options);
  } catch {
    throw new Error('Нет связи с сервером. Проверьте, запущено ли приложение.');
  }
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(typeof body?.detail === 'string' ? body.detail : response.status === 422
      ? 'Проверьте дату, количество и денежные суммы.'
      : 'Сервер не смог выполнить запрос (' + response.status + ').', response.status);
  }
  return response.json();
}

function Table({ headings, rows }: { headings: string[]; rows: React.ReactNode[][] }) {
  if (!rows.length) return <p className="empty">Нет данных по выбранным условиям.</p>;
  return <div className="table-scroll"><table><thead><tr>{headings.map(title => <th scope="col" key={title}>{title}</th>)}</tr></thead>
    <tbody>{rows.map((row, i) => <tr key={i}>{row.map((cell, j) => <td key={j}>{cell}</td>)}</tr>)}</tbody>
  </table></div>;
}

function Breakdown({ rows }: { rows: { name: string; metrics: Metrics }[] }) {
  return <Table headings={['Название', 'Выручка', 'FIFO', 'Расходы', 'Прибыль', 'Маржа']}
    rows={rows.map(({ name, metrics: m }) => [name, money(m.revenue_cents), money(m.cogs_cents),
      money(m.expenses_cents), money(m.profit_cents), m.margin_percent.toLocaleString('ru-RU') + '%'])} />;
}

function Chart({ rows, interval }: { rows: Report['daily']; interval: Report['chart_interval'] }) {
  const scale = rows.reduce((max, row) => Math.max(max, Math.abs(Number(row.profit_cents)), Number(row.expenses_cents)), 1);
  if (!rows.length) return <p className="empty">Нет продаж за этот период.</p>;
  return <div className="chart">
    <div className="legend"><span>Прибыль</span><span>Расходы</span>
      {rows.some(row => Number(row.profit_cents) < 0) && <span className="loss-key">Убыток</span>}</div>
    {rows.map(row => <div className="chart-day" key={row.occurred_on}>
      <strong>{interval === 'period' ? 'Весь период' : day(row.occurred_on)}</strong>
      <div className="bars">
        <div className="track"><div className={Number(row.profit_cents) < 0 ? 'loss bar' : 'profit bar'} style={{ width: Math.abs(Number(row.profit_cents)) / scale * 100 + '%' }} /></div>
        <div className="track"><div className="expense bar" style={{ width: Number(row.expenses_cents) / scale * 100 + '%' }} /></div>
      </div>
      <div className="chart-values"><span aria-label="Прибыль">{money(row.profit_cents)}</span><span aria-label="Расходы">{money(row.expenses_cents)}</span></div>
    </div>)}
  </div>;
}

function cents(raw: FormDataEntryValue | null) {
  const value = String(raw || '0');
  if (!/^\d+(?:[.,]\d{1,2})?$/.test(value)) throw new Error('Введите сумму в рублях с точностью до копейки.');
  const [whole, fraction = ''] = value.split(/[.,]/);
  return Number(whole) * 100 + Number(fraction.padEnd(2, '0'));
}

function OperationForm({ mode, products, markets, saved, close }: {
  mode: Mode; products: Item[]; markets: Item[]; saved: () => void; close: () => void;
}) {
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const submitting = useRef(false);
  const sale = mode === 'sales';
  const price = sale ? 'unit_price_cents' : 'unit_cost_cents';
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting.current) return;
    submitting.current = true;
    const form = new FormData(event.currentTarget);
    setError('');
    setBusy(true);
    try {
      const payload = {
        product_id: Number(form.get('product_id')), occurred_on: form.get('occurred_on'),
        quantity: Number(form.get('quantity')), [price]: cents(form.get(price)),
        ...(sale ? { marketplace_id: Number(form.get('marketplace_id')),
          ...Object.fromEntries(Object.keys(labels).map(key => [key, cents(form.get(key))])) } : {}),
      };
      const body = JSON.stringify(payload);
      const previous = pendingOperation();
      if (previous && (previous.mode !== mode || previous.body !== body)) {
        throw new Error('Закройте форму и подтвердите результат предыдущего сохранения.');
      }
      await sendOperation(previous ?? { mode, key: crypto.randomUUID(), body });
      saved();
    } catch (failure) {
      setError((failure as Error).message);
    } finally {
      submitting.current = false;
      setBusy(false);
    }
  }
  return <section className="panel" id="operation">
    <div className="section-title"><h2>{sale ? 'Новая продажа' : 'Новое поступление'}</h2>
      <button type="button" className="secondary" onClick={close} disabled={busy}>Закрыть</button></div>
    <form className="fields" onSubmit={submit}>
      <label>Товар<select aria-label="Товар" name="product_id" required><option value="">Выберите товар</option>{products.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}</select></label>
      {sale && <label>Площадка<select aria-label="Площадка" name="marketplace_id" required><option value="">Выберите</option>{markets.map(m => <option key={m.id} value={m.id}>{m.name}</option>)}</select></label>}
      <label>Дата<input type="date" name="occurred_on" required /></label>
      <label>Количество<input type="number" name="quantity" min="1" max="1000000" step="1" required /></label>
      <label>{sale ? 'Цена продажи за единицу, ₽' : 'Цена закупки за единицу, ₽'}<input name={price} inputMode="decimal" placeholder="0,00" required /></label>
      {sale && Object.entries(labels).map(([key, label]) => <label key={key}>{label} за продажу, ₽<input name={key} inputMode="decimal" placeholder="0,00" /></label>)}
      {error && <p className="error" role="alert">{error}</p>}
      <button disabled={busy}>{busy ? 'Сохраняем…' : 'Сохранить'}</button>
    </form>
  </section>;
}

function SaleDetail({ sale, close, refreshReport }: {
  sale: Sale; close: () => void; refreshReport: () => void;
}) {
  const [detail, setDetail] = useState<Detail>();
  const [error, setError] = useState('');
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    heading.current?.focus({ preventScroll: true });
    let active = true;
    api<Detail>('sales/' + sale.id).then(value => { if (active) setDetail(value); })
      .catch(failure => { if (active) setError(failure.message); });
    return () => { active = false; };
  }, [sale.id]);
  useEffect(() => {
    if (detail || error) heading.current?.scrollIntoView({ block: 'start' });
  }, [detail, error]);
  const totals = detail?.metrics;
  const reportDiffers = detail && (saleFields.some(key => detail[key] !== sale[key]) ||
    (['revenue_cents', 'cogs_cents', 'expenses_cents'] as const).some(key => detail.metrics[key] !== sale[key]));
  return <section className="panel" aria-label="Детализация продажи">
    <div className="section-title"><h2 ref={heading} tabIndex={-1}>Продажа №{sale.id}{detail ? ' · ' + day(detail.occurred_on) : ''}</h2><button className="secondary" onClick={close}>Закрыть</button></div>
    {error ? <p role="alert" className="error">{error}</p> : detail && totals ? <>
      {reportDiffers && <div className="section-title">
        <p role="status">Данные продажи изменились после загрузки отчёта.</p>
        <button className="secondary" onClick={refreshReport}>Обновить отчёт</button>
      </div>}
      <p>Выручка {money(totals.revenue_cents)} − FIFO {money(totals.cogs_cents)} − расходы {money(totals.expenses_cents)} = <strong>{money(totals.profit_cents)}</strong></p>
      <h3>Партии FIFO</h3>
      <Table headings={['Партия', 'Дата прихода', 'Единиц', 'Цена закупки', 'Себестоимость']}
        rows={detail.allocations.map(a => [a.receipt_id, day(a.occurred_on), a.quantity, money(a.unit_cost_cents), money(a.total_cents)])} />
      <h3>Расходы</h3>
      <Table headings={['Статья', 'Сумма']} rows={detail.expenses.map(e => [labels[e.kind] || e.kind, money(e.amount_cents)])} />
    </> : <p role="status">Загрузка детализации…</p>}
  </section>;
}

function Pager({ title, offset, total, change }: {
  title: string; offset: number; total: number; change: (offset: number) => void;
}) {
  if (total <= pageSize && !offset) return null;
  return <div className="section-title" aria-label={title}>
    <span>{offset < total ? offset + 1 : 0}–{Math.min(offset + pageSize, total)} из {total}</span>
    <div className="actions">
      <button className="secondary" disabled={!offset} onClick={() => change(Math.max(offset - pageSize, 0))}>Назад</button>
      <button className="secondary" disabled={offset + pageSize >= total} onClick={() => change(offset + pageSize)}>Далее</button>
    </div>
  </div>;
}

function App() {
  const [products, setProducts] = useState<Item[]>([]);
  const [markets, setMarkets] = useState<Item[]>([]);
  const [report, setReport] = useState<Report>();
  const [filters, setFilters] = useState<Filters>(emptyFilters);
  const [revision, refresh] = useState(0);
  const [error, setError] = useState('');
  const [catalogError, setCatalogError] = useState('');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(true);
  const [mode, setMode] = useState<Mode>();
  const [saleId, setSaleId] = useState<number>();
  const [salesOffset, setSalesOffset] = useState(0);
  const [receiptsOffset, setReceiptsOffset] = useState(0);
  const [recovering, setRecovering] = useState(false);
  const recoveringRef = useRef(false);
  const [recoveryError, setRecoveryError] = useState('');
  const pending = !mode ? pendingOperation() : null;
  function applyFilters(next: Filters) {
    setSalesOffset(0);
    setReceiptsOffset(0);
    setSaleId(undefined);
    setFilters(next);
  }
  function saved() {
    setMode(undefined);
    setSaleId(undefined);
    setNotice('Операция сохранена. Отчёт обновляется.');
    refresh(value => value + 1);
  }
  async function recover() {
    if (!pending || recoveringRef.current) return;
    recoveringRef.current = true;
    setRecovering(true);
    setRecoveryError('');
    try {
      await sendOperation(pending);
      saved();
    } catch (failure) {
      setRecoveryError((failure as Error).message);
    } finally {
      recoveringRef.current = false;
      setRecovering(false);
    }
  }
  useEffect(() => {
    let active = true;
    Promise.all([api<Item[]>('products'), api<Item[]>('marketplaces')]).then(([items, channels]) => {
      if (active) { setProducts(items); setMarkets(channels); setCatalogError(''); }
    }).catch(failure => { if (active) setCatalogError(failure.message); });
    return () => { active = false; };
  }, [revision]);
  useEffect(() => {
    let active = true;
    const controller = new AbortController();
    setBusy(true);
    setError('');
    const params = new URLSearchParams(Object.entries(filters).filter(([, value]) => value));
    params.set('limit', String(pageSize));
    params.set('sales_offset', String(salesOffset));
    params.set('receipts_offset', String(receiptsOffset));
    api<Report>('analytics/summary?' + params, { signal: controller.signal }).then(value => { if (active) setReport(value); })
      .catch(failure => { if (active) { setError(failure.message); setReport(undefined); } })
      .finally(() => { if (active) setBusy(false); });
    return () => { active = false; controller.abort(); };
  }, [filters, revision, salesOffset, receiptsOffset]);
  const name = (items: Item[], id: number) => items.find(item => item.id === id)?.name ?? '№' + id;
  const selectFilter = (key: 'product_id' | 'marketplace_id', items: Item[], label: string) =>
    <label>{label}<select aria-label={label} value={filters[key]} onChange={event => applyFilters({ ...filters, [key]: event.target.value })}>
      <option value="">Все</option>{items.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
    </select></label>;
  const selectedSale = report?.sales.find(sale => sale.id === saleId);
  const cards = report && [
    ['Выручка', money(report.revenue_cents)], ['Себестоимость FIFO', money(report.cogs_cents)],
    ['Расходы', money(report.expenses_cents)], ['Прибыль', money(report.profit_cents)],
    ['Маржинальность', report.margin_percent.toLocaleString('ru-RU') + '%'],
    ['Товарные остатки', money(report.stock_value_cents), report.stock_quantity + ' шт.'],
  ];
  return <main>
    <header><div className="brand">EXPIM</div><div><p className="subtitle">Управленческая аналитика</p><h1>Обзор бизнеса</h1></div>
      <div className="actions"><button className="secondary" disabled={!!mode || !!pending} onClick={() => { setMode('receipts'); setNotice(''); }}>+ Поступление</button>
        <button disabled={!!mode || !!pending} onClick={() => { setMode('sales'); setNotice(''); }}>+ Продажа</button></div></header>
    <section className="panel filters" aria-label="Фильтры отчёта">
      <label>Начало периода<input type="date" value={filters.start} onChange={event => applyFilters({ ...filters, start: event.target.value })} /></label>
      <label>Конец периода<input type="date" value={filters.end} onChange={event => applyFilters({ ...filters, end: event.target.value })} /></label>
      {selectFilter('product_id', products, 'Товар')}{selectFilter('marketplace_id', markets, 'Площадка')}
      <button className="secondary" onClick={() => { applyFilters(emptyFilters); refresh(value => value + 1); }}>Сбросить</button>
    </section>
    {mode && <OperationForm key={mode} mode={mode} products={products} markets={markets} close={() => setMode(undefined)}
      saved={saved} />}
    {pending && <section className="panel"><p>Результат предыдущего сохранения неизвестен. Повтор использует тот же ключ операции.</p>
      <button disabled={recovering} onClick={() => void recover()}>Повторить сохранение</button></section>}
    {recoveryError && <p className="error" role="alert">{recoveryError}</p>}
    {notice && <p role="status">{!busy && !error ? 'Операция сохранена. Отчёт обновлён.' : notice}</p>}
    {(error || catalogError) && <div role="alert" className="error">{error || catalogError} <button className="secondary" onClick={() => refresh(value => value + 1)}>Повторить</button></div>}
    {busy && <p role="status">Загрузка отчёта…</p>}
    {report && cards && !busy && <>
      <section className="metrics" aria-label="Основные показатели">
        {cards.map(([label, value, sub]) => <article className={label === 'Прибыль' ? 'metric featured' : 'metric'} key={label}>
          <span>{label}</span><strong>{value}</strong>{sub && <small>{sub}</small>}
        </article>)}
      </section>
      <section className="panel"><h2>Прибыль и расходы {{
        day: 'по дням', month: 'по месяцам', year: 'по годам', period: 'за период',
      }[report.chart_interval]}</h2><Chart rows={report.daily} interval={report.chart_interval} /></section>
      <div className="columns">
        <section className="panel"><h2>Маркетплейсы</h2><Breakdown rows={report.by_marketplace.map(row => ({ name: name(markets, row.marketplace_id), metrics: row }))} /></section>
        <section className="panel"><h2>Товары</h2><Breakdown rows={report.by_product.map(row => ({ name: name(products, row.product_id), metrics: row }))} /></section>
      </div>
      <div className="columns">
        <section className="panel"><h2>Остатки</h2><p className="muted">Общий склад на конец периода. Учитывается фильтр товара.</p>
          <Table headings={['Товар', 'Единиц', 'Стоимость FIFO']} rows={report.stock.map(row => [name(products, row.product_id), row.quantity, money(row.value_cents)])} /></section>
        <section className="panel"><h2>Поступления</h2><p className="muted">Учитываются даты и товар. Поступления общие для площадок.</p>
          <Table headings={['Дата', 'Товар', 'Единиц', 'Цена закупки']} rows={report.receipts.map(row => [day(row.occurred_on), name(products, row.product_id), row.quantity, money(row.unit_cost_cents)])} />
          <Pager title="Страницы поступлений" offset={receiptsOffset} total={report.receipts_count} change={setReceiptsOffset} /></section>
      </div>
      <section className="panel">
        <h2>Продажи</h2>
        <Table headings={['Дата', 'Товар', 'Площадка', 'Единиц', 'Выручка', 'FIFO', 'Расходы', 'Прибыль', 'Расчёт']}
          rows={report.sales.map(row => [day(row.occurred_on), name(products, row.product_id), name(markets, row.marketplace_id),
            row.quantity, money(row.revenue_cents), money(row.cogs_cents), money(row.expenses_cents), money(row.profit_cents),
            <button id={'sale-detail-' + row.id} className="secondary compact" aria-expanded={saleId === row.id} aria-label={'Расчёт продажи №' + row.id}
              onClick={() => setSaleId(saleId === row.id ? undefined : row.id)}>Открыть</button>])} />
        <Pager title="Страницы продаж" offset={salesOffset} total={report.sales_count}
          change={offset => { setSaleId(undefined); setSalesOffset(offset); }} />
      </section>
      {selectedSale && <SaleDetail key={selectedSale.id + ':' + revision} sale={selectedSale}
        refreshReport={() => { setSaleId(undefined); refresh(value => value + 1); }} close={() => {
        document.getElementById('sale-detail-' + selectedSale.id)?.focus();
        setSaleId(undefined);
      }} />}
    </>}
  </main>;
}

createRoot(document.getElementById('root')!).render(<App />);

