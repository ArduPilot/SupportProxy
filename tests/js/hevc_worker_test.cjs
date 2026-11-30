// Runs webadmin/static/hevc-worker.js in a simulated worker, decoding a real
// HEVC MPEG-TS fixture through the shipped WASM. Usage: node hevc_worker_test.cjs
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const zlib = require('node:zlib');
const assert = require('node:assert/strict');

const root = path.resolve(__dirname, '../..');
const workerSrc = fs.readFileSync(path.join(root, 'webadmin/static/hevc-worker.js'), 'utf8');
const gluePath = path.join(root, 'webadmin/static/vendor/hevc/hevc-codec.js');
const wasm = zlib.gunzipSync(fs.readFileSync(path.join(root, 'webadmin/static/vendor/hevc/hevc-codec.wasm.gz')));
const fixture = fs.readFileSync(path.join(root, 'tests/fixtures/hevc_320x180_bframes.ts'));
// a keyframe every third picture
const shortGop = fs.readFileSync(path.join(root, 'tests/fixtures/hevc_160x90_gop3.ts'));
const {TsDemux, findEntryPoint, crc32} = require(path.join(root, 'webadmin/static/hevc-worker.js'));

// Run one worker over `chunks`; resolves with everything it posted.
// clockAt(i) sets the worker's clock before chunk i is delivered.
// asyncAck: acknowledge displayed frames later, as a page does.
function runWorker(chunks, {clockAt = () => 0, asyncAck = false, wasm: wasmIn = wasm} = {}) {
  return new Promise((resolve, reject) => {
    const out = {frames: [], messages: []};
    let clock = 0;
    let ws = null;
    const ctx = {
      console, Math, Uint8Array, Uint8ClampedArray, Uint32Array, Map, Promise, Error,
      WebAssembly, TextDecoder, setTimeout, clearTimeout,
      performance: {now: () => clock},
      ImageData: class { constructor(d, w, h) { this.data = d; this.width = w; this.height = h; } },
      OffscreenCanvas: class {
        constructor(w, h) { this.width = w; this.height = h; this.last = null; }
        getContext() { return {putImageData: img => { this.last = img; }}; }
        transferToImageBitmap() {
          const d = this.last.data;
          let lo = 255, hi = 0;
          for (let i = 0; i < d.length; i += 4 * 97) { lo = Math.min(lo, d[i]); hi = Math.max(hi, d[i]); }
          return {width: this.width, height: this.height, range: hi - lo};
        }
      },
      WebSocket: class {
        constructor(url) {
          ws = this;
          this.url = url;
          setTimeout(() => {
            const send = async () => {
              for (let i = 0; i < chunks.length; i++) {
                const c = chunks[i];
                if (!ws) return;
                clock = clockAt(i);
                this.onmessage({data: c.buffer.slice(c.byteOffset, c.byteOffset + c.length)});
                if (asyncAck) await new Promise(r => setImmediate(r));
              }
              if (ws && this.onclose) this.onclose({code: 1000});
            };
            send();
          }, 0);
        }
        close() { ws = null; }
      },
      importScripts(file) {
        assert.equal(file, 'GLUE');
        const glue = fs.readFileSync(gluePath, 'utf8');
        vm.runInContext(glue + '\nthis.HevcDecoder = HevcDecoder;', ctx);
      },
      postMessage(msg) {
        if (msg.frame) {
          out.frames.push({...msg.frame, lag: msg.lag, pts: msg.pts, t: clock});
          if (asyncAck) setImmediate(() => ctx.onmessage({data: 'displayed'}));
          else ctx.onmessage({data: 'displayed'});
          return;
        }
        out.messages.push(msg);
        if (msg.ready) ctx.onmessage({data: {cmd: 'open', url: 'ws://test/v1'}});
        if (msg.ended || msg.error) resolve(out);
      },
    };
    ctx.self = ctx;
    ctx.location = {href: 'http://test/static/hevc-worker.js'};
    vm.createContext(ctx);
    vm.runInContext(workerSrc, ctx);
    Promise.resolve(ctx.onmessage({data: {cmd: 'init', glue: 'GLUE', wasm: wasmIn}})).catch(reject);
  });
}


// Elementary stream units (one per PES) with PTS, from a TS.
function esUnits(ts) {
  const units = [];
  const d = new TsDemux({
    codec() {}, loss() {}, discontinuity() {},
    es(bytes, pts, start) {
      if (start) units.push({pts, parts: []});
      units[units.length - 1].parts.push(Buffer.from(bytes));
    },
  });
  d.feed(ts);
  return units.map(u => ({pts: u.pts, es: Buffer.concat(u.parts)}));
}

// Remux units as TS with video PID 0x100. firstPayload limits the PES's
// first packet (the rest is adaptation stuffing), so the header can span
// packets; finite writes real PES lengths; group puts several units in one PES.
function mux(units, {firstPayload = 184, finite = false, group = 1, perUnit = false} = {}) {
  const out = [];
  let cc = 0;
  const pkt = (pusi, payload) => {
    const p = Buffer.alloc(188, 0xFF);
    p[0] = 0x47; p[1] = (pusi ? 0x40 : 0) | 0x01; p[2] = 0x00;
    const stuff = 184 - payload.length;
    if (stuff > 0) {
      p[3] = 0x30 | cc;
      p[4] = stuff - 1;
      if (stuff > 1) p[5] = 0x00;
      payload.copy(p, 4 + stuff);
    } else {
      p[3] = 0x10 | cc;
      payload.copy(p, 4);
    }
    cc = (cc + 1) & 15;
    out.push(p);
  };
  const psi = (pid, body) => {
    const sec = Buffer.concat([body, Buffer.alloc(4)]);
    sec.writeUInt32BE(crc32(sec.subarray(0, sec.length - 4)), sec.length - 4);
    const p = Buffer.alloc(188, 0xFF);
    p[0] = 0x47; p[1] = 0x40 | (pid >> 8); p[2] = pid & 0xFF; p[3] = 0x10; p[4] = 0;
    sec.copy(p, 5);
    out.push(p);
  };
  psi(0, Buffer.from([0x00, 0xB0, 13, 0, 1, 0xC1, 0, 0, 0, 1, 0xF0, 0x00]));
  psi(0x1000, Buffer.from([0x02, 0xB0, 18, 0, 1, 0xC1, 0, 0, 0xE1, 0x00, 0xF0, 0,
                           0x24, 0xE1, 0x00, 0xF0, 0]));
  for (let i = 0; i < units.length; i += group) {
    const es = Buffer.concat(units.slice(i, i + group).map(u => u.es));
    const pts = units[i].pts;
    const h = Buffer.alloc(14);
    h[2] = 1; h[3] = 0xE0; h[6] = 0x80; h[7] = 0x80; h[8] = 5;
    h[9] = 0x21 | (Math.floor(pts / 1073741824) & 7) << 1;
    const lo = pts % 1073741824;
    h[10] = (lo >> 22) & 0xFF; h[11] = ((lo >> 14) & 0xFE) | 1;
    h[12] = (lo >> 7) & 0xFF; h[13] = ((lo << 1) & 0xFE) | 1;
    if (finite) h.writeUInt16BE(8 + es.length, 4);
    const pes = Buffer.concat([h, es]);
    if (perUnit) out.push(null);   // chunk boundary
    let off = Math.min(firstPayload, pes.length);
    pkt(true, pes.subarray(0, off));
    while (off < pes.length) {
      const n = Math.min(184, pes.length - off);
      pkt(false, pes.subarray(off, off + n));
      off += n;
    }
  }
  if (!perUnit) return Buffer.concat(out);
  // [PSI, unit 0, unit 1, ...]
  const chunks = [];
  let cur = [];
  for (const p of out) {
    if (p === null) { chunks.push(Buffer.concat(cur)); cur = []; } else cur.push(p);
  }
  chunks.push(Buffer.concat(cur));
  return chunks;
}

// The fixture repeated on one continuous timeline.
function continuous(copies, src = fixture) {
  const base = esUnits(src);
  const pts = base.map(u => u.pts);
  const span = Math.max(...pts) - Math.min(...pts) + 3000;
  const out = [];
  for (let k = 0; k < copies; k++) for (const u of base) out.push({pts: u.pts + k * span, es: u.es});
  return out;
}

// Deliver unit i at arrive(i) ms; returns frames with their display delay.
async function timed(copies, arrive, src = fixture) {
  const units = continuous(copies, src);
  const chunks = mux(units, {perUnit: true});
  const pts0 = Math.min(...units.map(u => u.pts));
  const out = await runWorker(chunks, {clockAt: i => arrive(Math.max(0, i - 1))});
  for (const f of out.frames) f.delay = f.t - (f.pts - pts0) / 90;
  out.units = units.length;
  return out;
}

// Decode units straight through the shipped WASM, flushing at the end.
async function decodeAll(units) {
  const ctx = {console, WebAssembly, Uint8Array, Promise, Error, setTimeout};
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync(gluePath, 'utf8') + '\nthis.HevcDecoder = HevcDecoder;', ctx);
  const core = await ctx.HevcDecoder({wasmBinary: wasm});
  assert.equal(core._open_decoder(), 0);
  const pts = [];
  const drain = () => {
    for (;;) {
      const r = core._step();
      assert.ok(r >= 0, 'decode error ' + r);
      if (r === 0) return;
      pts.push(core._frame_pts());
    }
  };
  for (const u of units) {
    const ptr = core._input(u.es.length, u.pts);
    core.HEAPU8.set(u.es, ptr);
    drain();
  }
  core._flush();
  drain();
  return pts;
}

function split(buf, sizes) {
  const out = [];
  let i = 0, k = 0;
  while (i < buf.length) {
    const n = sizes[k++ % sizes.length];
    out.push(buf.subarray(i, i + n));
    i += n;
  }
  return out;
}

function videoPid(ts) {
  let pmtPid = -1, vpid = -1;
  const d = new TsDemux({codec() {}, es() {}, loss() {}, discontinuity() {}});
  d.sink.codec = () => { vpid = d.videoPid; };
  d.feed(ts);
  return vpid;
}

// Patch the PMT's video stream_type, fixing up its CRC.
function withStreamType(ts, type) {
  const copy = Buffer.from(ts);
  for (let i = 0; i + 188 <= copy.length; i += 188) {
    const pid = ((copy[i + 1] & 0x1F) << 8) | copy[i + 2];
    if (pid !== 0x1000) continue;   // ffmpeg's default PMT PID
    const s = i + 5 + copy[i + 4];
    const len = 3 + (((copy[s + 1] & 0x0F) << 8) | copy[s + 2]);
    let j = s + 12 + (((copy[s + 10] & 0x0F) << 8) | copy[s + 11]);
    copy[j] = type;
    const crc = crc32(copy.subarray(s, s + len - 4));
    copy.writeUInt32BE(crc, s + len - 4);
  }
  return copy;
}

const tests = {
  async av1RegistrationReturnsToNative() {
    const pmt = Buffer.from(withStreamType(fixture, 6).subarray(376, 564));
    const pos = pmt.indexOf('HEVC');
    assert.ok(pos > 5);
    const update = id => {
      pmt.write(id, pos);
      pmt.writeUInt32BE(crc32(pmt.subarray(5, pos + 4)), pos + 4);
      return Buffer.from(pmt);
    };
    const out = await runWorker([fixture, update('AV01')]);
    assert.ok(out.messages.some(m => m.receiving));
    assert.ok(out.messages.some(m => m.error && m.native));
    const audio = await runWorker([fixture, update('Opus')]);
    assert.ok(audio.messages.some(m => m.error && /no supported video/.test(m.error)));
  },
  async audioOnlyFromStart() {
    const out = await runWorker([withStreamType(mux([]), 0x0f)]);
    assert.ok(out.messages.some(m => m.error && /no supported video/.test(m.error)));
  },
  entryRequiresFirstSlice() {
    const prefix = [0, 0, 1, 64, 1, 0x80];
    const laterSlice = [0, 0, 1, 38, 1, 0x40];
    const firstSlice = [0, 0, 1, 38, 1, 0x80];
    const incomplete = [...prefix, ...laterSlice];
    assert.equal(findEntryPoint(incomplete), -1);
    assert.equal(findEntryPoint([...incomplete, ...firstSlice]), incomplete.length);
    assert.equal(findEntryPoint([...prefix, ...firstSlice.slice(0, -1)]), -1);
    assert.equal(findEntryPoint([...prefix, ...firstSlice]), 0);
  },
  async displayPixelLimitDuringFlush() {
    const ts = fs.readFileSync(path.join(root, 'tests/fixtures/hevc_display_limit.ts'));
    const out = await runWorker([ts]);
    const terminal = out.messages.filter(m => m.error || m.ended);
    assert.ok(terminal[0].fatal && /cannot convert 8192×1168/.test(terminal[0].error));
    assert.equal(terminal.length, 1);
    assert.equal(out.frames.length, 0);
  },
  async decodesWholeStream() {
    const out = await runWorker(split(fixture, [4096]));
    assert.ok(out.messages.some(m => m.receiving), 'expected receiving');
    assert.ok(out.messages.some(m => m.ended), 'expected ended');
    // a clean close flushes the decoder, so every picture is shown
    assert.equal(out.frames.length, 60);
    for (const f of out.frames) {
      assert.equal(f.width, 320);
      assert.equal(f.height, 180);
      assert.ok(f.range > 50, 'flat picture');
    }
  },
  async oddChunkBoundaries() {
    const out = await runWorker(split(fixture, [1, 187, 189, 7, 5000, 376, 3]));
    assert.ok(out.frames.length >= 54, 'decoded ' + out.frames.length);
  },
  async recoversAfterLoss() {
    // drop video packets in the first GOP; decoding resumes at the second keyframe
    const vpid = videoPid(fixture);
    const kept = [];
    let dropped = 0;
    for (let i = 0; i < fixture.length; i += 188) {
      const pid = ((fixture[i + 1] & 0x1F) << 8) | fixture[i + 2];
      const n = i / 188;
      if (pid === vpid && n > 40 && n < 60) { dropped++; continue; }
      kept.push(fixture.subarray(i, i + 188));
    }
    assert.ok(dropped > 5);
    const out = await runWorker(split(Buffer.concat(kept), [1316]));
    assert.ok(out.frames.length >= 24 && out.frames.length < 60, 'decoded ' + out.frames.length);
    assert.ok(out.frames.every(f => f.range > 50), 'smeared frame after loss');
  },
  async resyncsAfterGarbage() {
    const garbage = Buffer.alloc(1000, 0x47);
    const mid = 188 * 100;
    const ts = Buffer.concat([fixture.subarray(0, mid), garbage, fixture.subarray(mid)]);
    const out = await runWorker(split(ts, [2048]));
    assert.ok(out.frames.length >= 24, 'decoded ' + out.frames.length);
  },
  async reportsNonHevcAsNative() {
    const out = await runWorker(split(withStreamType(fixture, 0x1B), [4096]));
    const err = out.messages.find(m => m.error);
    assert.ok(err && err.native, 'expected a native error, got ' + JSON.stringify(out.messages));
    assert.equal(out.frames.length, 0);
  },
  async exactDecodeWithFlush() {
    const units = esUnits(fixture);
    const pts = await decodeAll(units);
    assert.equal(pts.length, 60);
    const want = units.map(u => u.pts).sort((a, b) => a - b);
    assert.deepEqual(pts, want, 'frames out of presentation order');
  },
  async pesHeaderSplitAcrossPackets() {
    // 4 bytes: the header spans packets; 14: it exactly fills the first;
    // 15: one ES byte follows it, too short to carry the PTS on its own
    for (const firstPayload of [4, 14, 15]) {
      const out = await runWorker(split(mux(esUnits(fixture), {firstPayload}), [1316]));
      assert.ok(out.frames.length >= 54, firstPayload + ': decoded ' + out.frames.length);
      assert.ok(out.frames.every(f => f.pts >= 0), firstPayload + ': lost PTS ' + JSON.stringify(out.frames.map(f => f.pts)));
    }
  },
  async finiteLengthAndGroupedPes() {
    const out = await runWorker(split(mux(esUnits(fixture), {finite: true, group: 2}), [2048]));
    assert.ok(out.frames.length >= 54, 'decoded ' + out.frames.length);
  },
  async burstDrainsToLive() {
    // a 3 s stall, then the backlog at once: skip the stale frames
    const F = 1000 / 30, at = 60;
    const out = await timed(4, u => u < at ? u * F : Math.max(u * F, at * F + 3000));
    const stale = out.frames.filter(f => f.delay > 2000);
    assert.ok(stale.length >= 1 && stale.length <= 4, stale.length + ' stale frames shown');
    const tail = out.frames.filter(f => f.t > out.units * F - 1000);
    assert.ok(tail.length >= 25, 'only ' + tail.length + ' frames in the last second');
  },
  async persistentDelayIsAccepted() {
    // the stream arrives 3 s later from some point on, for good: playback
    // continues at full rate rather than skipping every keyframe
    const F = 1000 / 30, at = 60;
    for (const [src, copies] of [[fixture, 6], [shortGop, 12]]) {
      const out = await timed(copies, u => u * F + (u >= at ? 3000 : 0), src);
      const end = out.units * F + 3000;
      const tail = out.frames.filter(f => f.t > end - 2000);
      assert.ok(tail.length >= 50, 'only ' + tail.length + ' frames in the last 2 s');
    }
  },
  async slowNetworkReportsSlow() {
    // slower than real time throughout: keeps falling behind
    const F = 1000 / 30;
    const out = await timed(6, u => u * F * 1.5);
    assert.ok(out.messages.some(m => m.slow), 'expected slow report');
  },
  async singleUnboundedPes() {
    // every access unit in one zero-length PES that never ends
    const all = esUnits(fixture);
    const one = [{pts: all[0].pts, es: Buffer.concat(all.map(u => u.es))}];
    const out = await runWorker(split(mux(one), [1316]));
    assert.ok(out.frames.length >= 54, 'decoded ' + out.frames.length);
  },
  async nonSquarePixelsAreScaledOut() {
    // 160x90 stored with a 2:1 sample aspect ratio is a 320x90 picture
    const ts = fs.readFileSync(path.join(root, 'tests/fixtures/hevc_160x90_sar2.ts'));
    const out = await runWorker(split(ts, [1316]));
    assert.ok(out.frames.length >= 8, 'decoded ' + out.frames.length);
    for (const f of out.frames) assert.deepEqual([f.width, f.height], [320, 90]);
  },
  async oversizePicturesAreFatal() {
    // over the decoder's size limit: refused every time, so give up once
    // rather than resync for ever
    const ts = fs.readFileSync(path.join(root, 'tests/fixtures/hevc_oversize.ts'));
    const chunks = split(Buffer.concat([ts, ts, ts, ts]), [1316]);
    const out = await runWorker(chunks);
    const err = out.messages.find(m => m.error);
    assert.ok(err && err.fatal, 'not reported as fatal: ' + JSON.stringify(out.messages));
  },
  async lastPictureShownWithAsyncAcks() {
    const out = await runWorker(split(fixture, [4096]), {asyncAck: true});
    const last = Math.max(...esUnits(fixture).map(u => u.pts));
    assert.equal(Math.max(...out.frames.map(f => f.pts)), last, 'final picture not shown');
  },
  async repeatedParameterSetsDoNotRestartMidGop() {
    // parameter sets before every picture, then a loss mid-GOP: nothing is
    // shown until the next keyframe (the decoder also refuses pictures with
    // missing references, so this guards the result, not the entry rule)
    const base = esUnits(fixture);
    const nalTypes = es => {
      const t = [];
      for (let i = 0; i + 3 < es.length; i++)
        if (es[i] === 0 && es[i + 1] === 0 && es[i + 2] === 1) { t.push({at: i, type: (es[i + 3] >> 1) & 63}); i += 2; }
      return t;
    };
    const firstVcl = es => nalTypes(es).find(n => n.type < 32);
    const params = base[0].es.subarray(0, firstVcl(base[0].es).at);
    const irap = base.map(u => { const t = firstVcl(u.es).type; return t >= 16 && t <= 21; });
    const units = base.map((u, i) => irap[i] ? u : {pts: u.pts, es: Buffer.concat([params, u.es])});
    const lossAt = 5, next = irap.indexOf(true, lossAt);
    assert.ok(!irap[lossAt] && next > lossAt + 2);
    const chunks = mux(units, {perUnit: true});
    const cut = chunks[lossAt + 1];
    chunks[lossAt + 1] = cut.subarray(0, Math.floor(cut.length / 376) * 188);   // lose its second half
    const out = await runWorker(chunks);
    const skipped = new Set(units.slice(lossAt, next).map(u => u.pts));
    const bad = out.frames.filter(f => skipped.has(f.pts));
    assert.equal(bad.length, 0, bad.length + ' pictures shown between the loss and the next keyframe');
    assert.ok(out.frames.some(f => f.pts === units[next].pts), 'did not resume at the keyframe');
  },
  patMovingThePmtDropsTheVideoPid() {
    const seen = [];
    const d = new TsDemux({codec(st) { seen.push(st); }, es() {}, loss() {}, discontinuity() {}});
    const psi = (pid, body) => {
      const sec = Buffer.concat([body, Buffer.alloc(4)]);
      sec.writeUInt32BE(crc32(body), body.length);
      const p = Buffer.alloc(188, 0xFF);
      p[0] = 0x47; p[1] = 0x40 | (pid >> 8); p[2] = pid & 0xFF; p[3] = 0x10; p[4] = 0;
      sec.copy(p, 5);
      return p;
    };
    const pat = pmt => psi(0, Buffer.from([0x00, 0xB0, 13, 0, 1, 0xC1, 0, 0, 0, 1, 0xE0 | (pmt >> 8), pmt & 0xFF]));
    const pmt = pid => psi(pid, Buffer.from([0x02, 0xB0, 18, 0, 1, 0xC1, 0, 0, 0xE1, 0x00, 0xF0, 0,
                                             0x24, 0xE1, 0x00, 0xF0, 0]));
    d.feed(Buffer.concat([pat(0x1000), pmt(0x1000), pat(0x1100)]));
    assert.equal(d.videoPid, -1, 'old video PID still in use');
    d.feed(pmt(0x1100));
    assert.deepEqual(seen, [0x24, 0x24]);
  },
  pmtWithoutVideoDropsTheVideoPid() {
    const d = new TsDemux({codec() {}, es() {}, loss() {}, discontinuity() {}});
    const pmt = st => {
      const body = Buffer.from([0x02, 0xB0, 18, 0, 1, 0xC1, 0, 0, 0xE1, 0x00, 0xF0, 0,
                                st, 0xE1, 0x00, 0xF0, 0]);
      const sec = Buffer.concat([body, Buffer.alloc(4)]);
      sec.writeUInt32BE(crc32(body), body.length);
      const p = Buffer.alloc(188, 0xFF);
      p[0] = 0x47; p[1] = 0x50; p[2] = 0x00; p[3] = 0x10; p[4] = 0;
      sec.copy(p, 5);
      return p;
    };
    d.pmtPid = 0x1000;
    d.feed(pmt(0x24));
    assert.equal(d.videoPid, 0x100);
    d.feed(pmt(0x0F));   // AAC only
    assert.equal(d.videoPid, -1, 'still reading the old video PID');
  },
  async instantiateFailureIsReported() {
    // a module whose imports the glue cannot satisfy, as after a mixed deploy
    const bad = new WebAssembly.Module(Uint8Array.from([
      0, 0x61, 0x73, 0x6d, 1, 0, 0, 0,
      1, 4, 1, 0x60, 0, 0,
      2, 8, 1, 1, 0x61, 2, 0x7a, 0x7a, 0, 0]));
    const out = await runWorker([], {wasm: bad});
    const err = out.messages.find(m => m.error);
    assert.ok(err && !err.native, 'no error reported: ' + JSON.stringify(out.messages));
  },
  pmtCodecChangeWithoutNewVersion() {
    // the same PMT version announcing a different codec still switches
    const seen = [];
    const d = new TsDemux({codec(st) { seen.push(st); }, es() {}, loss() {}, discontinuity() {}});
    const pmt = st => {
      const body = Buffer.from([0x02, 0xB0, 18, 0, 1, 0xC1, 0, 0, 0xE1, 0x00, 0xF0, 0,
                                st, 0xE1, 0x00, 0xF0, 0]);
      const sec = Buffer.concat([body, Buffer.alloc(4)]);
      sec.writeUInt32BE(crc32(body), body.length);
      const p = Buffer.alloc(188, 0xFF);
      p[0] = 0x47; p[1] = 0x50; p[2] = 0x00; p[3] = 0x10; p[4] = 0;
      sec.copy(p, 5);
      return p;
    };
    d.pmtPid = 0x1000;
    d.feed(Buffer.concat([pmt(0x24), pmt(0x24), pmt(0x1B)]));
    assert.deepEqual(seen, [0x24, 0x1B]);
  },
  discontinuityResetsCounter() {
    // payload cc 7, adaptation-only discontinuity cc 6, new PES cc 7
    const got = [];
    const d = new TsDemux({codec() {}, loss() {}, discontinuity() {},
                           es(b, pts, start) { if (start) got.push(pts); }});
    d.videoPid = 0x100;
    const pkt = (cc, afc, af, payload) => {
      const p = Buffer.alloc(188, 0xFF);
      p[0] = 0x47; p[1] = payload && payload.pusi ? 0x41 : 0x01; p[2] = 0;
      p[3] = (afc << 4) | cc;
      if (afc & 2) { p[4] = af.length; Buffer.from(af).copy(p, 5); }
      if (payload) Buffer.from(payload.bytes).copy(p, afc & 2 ? 5 + af.length : 4);
      return p;
    };
    const pes = pts => ({pusi: true, bytes: [0, 0, 1, 0xE0, 0, 0, 0x80, 0x80, 5,
      0x21, 0, 1, 0, (pts << 1) | 1, 0, 0, 1, 0x40, 1]});
    d.feed(Buffer.concat([pkt(7, 1, null, pes(1)),
                          pkt(6, 2, Array(183).fill(0).map((_, i) => i ? 0xFF : 0x80)),
                          pkt(7, 1, null, pes(2))]));
    assert.deepEqual(got, [1, 2]);
  },
  ptsUnwrap() {
    const d = new TsDemux({codec() {}, es() {}, loss() {}, discontinuity() {}});
    const WRAP = 8589934592;
    assert.equal(d.unwrap(WRAP - 900), WRAP - 900);
    assert.equal(d.unwrap(1800), WRAP + 1800);
    assert.equal(d.unwrap(WRAP - 90), WRAP - 90);
  },
};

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
