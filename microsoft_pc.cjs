// Snapshot the public Windows PC browse list through its normal Load more control.
// Run with playwright-core installed and CHROME_PATH set to a Chromium executable.
const {chromium} = require('playwright-core');
const fs = require('node:fs');
const target = process.argv[2] || 'pc.json';
const url = 'https://www.xbox.com/en-us/games/all-games/pc?PlayWith=PC';
(async () => {
  const browser = await chromium.launch({executablePath:process.env.CHROME_PATH});
  try {
    const page = await browser.newPage({locale:'en-US', reducedMotion:'reduce'});
    await page.route('**/*', route => ['image','font','media'].includes(route.request().resourceType())
      ? route.abort() : route.continue());
    await page.goto(url, {waitUntil:'domcontentloaded',timeout:45000});
    const more = page.getByRole('button',{name:'Load more',exact:true});
    await more.waitFor({timeout:20000});
    const sort = process.argv[3];
    if (sort) {
      await page.getByRole('button',{name:/Sort by/}).click();
      await page.getByText(sort,{exact:true}).last().click();
      await page.waitForURL(/orderby=/);
      await more.waitFor({timeout:20000});
    }
    const totals = await page.locator('body').innerText();
    const total = Number(totals.match(/([0-9,]+) games\)/i)?.[1].replaceAll(',',''));
    if (!total) throw Error('Unrecognized PC game total: '+totals.slice(0,280));
    const links = page.locator('a[href*="/games/store/"]:not([href*="icid="])');
    let products = {};
    let previous = 0;
    let unmatched = 0;
    const limit = Number(process.env.MS_PC_PAGES || Math.ceil(total / 25)+5);
    for (let turn=0; turn<limit; turn++) {
      const rows = await links.evaluateAll(nodes=>nodes.map(a=>[a.href,a.innerText.split('\n')[0]]));
      products = {};
      unmatched = 0;
      for (const [href,name] of rows) {
        const link = new URL(href);
        const match = link.origin==='https://www.xbox.com' && link.pathname.match(/^\/en-us\/games\/store\/(?:[^/]+\/)?([a-z0-9]{12})\/?$/i);
        if (match) products[match[1].toLowerCase()]={name,url:href.split('?')[0]};
        else unmatched++;
      }
      const count = Object.keys(products).length;
      if (turn%10===0 || rows.length>=total) console.log({turn,total,links:rows.length,count});
      if (!count || rows.length<=previous) throw Error('No progress loading PC products');
      previous=rows.length;
      fs.writeFileSync(target+'.tmp',JSON.stringify({url,sort,total,links:rows.length,unmatched,
        duplicates:rows.length-count-unmatched,products}));
      fs.renameSync(target+'.tmp',target);
      if (turn+1===limit || rows.length>=total || !await more.isVisible()) break;
      await page.waitForTimeout(1000);
      await more.click({timeout:10000});
      await links.nth(previous).waitFor({state:'attached',timeout:20000});
    }
    if (!previous || unmatched) throw Error('Invalid PC links. See saved count.');
    if (previous!==total) console.warn('Partial PC snapshot',previous,total);
  } finally {await browser.close()}
})().catch(e=>{console.error(e.message);process.exitCode=1});
