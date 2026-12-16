const puppeteer = require('puppeteer-core');
(async () => {
  const b = await puppeteer.launch({ executablePath: '/usr/bin/google-chrome', headless: 'new', args: ['--no-sandbox'] });
  const p = await b.newPage();
  p.on('console', m => console.log('console', m.type(), m.text()));
  p.on('pageerror', e => console.log('pageerror', String(e)));
  p.on('requestfailed', r => console.log('failed', r.url()));
  await p.goto('http://localhost:8765', { waitUntil: 'networkidle0' });
  console.log(await p.evaluate(() => ['login','who','main'].map(i => i + ':' + document.getElementById(i).className).join(' ')));
  console.log(await p.evaluate(async () => JSON.stringify(await (await fetch('/api/me')).json())));
  await b.close();
})();
