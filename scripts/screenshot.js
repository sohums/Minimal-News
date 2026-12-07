// Takes docs/screenshot.png of the unlocked page, served from the repo checkout.
const { chromium } = require('playwright');
(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1280, height: 900 }, deviceScaleFactor: 2 });
  await p.goto('http://localhost:8765/index.html');
  await p.fill('#pw', process.env.SITE_PASSWORD);
  await p.click('#unlock');
  await p.waitForFunction(() => !/unavailable|–°/.test(document.getElementById('wx').innerText), null, { timeout: 30000 }).catch(() => {});
  await p.waitForTimeout(3000);
  await p.screenshot({ path: 'docs/screenshot.png', fullPage: true });
  await b.close();
})();
