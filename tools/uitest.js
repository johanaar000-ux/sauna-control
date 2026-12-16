const puppeteer = require('puppeteer-core');
const BASE = 'http://localhost:8765';
(async () => {
  const browser = await puppeteer.launch({ executablePath: '/usr/bin/google-chrome', headless: 'new', args: ['--no-sandbox'] });
  const page = await browser.newPage();
  await page.setViewport({ width: 390, height: 844, deviceScaleFactor: 2, isMobile: true, hasTouch: true });
  const errors = [];
  page.on('pageerror', e => errors.push(String(e)));
  page.on('console', m => { if (m.type() === 'error') errors.push(m.text()); });
  const out = '/workspace/sauna-control/tools/shots/';
  require('fs').mkdirSync(out, { recursive: true });

  await page.goto(BASE, { waitUntil: 'networkidle0' });
  await page.screenshot({ path: out + '1-login.png' });
  await page.type('#pin', '0000'); await page.click('#pinBtn');
  await new Promise(r => setTimeout(r, 800));
  console.log('wrong pin msg:', await page.$eval('#loginMsg', e => e.textContent));
  await page.type('#pin', '2468'); await page.click('#pinBtn');
  await new Promise(r => setTimeout(r, 800));
  await page.screenshot({ path: out + '2-who.png' });
  const names = await page.$$eval('#whoList button', bs => bs.map(b => b.textContent));
  console.log('names:', names);
  await page.$$eval('#whoList button', bs => bs[1].click());
  await new Promise(r => setTimeout(r, 1200));
  await page.screenshot({ path: out + '3-main-off.png' });
  console.log('off state:', await page.evaluate(() => ({ pill: pill.textContent, cur: curTemp.textContent, ready: ready.textContent, label: powerLabel.textContent })));

  // wheel: scroll to a different value
  const before = await page.$eval('#wheel', w => w.scrollTop);
  await page.$eval('#wheel', w => { w.scrollTop = w.scrollTop + 52 * 3; });
  await new Promise(r => setTimeout(r, 2500));
  const sel = await page.$eval('#wheel .it.sel', e => e.textContent);
  const st = await page.evaluate(async () => (await fetch('/api/status')).json());
  console.log('wheel before', before, 'selected', sel, 'server target_f', st.target_f);

  await page.click('#power');
  await new Promise(r => setTimeout(r, 400));
  await page.screenshot({ path: out + '4-confirm.png' });
  console.log('confirm text:', await page.$eval('#confirmText', e => e.textContent));
  await page.click('#yesOn');
  await new Promise(r => setTimeout(r, 5000));
  await page.screenshot({ path: out + '5-main-on.png' });
  console.log('on state:', await page.evaluate(() => ({ pill: pill.textContent, cur: curTemp.textContent, ready: ready.textContent, label: powerLabel.textContent, msg: msg.textContent })));
  await page.click('#power');
  await new Promise(r => setTimeout(r, 5000));
  console.log('after off:', await page.evaluate(() => ({ pill: pill.textContent, ready: ready.textContent, label: powerLabel.textContent })));
  await page.screenshot({ path: out + '6-after-off.png' });
  const cookies = await page.cookies();
  console.log('cookie httponly:', cookies.map(c => [c.name, c.httpOnly, c.sameSite]));
  console.log('errors:', errors);
  await browser.close();
})();
