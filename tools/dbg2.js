const puppeteer = require('puppeteer-core');
(async () => {
  const b = await puppeteer.launch({ executablePath: '/usr/bin/google-chrome', headless: 'new', args: ['--no-sandbox'] });
  const p = await b.newPage();
  await p.goto('http://localhost:8765', { waitUntil: 'networkidle0' });
  console.log(await p.evaluate(() => { try { $; return 'dollar exists: ' + typeof $ + ' ' + String($).slice(0,80); } catch (e) { return 'err ' + e; } }));
  console.log(await p.evaluate(() => typeof window.me + ' ' + typeof boot));
  await b.close();
})();
