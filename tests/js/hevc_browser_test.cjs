// Browser check of the HEVC software fallback, driven by test_hevc_browser.py.
// Usage: node hevc_browser_test.cjs <base-url> <share-path> <port1> <passphrase>
// Prints "STAGE <name>" and waits for a line on stdin before the next stage.
'use strict';
const assert = require('node:assert/strict');
const readline = require('node:readline');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const [base, sharePath, port1, pass] = process.argv.slice(2);
const lines = readline.createInterface({input: process.stdin})[Symbol.asyncIterator]();
async function stage(name) {
  console.log('STAGE ' + name);
  await lines.next();
}

// What a browser without HEVC decode does: refuse the SourceBuffer.
function rejectHevc() {
  const add = MediaSource.prototype.addSourceBuffer;
  MediaSource.prototype.addSourceBuffer = function (type) {
    if (/hvc1|hev1/.test(type)) throw new DOMException('Unsupported codec', 'NotSupportedError');
    return add.call(this, type);
  };
  const is = MediaSource.isTypeSupported;
  MediaSource.isTypeSupported = type => !/hvc1|hev1/.test(type) && is.call(MediaSource, type);
}

// Sample the picture twice; it must have detail and be moving.
async function moving(page, sel) {
  const sample = () => page.$eval(sel, v => {
    const c = document.createElement('canvas');
    c.width = 32; c.height = 18;
    const ctx = c.getContext('2d');
    ctx.drawImage(v, 0, 0, 32, 18);
    return Array.from(ctx.getImageData(0, 0, 32, 18).data).filter((_, i) => i % 4 !== 3);
  });
  const a = await sample();
  assert.ok(Math.max(...a) - Math.min(...a) > 100, 'flat picture');
  await page.waitForTimeout(600);
  assert.notDeepEqual(await sample(), a, 'picture is not moving');
}

async function waitStatus(page, sel, re, timeout = 30000) {
  await page.waitForFunction(([s, src]) => new RegExp(src).test(document.querySelector(s).textContent),
                             [sel, re.source], {timeout});
}

(async () => {
  if (!process.env.CHROME) throw new Error('set CHROME to the browser binary');
  const browser = await chromium.launch({
    executablePath: process.env.CHROME,
    args: ['--no-proxy-server', '--autoplay-policy=no-user-gesture-required'],
  });
  try {
    const page = await browser.newPage();
    page.on('console', m => { if (m.type() === 'error') console.log('console: ' + m.text()); });
    await page.addInitScript(rejectHevc);

    await page.goto(base + '/login');
    await page.fill('input[name=port]', port1);
    await page.fill('input[name=passphrase]', pass);
    await Promise.all([page.waitForNavigation(), page.click('input[type=submit]')]);
    await page.goto(base + '/video/');

    // record every status line, to see reconnects happen
    const watchStatus = (pg, sel) => pg.evaluate(sel => {
      window.__st = [];
      const el = document.querySelector(sel);
      new MutationObserver(() => window.__st.push(el.textContent))
        .observe(el, {childList: true, characterData: true, subtree: true});
    }, sel);

    // HEVC: native rejected, software decoder plays it
    await waitStatus(page, '#status1', /Playing HEVC \d+×\d+ \(software decoder\)/);
    assert.ok(await page.$eval('#player1', v => !!v.srcObject));
    await moving(page, '#player1');

    // the public share page takes the same path
    const share = await browser.newPage();
    share.on('console', m => { if (m.type() === 'error') console.log('share console: ' + m.text()); });
    await share.addInitScript(rejectHevc);
    await share.goto(base + sharePath);
    await waitStatus(share, '#status', /Playing \d+×\d+ \(software decoder\)/);
    await moving(share, '#player');
    await stage('hevc');

    // the publisher switched to H.264: both pages back to native playback
    await waitStatus(page, '#status1', /^Playing (?!HEVC).*\d+×\d+$/, 45000);
    assert.ok(await page.$eval('#player1', v => !v.srcObject));
    await moving(page, '#player1');
    await waitStatus(share, '#status', /^Playing \d+×\d+$/, 45000);
    assert.ok(await share.$eval('#player', v => !v.srcObject));
    await moving(share, '#player');
    await stage('h264');

    // and HEVC again
    await waitStatus(page, '#status1', /^Playing HEVC .*\(software decoder\)/, 45000);
    await moving(page, '#player1');
    await waitStatus(share, '#status', /^Playing .*\(software decoder\)/, 45000);
    await moving(share, '#player');

    // a user pause holds, including across a publisher restart
    await page.$eval('#player1', v => v.pause());
    const t = await page.$eval('#player1', v => v.currentTime);
    await page.waitForTimeout(500);
    assert.ok(Math.abs(await page.$eval('#player1', v => v.currentTime) - t) < 0.1, 'pause did not hold');
    await watchStatus(page, '#status1');
    await stage('restart');
    await page.waitForFunction(() => window.__st.some(t => /ended|Connecting|Receiving/.test(t)),
                               null, {timeout: 45000});
    // decoding again, and the page says the video is paused, not playing
    await waitStatus(page, '#status1', /^Paused$/, 45000);
    await page.waitForTimeout(1000);
    assert.ok(await page.$eval('#player1', v => v.paused), 'reconnect resumed a paused video');
    await page.$eval('#player1', v => v.play());
    await waitStatus(page, '#status1', /^Playing HEVC .*\(software decoder\)/);
    await moving(page, '#player1');
    console.log('PASS');
  } finally {
    await browser.close();
  }
})().then(() => process.exit(0),
           e => { console.log('FAIL ' + (e.stack || e)); process.exit(1); });
