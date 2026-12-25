import { chromium, firefox } from 'playwright';
import { spawn, execFileSync } from 'node:child_process';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { createServer } from 'node:net';
import { performance } from 'node:perf_hooks';

const current = process.cwd();
const source = resolve(process.argv[2] || current);
const python = process.env.EXPIM_PYTHON || 'python';
const sizes = process.argv[3] ? [Number(process.argv[3])] : [100, 1000, 10000, 100000];
for (const operations of sizes) {
  const dir = await mkdtemp(join(tmpdir(), 'expim-browser-perf-'));
  const reservation = createServer();
  await new Promise(resolve => reservation.listen(0, '127.0.0.1', resolve));
  const port = reservation.address().port;
  await new Promise(resolve => reservation.close(resolve));
  const env = {...process.env, EXPIM_DATA_DIR:dir};
  execFileSync(python,[join(current,'tests/benchmark.py'),source,String(operations),'seed'],{cwd:source,env});
  const server = spawn(python,['-m','uvicorn','backend.main:app','--port',String(port)],{cwd:source,env,stdio:'ignore'});
  let browser;
  const url = 'http://127.0.0.1:' + port;
  try {
    let ready = false;
    for (let i=0;i<200;i++) {
      if (await fetch(url+'/api/health').then(r=>r.ok).catch(()=>false)) { ready=true; break; }
      if (server.exitCode !== null) break;
      await new Promise(resolve=>setTimeout(resolve,100));
    }
    if (!ready) throw new Error('Backend startup exceeded 20 seconds');
    const firefoxRun = process.env.EXPIM_BENCH_BROWSER === 'firefox';
    browser = firefoxRun ? await firefox.launch({headless:true}) :
      await chromium.launch({headless:true,...(process.env.EXPIM_CHROME_CHANNEL ? {channel:process.env.EXPIM_CHROME_CHANNEL}:{})});
    const page = await browser.newPage({viewport:{width:1440,height:900}});
    page.setDefaultTimeout(15000);
    await page.addInitScript(() => {
      if (PerformanceObserver.supportedEntryTypes.includes('longtask')) {
        window.auditTasks = [];
        new PerformanceObserver(list => window.auditTasks.push(...list.getEntries().map(entry=>entry.duration)))
          .observe({type:'longtask',buffered:true});
      }
    });
    const start = performance.now();
    await page.goto(url, {waitUntil:'domcontentloaded'});
    await page.locator('.metric strong').first().waitFor();
    await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
    const dashboardMs = Math.round(performance.now()-start);
    const initial = await page.evaluate(()=>({ rows:document.querySelectorAll('tbody tr').length,
      longTaskMs:window.auditTasks ? Math.max(0,...window.auditTasks) : null, dom:document.querySelectorAll('*').length }));
    if (source === resolve(current) && operations > 100) {
      const pager = page.locator('[aria-label="Страницы продаж"]');
      await pager.getByRole('button',{name:'Далее'}).click();
      await page.getByRole('button',{name:'Расчёт продажи №51',exact:true}).waitFor();
      await pager.getByRole('button',{name:'Назад'}).click();
      await page.getByRole('button',{name:'Расчёт продажи №1',exact:true}).waitFor();
    }
    const filter = performance.now();
    await Promise.all([page.waitForResponse(response => response.url().includes('end=2027-01-02')),
      page.getByLabel('Конец периода',{exact:true}).fill('2027-01-02')]);
    await page.locator('.metric strong').first().waitFor();
    await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
    console.log(JSON.stringify({operations,dashboardMs,filterMs:Math.round(performance.now()-filter),...initial}));
  } catch (error) {
    console.log(JSON.stringify({operations,error:String(error)}));
  } finally {
    await browser?.close();
    if (server.exitCode === null) {
      const stopped = new Promise(resolve=>server.once('exit',resolve));
      server.kill();
      await stopped;
    }
    await rm(dir,{recursive:true,force:true});
  }
}

