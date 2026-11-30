// Share-page controller (webadmin/static/watch.js) mode transitions, run
// in a VM with fake mpegts.js, HevcSoftware and <video>.
// Usage: node watch_controller_test.cjs
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');

const src = fs.readFileSync(path.resolve(__dirname, '../../webadmin/static/watch.js'), 'utf8');
const tick = () => new Promise(r => setImmediate(r));

function page({hls = false, mse = true, playlistUp = true, owner = false, remoteDisabled = false, decoderOffline = false, play} = {}) {
  const env = {mse: 0, hlsLoads: 0, sw: null, mseEvents: null, timerMap: new Map(), nextTimer: 1,
               listeners: {}, now: 1e9};
  const status = {textContent: ''};
  const video = {
    disableRemotePlayback: remoteDisabled, currentTime: 0, paused: false, ended: false, error: null,
    canPlayType: () => (hls ? 'maybe' : ''),
    addEventListener: (n, f) => (env.listeners[n] ??= []).push(f),
    removeEventListener: (n, f) => { env.listeners[n] = (env.listeners[n] || []).filter(g => g !== f); },
    play: play || (() => Promise.resolve()), pause() {}, removeAttribute() {},
    load() { env.hlsLoads++; },
  };
  const box = {getAttribute: n => (n === 'data-hls-url' ? '/w/index.m3u8' : '1')};
  env.video = video;
  env.fire = (n) => (env.listeners[n] || []).slice().forEach(f => f());
  env.status = () => status.textContent;
  // timers that have not been cleared, run oldest first
  env.runTimers = () => {
    const t = [...env.timerMap.values()];
    env.timerMap.clear();
    t.forEach(fn => fn());
  };
  const ctx = {
    document: {getElementById: id => ({player: video, player1: video, status, status1: status, watch: box}[id])},
    location: {protocol: 'http:'},
    performance: {now: () => env.now},
    setTimeout: (fn, ms) => {
      const id = env.nextTimer++;
      if (ms !== 20000) env.timerMap.set(id, fn);
      return id;
    },
    clearTimeout: id => { env.timerMap.delete(id); },
    setInterval: () => 1, clearInterval() {},
    fetch: async url => (/index\.m3u8/.test(url) && !playlistUp
      ? {ok: false, status: 503} : {ok: true, status: 200, json: async () => ({token: 't'})}),
    mpegts: {
      isSupported: () => mse,
      Events: {ERROR: 'error', LOADING_COMPLETE: 'complete', MEDIA_INFO: 'info'},
      ErrorTypes: {MEDIA_ERROR: 'media', NETWORK_ERROR: 'network'},
      ErrorDetails: {MEDIA_CODEC_UNSUPPORTED: 'codec', MEDIA_FORMAT_UNSUPPORTED: 'format',
                     MEDIA_MSE_ERROR: 'mse'},
      createPlayer() {
        env.mse++;
        const ev = {};
        env.mseEvents = ev;
        return {on: (n, f) => { ev[n] = f; }, attachMediaElement(v) { v.disableRemotePlayback = true; }, load() {},
                pause() {}, unload() {}, detachMediaElement() {}, destroy() {}};
      },
    },
    HevcSoftware: {
      supported: () => true,
      attach: () => ({
        connect(getUrl, h) { env.sw = h; env.swStarts = (env.swStarts || 0) + 1; },
        stopWorker() {}, detach() {},
      }),
    },
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  if (decoderOffline) {
    ctx.document.currentScript = {getAttribute: () => '/decoder'};
    ctx.document.createElement = () => ({getContext: () => ({}), captureStream() {}});
    ctx.Worker = ctx.OffscreenCanvas = class {};
    ctx.WebAssembly = WebAssembly;
    const fetch = ctx.fetch;
    ctx.fetch = url => url === '/decoder' ? Promise.resolve({ok: false, status: 503}) : fetch(url);
    vm.runInContext(fs.readFileSync(path.resolve(__dirname, '../../webadmin/static/hevc-player.js'), 'utf8'), ctx);
  }
  if (owner) {
    const html = fs.readFileSync(path.resolve(__dirname, '../../webadmin/templates/video.html'), 'utf8');
    const script = html.split('<script>')[1].split('</script>')[0]
      .replace(/{% for s in slots[^]*?{% endfor %}/, "{n: 1, slot: 1, port: 1, token: 't'}")
      .replace(/{{ (host|token_url)\|tojson }}/g, "'test'");
    vm.runInContext(script, ctx);
  } else {
    vm.runInContext(src, ctx);
  }
  return env;
}

const tests = {
  async remotePlaybackRestoredForHls() {
    for (const remoteDisabled of [false, true]) {
      const p = page({hls: true, remoteDisabled});
      await tick();
      assert.equal(p.video.disableRemotePlayback, true);
      for (let i = 0; i < 3; i++) {
        p.mseEvents.error('network', 'x', {});
        p.mseEvents.complete();
        assert.equal(p.hlsLoads, i === 2 ? 1 : 0);
        p.runTimers();
        await tick();
      }
      assert.equal(p.hlsLoads, 1);
      assert.equal(p.video.disableRemotePlayback, remoteDisabled);
    }
  },
  async cleanClosesAfterWorkingMse() {
    const p = page({hls: true});
    await tick();
    p.fire('playing');
    for (let i = 0; i < 4; i++) {
      p.mseEvents.complete();
      assert.equal(p.hlsLoads, i === 3 ? 1 : 0);
      p.runTimers();
      await tick();
    }
  },
  async shareKeyframeHint() {
    const p = page();
    await tick();
    p.mseEvents.error('media', 'codec', {});
    p.sw.receiving();
    p.runTimers();
    assert.match(p.status(), /VPS\/SPS\/PPS/);
    p.sw.receiving();
    p.sw.frame(320, 180);
    p.runTimers();
    assert.match(p.status(), /Playing/);
  },
  async staleHlsPlayRejection() {
    let rejectPlay;
    const p = page({mse: false, hls: true, play: () => new Promise((_, reject) => { rejectPlay = reject; })});
    for (let i = 0; i < 2; i++) {
      p.video.error = {code: 4};
      p.fire('error');
      await tick();
    }
    rejectPlay(new Error('player detached'));
    await tick();
    assert.match(p.status(), /Connecting.*software/);
  },
  async decoderCompileFailures() {
    const script = fs.readFileSync(path.resolve(__dirname, '../../webadmin/static/hevc-player.js'), 'utf8');
    for (const blocked of [false, true]) {
      let downloads = 0;
      const ctx = {
        document: {currentScript: {getAttribute() {}}, createElement: () => ({getContext() {}})},
        WebAssembly: blocked ? {compile: async () => { throw new Error('blocked'); }} : WebAssembly,
        fetch: async () => ({ok: true, text: async () => '', arrayBuffer: async () => {
          downloads++;
          return new ArrayBuffer(8);
        }}),
      };
      ctx.window = ctx;
      vm.runInNewContext(script, ctx);
      const engine = ctx.HevcSoftware.attach({}, {});
      for (let i = 1; i <= 3; i++) {
        const fatal = await new Promise(resolve => {
          engine.connect(() => {}, {error: (msg, native, fatal) => resolve(fatal)});
        });
        assert.equal(fatal, blocked || i === 3);
        assert.equal(downloads, blocked ? 1 : i);
      }
    }
  },
  async blobWorkerPolicyFailure() {
    const script = fs.readFileSync(path.resolve(__dirname, '../../webadmin/static/hevc-player.js'), 'utf8');
    for (const synchronous of [true, false]) {
      const ctx = {
        document: {currentScript: {getAttribute() {}}, createElement: () => ({getContext() {}})},
        URL, Blob, WebAssembly: {compile: async () => ({})},
        fetch: async () => ({ok: true, text: async () => '', arrayBuffer: async () => new ArrayBuffer(8)}),
        Worker: class {
          constructor() {
            if (synchronous) throw new DOMException('blocked', 'SecurityError');
          }
          postMessage() { setImmediate(() => this.onerror({preventDefault() {}})); }
          terminate() {}
        },
      };
      ctx.window = ctx;
      vm.runInNewContext(script, ctx);
      const engine = ctx.HevcSoftware.attach({}, {});
      const fatal = await new Promise(resolve => {
        engine.connect(() => {}, {error: (msg, native, fatal) => resolve(fatal)});
      });
      assert.equal(fatal, true);
    }
  },
  async hevcRejectedThenH264ReturnsToMse() {
    const p = page();
    await tick();
    assert.equal(p.mse, 1);
    p.mseEvents.error('media', 'mse', {code: 9, msg: 'not supported'});
    assert.equal(p.swStarts, 1, 'software not tried');
    // HEVC confirmed, publisher goes before a keyframe, comes back as H.264
    p.sw.receiving();
    p.sw.ended();
    await tick(); await tick();
    p.runTimers();
    await tick();
    p.sw.error('stream is not HEVC (type 0x1b)', true, false);
    await tick();
    assert.equal(p.mse, 2, 'MSE not retried for H.264');
  },
  async glitchOnWorkingMseRetriesMse() {
    const p = page();
    await tick();
    p.fire('playing');
    // element decode errors on a stream that was playing, then the
    // worker says H.264
    for (let i = 0; i < 3; i++) {
      p.now += 2000;   // separate glitches, not one counted twice
      p.video.error = {code: 3, message: 'decode'};
      p.fire('error');
    }
    assert.equal(p.swStarts, 1, 'element errors not routed to software');
    p.sw.error('stream is not HEVC (type 0x1b)', true, false);
    await tick();
    assert.equal(p.mse, 2, 'gave up: ' + p.status());
  },
  async softwareThatNeverConnectsFallsBackToHls() {
    const p = page({hls: true});
    await tick();
    p.mseEvents.error('media', 'codec', {});
    for (let i = 0; i < 3; i++) {
      p.sw.ended();
      await tick(); await tick();
      if (i < 2) { p.runTimers(); await tick(); }
    }
    assert.ok(p.hlsLoads >= 1, 'no HLS fallback: ' + p.status());
  },
  async decodeErrorsDoNotRuleOutMseForH264() {
    // repeated decode errors (not a codec rejection), then the worker
    // says H.264, with no HLS to fall back to: MSE gets another go
    const p = page();
    await tick();
    for (let i = 0; i < 3; i++) {
      p.now += 2000;
      p.mseEvents.error('media', 'decode', {msg: 'decode'});
    }
    assert.equal(p.swStarts, 1);
    p.sw.error('stream is not HEVC (type 0x1b)', true, false);
    await tick();
    assert.equal(p.mse, 2, 'gave up: ' + p.status());
  },
  async hlsErrorsWhileDownStayOnHls() {
    // without MSE, element errors while the playlist is unavailable mean
    // the stream is down, not that the codec is unplayable
    for (const up of [false, true]) {
      const p = page({mse: false, hls: true, playlistUp: up});
      await tick();
      for (let i = 0; i < 2; i++) {
        p.video.error = {code: 4, message: ''};
        p.fire('error');
        await tick(); await tick(); await tick();
      }
      assert.equal(!!p.swStarts, up, up ? 'software not tried' : 'switched while down');
    }
  },
  async oneElementErrorRetriesMse() {
    const p = page();
    await tick();
    p.video.error = {code: 3, message: 'decode'};
    p.fire('error');
    assert.equal(p.swStarts, undefined, 'one decode error left MSE');
    p.runTimers();
    await tick();
    assert.equal(p.mse, 2, 'MSE not retried');
  },
  async hlsTakenForTheSocketReturnsToIt() {
    // the video port fails three times, HLS then never plays: back to MSE
    const p = page({hls: true});
    await tick();
    for (let i = 0; i < 3; i++) {
      p.mseEvents.error('network', 'x', {});
      p.runTimers();
      await tick();
    }
    assert.equal(p.hlsLoads, 1, 'no HLS fallback');
    for (let i = 0; i < 6 && p.mse < 4; i++) {
      p.video.error = {code: 2, message: ''};
      p.fire('error');
      await tick(); await tick();
      p.runTimers();
      await tick(); await tick();
    }
    assert.equal(p.mse, 4, 'stayed on HLS: ' + p.status());
  },
  async rejectedHevcThenH264BeforeConfirmReturnsToMse() {
    // MSE rejects HEVC outright, but the publisher is H.264 by the time the
    // worker looks; no HLS here: MSE must get another go
    const p = page();
    await tick();
    p.mseEvents.error('media', 'codec', {});
    p.sw.error('stream is not HEVC (type 0x1b)', true, false);
    await tick();
    assert.equal(p.mse, 2, 'not retried: ' + p.status());
  },
  async hlsThatNeverPlaysTriesSoftware() {
    // no MSE; HLS keeps failing with the playlist down (long GOP HEVC)
    const p = page({mse: false, hls: true, playlistUp: false});
    await tick();
    for (let i = 0; i < 6 && !p.swStarts; i++) {
      p.video.error = {code: 2, message: ''};
      p.fire('error');
      await tick(); await tick();
      p.runTimers();
      await tick(); await tick();
    }
    assert.equal(p.swStarts, 1, 'software never tried: ' + p.status());
  },
  async oneGlitchCountsOnce() {
    // a glitch raising both an element and an mpegts.js error, twice:
    // two errors, not four, so MSE keeps going
    const p = page();
    await tick();
    for (let i = 0; i < 2; i++) {
      p.now += 5000;
      p.video.error = {code: 3, message: 'decode'};
      p.fire('error');
      p.mseEvents.error('media', 'decode', {msg: 'decode'});
    }
    assert.equal(p.swStarts, undefined, 'left MSE after two glitches');
  },
  async socketClosingBeforePlaybackFallsBackToHls() {
    const p = page({hls: true});
    await tick();
    for (let i = 0; i < 3 && !p.hlsLoads; i++) {
      p.mseEvents.complete();
      p.runTimers();
      await tick(); await tick();
    }
    assert.equal(p.hlsLoads, 1, 'no HLS after repeated early closes');
  },
  async pausedSoftwarePlaybackSaysSo() {
    const p = page();
    await tick();
    p.mseEvents.error('media', 'codec', {});
    p.video.paused = true;
    p.sw.frame(640, 360);
    assert.match(p.status(), /press play|Paused/);
  },
  async flappingIsBounded() {
    // MSE rejects it, software confirms HEVC then calls it H.264, over
    // and over, never showing a picture: the flip guard must stop it
    const p = page();
    await tick();
    for (let i = 0; i < 10; i++) {
      p.mseEvents.error('media', 'codec', {});
      p.sw.receiving();
      p.sw.error('stream is not HEVC (type 0x1b)', true, false);
      await tick();
    }
    assert.ok(p.mse + p.swStarts <= 8, p.mse + ' MSE and ' + p.swStarts + ' software attempts');
    assert.match(p.status(), /cannot play.*Retrying every 30 s/);
    // and it does try again later
    const before = p.mse + p.swStarts;
    p.runTimers();
    await tick();
    assert.ok(p.mse + p.swStarts > before, 'no later retry');
  },
};

for (const owner of [false, true]) {
  const name = owner ? 'owner' : 'share';
  tests[name + 'DownloadFailuresRetryMse'] = async () => {
    const p = page({owner, decoderOffline: true});
    await tick();
    p.mseEvents.error('media', 'codec', {});
    await tick();
    for (let i = 0; i < 4 && p.mse === 1; i++) {
      p.runTimers();
      await tick();
    }
    assert.equal(p.mse, 2);
  };
  tests[name + 'PauseAfterReplacementStarts'] = async () => {
    let plays = 0;
    const p = page({owner, play() { plays++; return Promise.resolve(); }});
    await tick();
    p.mseEvents.complete();
    p.runTimers();
    await tick();
    p.fire('play');
    p.video.paused = true;
    p.fire('pause');
    p.mseEvents.complete();
    p.runTimers();
    await tick();
    assert.equal(plays, 2);
  };
  tests[name + 'StalePlayRejection'] = async () => {
    let rejectPlay;
    const p = page({owner, play: () => new Promise((_, reject) => { rejectPlay = reject; })});
    await tick();
    p.mseEvents.error('media', 'codec', {});
    rejectPlay(new Error('player detached'));
    await tick();
    assert.match(p.status(), /Connecting.*software/);
  };
}

(async () => {
  let failed = 0;
  for (const [name, fn] of Object.entries(tests)) {
    try {
      await fn();
      console.log('PASS ' + name);
    } catch (e) {
      failed++;
      console.log('FAIL ' + name + ': ' + (e.stack || e));
    }
  }
  console.log('DONE ' + Object.keys(tests).length + ' tests, ' + failed + ' failed');
  process.exitCode = failed ? 1 : 0;
})();
