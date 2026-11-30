/*
  Software HEVC playback for browsers whose Media Source Extensions
  cannot decode H.265. Reads the slot's MPEG-TS from the video port's
  WebSocket, demuxes it here, decodes with the FFmpeg WASM build and
  posts one ImageBitmap at a time to the page.

  Messages in:  {cmd:'init', glue, wasm}  {cmd:'open', url}  'displayed'
  Messages out: {ready}  {receiving}  {frame, lag, pts}  {slow: bool}
                {ended}  {error, native, fatal}
 */
'use strict';

const TS_PACKET = 188;
const STREAM_MPEG2 = 0x02, STREAM_H264 = 0x1B, STREAM_HEVC = 0x24;
const MAX_SECTION = 4096;
const MAX_PES_HOLD = 8 * 1024 * 1024;

const CRC_TABLE = (() => {
  const t = new Uint32Array(256);
  for (let i = 0; i < 256; i++) {
    let c = i << 24;
    for (let k = 0; k < 8; k++) c = (c & 0x80000000) ? (c << 1) ^ 0x04C11DB7 : c << 1;
    t[i] = c >>> 0;
  }
  return t;
})();

function hasAv1Registration(bytes, pos, end) {
  while (pos + 2 <= end) {
    const tag = bytes[pos++], len = bytes[pos++];
    if (pos + len > end) break;
    if (tag === 5 && len === 4 &&
        String.fromCharCode(...bytes.subarray(pos, pos + len)) === 'AV01') return true;
    pos += len;
  }
  return false;
}

function crc32(bytes) {
  let c = 0xFFFFFFFF;
  for (let i = 0; i < bytes.length; i++) c = ((c << 8) ^ CRC_TABLE[((c >>> 24) ^ bytes[i]) & 0xFF]) >>> 0;
  return c;
}

/*
  Where decoding can start: the first IRAP picture, from the parameter
  sets, AUD or SEI just before it. Parameter sets ahead of an ordinary
  picture do not count (some encoders repeat them on every picture), as
  the decoder would show that picture against missing references.
  Scans from `from`, keeping state across calls: state.cand is where the
  pending prefix starts, state.vcl where the last unusable slice began.
  Returns the offset, or -1.
 */
function findEntryPoint(es, from = 0, state = {cand: -1, vcl: -1}) {
  for (let i = from; i + 5 < es.length; i++) {
    if (es[i] !== 0 || es[i + 1] !== 0 || es[i + 2] !== 1) continue;
    const t = (es[i + 3] >> 1) & 0x3F;
    // An IRAP continuation slice cannot start a complete picture.
    if (t >= 16 && t <= 21 && (es[i + 5] & 0x80)) return state.cand >= 0 ? state.cand : i;
    if (t < 32) {
      state.cand = -1;
      state.vcl = i;
    } else if ((t <= 35 || t === 39) && state.cand < 0) {
      state.cand = i;    // VPS/SPS/PPS, AUD or prefix SEI
    }
    i += 2;
  }
  return -1;
}

function concatBytes(a, b) {
  const out = new Uint8Array(a.length + b.length);
  out.set(a);
  out.set(b, a.length);
  return out;
}

/*
  MPEG-TS demuxer for the first recognised video stream of the first program.
  sink gets:
    codec(streamType)              video stream (re)selected, or 0 if absent
    es(bytes, pts90k, pesStart)    elementary stream bytes as they arrive
    loss()                         video data was lost
    discontinuity()                signalled timeline break
 */
class TsDemux {
  constructor(sink) {
    this.sink = sink;
    this.rest = new Uint8Array(0);
    this.pmtPid = -1;
    this.videoPid = -1;
    this.streamType = 0;
    this.cc = -1;
    this.sections = new Map();   // pid -> {buf, len, need}
    this.inPes = false;
    this.pesRemain = -1;         // bytes left in a finite-length PES
    this.hdr = null;             // PES header still arriving
    this.hdrLen = 0;
    this.esPts = -1;             // PTS for the PES's first ES bytes
    this.esStart = false;
    this.head = null;            // first ES bytes, held until there are enough
    this.lastPts = -1;
  }

  feed(chunk) {
    let data = chunk;
    if (this.rest.length) {
      data = new Uint8Array(this.rest.length + chunk.length);
      data.set(this.rest);
      data.set(chunk, this.rest.length);
    }
    let i = 0;
    while (i + TS_PACKET <= data.length) {
      if (data[i] !== 0x47 || (i + 2 * TS_PACKET <= data.length && data[i + TS_PACKET] !== 0x47)) {
        // lost sync: find the next plausible packet start
        let j = i + 1;
        while (j + TS_PACKET <= data.length &&
               !(data[j] === 0x47 && (j + 2 * TS_PACKET > data.length || data[j + TS_PACKET] === 0x47))) j++;
        this.videoLoss();
        i = j;
        continue;
      }
      this.packet(data.subarray(i, i + TS_PACKET));
      i += TS_PACKET;
    }
    this.rest = data.slice(i);
  }

  // A whole PES may be gone even between complete ones, so always tell
  // the decoder.
  videoLoss() {
    this.endPes();
    this.cc = -1;
    this.sink.loss();
  }

  endPes() {
    this.inPes = false;
    this.pesRemain = -1;
    this.hdr = null;
    this.esStart = false;
    this.head = null;
  }

  // deliver a PES's held first bytes at its end
  flushHead() {
    if (!this.head || !this.esStart) return;
    const h = this.head;
    this.head = null;
    this.sink.es(h, this.esPts, true);
    this.esPts = -1;
    this.esStart = false;
  }

  packet(p) {
    const tei = p[1] & 0x80, pusi = p[1] & 0x40;
    const pid = ((p[1] & 0x1F) << 8) | p[2];
    const afc = (p[3] >> 4) & 3, cc = p[3] & 0x0F;
    let off = 4, discontinuity = false;
    if (afc & 2) {
      const len = p[4];
      if (len > 183) return;
      if (len > 0) discontinuity = !!(p[5] & 0x80);
      off = 5 + len;
    }
    if (pid === this.videoPid) {
      if (tei) { this.videoLoss(); return; }
      if (discontinuity) this.cc = -1;   // counters restart, payload or not
      if (afc & 1) {
        if (this.cc >= 0 && !discontinuity) {
          if (cc === this.cc) return;   // duplicate
          if (cc !== ((this.cc + 1) & 0x0F)) this.videoLoss();
        }
        this.cc = cc;
      }
      if (discontinuity) {
        // a new timeline: nothing assembled so far belongs to it
        this.endPes();
        this.lastPts = -1;
        this.sink.discontinuity();
      }
      if (!(afc & 1) || off >= TS_PACKET) return;
      this.pes(p.subarray(off), !!pusi);
      return;
    }
    if (tei || !(afc & 1) || off >= TS_PACKET) return;
    if (pid === 0 || pid === this.pmtPid) this.psi(pid, p.subarray(off), !!pusi);
  }

  psi(pid, payload, pusi) {
    let s = this.sections.get(pid);
    if (pusi) {
      const pointer = payload[0];
      if (s && s.len && pointer > 0) this.sectionBytes(pid, s, payload.subarray(1, 1 + pointer));
      s = {buf: new Uint8Array(MAX_SECTION), len: 0, need: -1};
      this.sections.set(pid, s);
      payload = payload.subarray(1 + pointer);
    } else if (!s || !s.len) {
      return;   // no section start seen yet
    }
    this.sectionBytes(pid, s, payload);
  }

  sectionBytes(pid, s, bytes) {
    const take = Math.min(bytes.length, MAX_SECTION - s.len);
    s.buf.set(bytes.subarray(0, take), s.len);
    s.len += take;
    if (s.need < 0 && s.len >= 3) {
      if (s.buf[0] === 0xFF) { this.sections.delete(pid); return; }   // stuffing
      s.need = 3 + (((s.buf[1] & 0x0F) << 8) | s.buf[2]);
      if (s.need > MAX_SECTION) { this.sections.delete(pid); return; }
    }
    if (s.need > 0 && s.len >= s.need) {
      const sec = s.buf.subarray(0, s.need);
      this.sections.delete(pid);
      if (crc32(sec) !== 0) return;
      if (pid === 0) this.pat(sec); else this.pmt(sec);
    }
  }

  pat(sec) {
    if (sec[0] !== 0x00 || sec.length < 12 || !(sec[5] & 1)) return;
    for (let i = 8; i + 4 <= sec.length - 4; i += 4) {
      const prog = (sec[i] << 8) | sec[i + 1];
      if (prog === 0) continue;
      const pid = ((sec[i + 2] & 0x1F) << 8) | sec[i + 3];
      if (pid !== this.pmtPid) {
        // the program moved: the old PMT's video PID no longer applies
        if (this.videoPid >= 0) this.videoLoss();
        this.videoPid = -1;
        this.streamType = 0;
        this.pmtPid = pid;
        this.sections.delete(pid);
      }
      return;
    }
  }

  pmt(sec) {
    // every PMT is checked: a codec change need not bump the version
    if (sec[0] !== 0x02 || sec.length < 16 || !(sec[5] & 1)) return;
    let i = 12 + (((sec[10] & 0x0F) << 8) | sec[11]);
    const end = sec.length - 4;
    while (i + 5 <= end) {
      const st = sec[i];
      const pid = ((sec[i + 1] & 0x1F) << 8) | sec[i + 2];
      const next = i + 5 + (((sec[i + 3] & 0x0F) << 8) | sec[i + 4]);
      if (next > end) return;
      if (st === STREAM_H264 || st === STREAM_HEVC || st === STREAM_MPEG2 ||
          (st === 0x06 && hasAv1Registration(sec, i + 5, next))) {
        if (pid !== this.videoPid || st !== this.streamType) {
          if (this.videoPid >= 0) this.videoLoss();
          this.videoPid = pid;
          this.streamType = st;
          this.cc = -1;
          this.sink.codec(st);
        }
        return;
      }
      i = next;
    }
    if (i !== end) return;
    // no video any more: stop reading the old PID, whatever it now carries
    if (this.videoPid >= 0) {
      this.videoLoss();
      this.videoPid = -1;
      this.streamType = 0;
    }
    this.sink.codec(0);
  }

  pes(payload, pusi) {
    if (pusi) {
      if (this.inPes && this.pesRemain > 0) this.sink.loss();   // finite PES cut short
      else this.flushHead();
      this.endPes();
      this.hdr = new Uint8Array(9 + 255);
      this.hdrLen = 0;
    }
    if (this.hdr) {
      // the header may span packets; it is at most 9 + 255 bytes
      const take = Math.min(payload.length, this.hdr.length - this.hdrLen);
      this.hdr.set(payload.subarray(0, take), this.hdrLen);
      this.hdrLen += take;
      payload = payload.subarray(take);
      const h = this.hdr;
      if (this.hdrLen >= 3 && (h[0] !== 0 || h[1] !== 0 || h[2] !== 1)) {
        this.hdr = null;
        this.sink.loss();
        return;
      }
      if (this.hdrLen < 9 || this.hdrLen < 9 + h[8]) return;   // wait for the rest
      const hdrSize = 9 + h[8];
      let pts = -1;
      if ((h[7] & 0x80) && h[8] >= 5) {
        const raw = (h[9] >> 1 & 7) * 1073741824 + ((h[10] << 7) | (h[11] >> 1)) * 32768
                  + ((h[12] << 7) | (h[13] >> 1));
        pts = this.unwrap(raw);
      }
      const len = (h[4] << 8) | h[5];
      // bytes taken past the header belong to the ES
      const extra = h.subarray(hdrSize, this.hdrLen);
      this.hdr = null;
      this.inPes = true;
      this.pesRemain = len ? len - (hdrSize - 6) : -1;
      this.esPts = pts;
      this.esStart = true;
      if (extra.length) this.esOut(extra);
    }
    if (this.inPes && payload.length) this.esOut(payload);
  }

  esOut(bytes) {
    if (this.pesRemain >= 0) {
      if (bytes.length > this.pesRemain) bytes = bytes.subarray(0, this.pesRemain);
      this.pesRemain -= bytes.length;
      if (this.pesRemain === 0) this.inPes = false;
    }
    if (this.esStart) {
      // The PTS goes with the first bytes, but a fragment shorter than a
      // start code can lose it in the parser: gather a few bytes first.
      const head = this.head ? concatBytes(this.head, bytes) : bytes;
      if (head.length < 64 && this.inPes) {
        this.head = head === bytes ? bytes.slice() : head;
        return;
      }
      this.head = null;
      bytes = head;
    }
    if (!bytes.length) return;
    this.sink.es(bytes, this.esPts, this.esStart);
    this.esPts = -1;
    this.esStart = false;
  }

  // 33-bit PTS onto a continuous timeline near the previous value
  unwrap(raw) {
    const WRAP = 8589934592;
    if (this.lastPts < 0) { this.lastPts = raw; return raw; }
    let v = raw + Math.round((this.lastPts - raw) / WRAP) * WRAP;
    this.lastPts = v;
    return v;
  }
}

if (typeof module === 'object') module.exports = {TsDemux, findEntryPoint, crc32};

// ------------------------------------------------------------ worker side

if (typeof importScripts === 'function') {
  const LAG_MS = 1500;
  const MAX_CHUNK = 4 * 1024 * 1024;
  let core = null, socket = null, demux = null;
  let pendingFrame = false;
  let badRuns = 0;   // decode errors with no picture between them
  // after loss or a lag skip: hold ES until an entry point appears
  let waitEntry = true, held = null, heldLen = 0, scanned = 0, marks = [];
  let entry = {cand: -1, vcl: -1};
  let baseline = null, lastMs = null, skips = [];
  // lag and stream time when the current run of skips began; -1 if none
  let skipLag = -1, skipMs = 0;
  let slowSent = false;
  let canvas = null, context = null;

  const fail = (error, native, fatal) => {
    if (socket) { socket.onclose = null; socket.close(); socket = null; }
    postMessage({error, native: !!native, fatal: !!fatal});
  };

  const resync = () => {
    if (core._reset() < 0) { fail('HEVC decoder reset failed'); return; }
    waitEntry = true;
    held = null;
    heldLen = 0;
    scanned = 0;
    marks = [];
    entry = {cand: -1, vcl: -1};
  };

  const decode = (bytes, pts) => {
    for (let off = 0; off < bytes.length || off === 0; off += MAX_CHUNK) {
      const n = Math.min(MAX_CHUNK, bytes.length - off);
      if (n <= 0) return;
      const ptr = core._input(n, off === 0 ? pts : -1);
      if (!ptr) { resync(); return; }
      core.HEAPU8.set(bytes.subarray(off, off + n), ptr);
      for (;;) {
        const r = core._step();
        if (r === 0) break;
        // undecodable input, or an access unit that never ends; a stream
        // rejected again and again (e.g. pictures over the size limit)
        // will not get better
        if (r < 0) {
          if (++badRuns >= 3) { fail('cannot decode this HEVC stream (error ' + r + ')', false, true); return; }
          resync();
          return;
        }
        badRuns = 0;
        frame();
        if (waitEntry || !socket) return;   // a lag skip began, or failed
      }
    }
  };

  const frame = () => {
    const pts = core._frame_pts();
    let lag = 0;
    if (pts >= 0) {
      const ms = pts / 90;
      // Ignore forward PTS jumps caused by skipping a long GOP.
      if (lastMs !== null && (ms < lastMs - 500 || (ms > lastMs + 5000 && skipLag < 0))) baseline = null;
      lastMs = ms;
      const offset = performance.now() - ms;
      baseline = baseline === null ? offset : Math.min(baseline, offset);
      lag = offset - baseline;
      if (skipLag >= 0) {
        // Skipping a backlog gains about the stream time skipped; gaining
        // little means the extra delay is in the network, so accept it
        // rather than skip every keyframe. Judge over at least a second
        // of skipped stream, however short the GOPs.
        const skipped = ms - skipMs;
        if (lag <= LAG_MS) {
          skipLag = -1;
        } else if (skipped >= 1000) {
          if (skipLag - lag < skipped / 2) {
            baseline = offset;
            lag = 0;
            skips = [];   // those skips were the network, not falling behind
          }
          skipLag = -1;
        }
      }
    }
    if (!pendingFrame) {
      const w = core._width(), h = core._height();
      const ptr = core._pixels();
      // the same stream will fail the same way, so do not reconnect
      if (!ptr) { fail('cannot convert ' + w + '×' + h + ' HEVC frames', false, true); return; }
      if (!canvas || canvas.width !== w || canvas.height !== h) {
        canvas = new OffscreenCanvas(w, h);
        context = canvas.getContext('2d', {alpha: false});
      }
      context.putImageData(new ImageData(new Uint8ClampedArray(core.HEAPU8.buffer, ptr, w * h * 4), w, h), 0, 0);
      const bitmap = canvas.transferToImageBitmap();
      pendingFrame = true;
      postMessage({frame: bitmap, lag, pts}, [bitmap]);
    }
    if (slowSent && skips.every(t => performance.now() - t >= 30000)) {
      slowSent = false;
      postMessage({slow: false});
    }
    if (lag > LAG_MS) {
      // Behind: drop to the next keyframe. The baseline stays, so an old
      // queued keyframe is skipped too until playback is near live.
      const now = performance.now();
      skips = skips.filter(t => now - t < 30000);
      skips.push(now);
      if (skips.length >= 3 && !slowSent) {
        slowSent = true;
        postMessage({slow: true});
      }
      if (skipLag < 0) {
        skipLag = lag;
        skipMs = lastMs;
      }
      resync();
    }
  };

  const sink = {
    codec(st) {
      if (!socket) return;
      if (!st) { fail('PMT has no supported video stream', true); return; }
      if (st !== STREAM_HEVC) {
        fail('stream is not HEVC (type 0x' + st.toString(16) + ')', true);
        return;
      }
      postMessage({receiving: true});
      resync();
    },
    loss() { resync(); },
    discontinuity() { baseline = null; lastMs = null; resync(); },
    es(bytes, pts, start) {
      if (!core || !socket) return;
      if (!waitEntry) { decode(bytes, pts); return; }
      // Hold from here and scan as bytes arrive, so neither a long PES nor
      // one that never ends delays the start.
      if (!held) held = new Uint8Array(Math.max(65536, bytes.length));
      if (heldLen + bytes.length > MAX_PES_HOLD) { resync(); return; }
      if (heldLen + bytes.length > held.length) {
        const grown = new Uint8Array(Math.min(MAX_PES_HOLD, Math.max(held.length * 2, heldLen + bytes.length)));
        grown.set(held.subarray(0, heldLen));
        held = grown;
      }
      if (start) marks.push({at: heldLen, pts});
      held.set(bytes, heldLen);
      heldLen += bytes.length;
      const k = findEntryPoint(held.subarray(0, heldLen), Math.max(0, scanned - 5), entry);
      scanned = heldLen;
      if (k < 0) {
        // nothing before the last ordinary picture can be an entry point
        const cut = entry.cand < 0 ? entry.vcl : -1;
        if (cut > 0) {
          held.copyWithin(0, cut, heldLen);
          heldLen -= cut;
          scanned -= cut;
          entry.vcl = 0;
          // a PES whose start was dropped has no known PTS
          marks = marks.filter(m => m.at >= cut).map(m => ({at: m.at - cut, pts: m.pts}));
        }
        return;
      }
      // Use the PES timestamp only when zero padding precedes the entry point.
      let at = -1;
      for (const m of marks) {
        if (m.at <= k && held.subarray(m.at, k).every(b => b === 0)) at = m.pts;
      }
      const from = held.subarray(k, heldLen);
      held = null;
      heldLen = 0;
      scanned = 0;
      marks = [];
      waitEntry = false;
      decode(from, at);
    },
  };

  onmessage = async ({data}) => {
    if (data === 'displayed') { pendingFrame = false; return; }
    try {
      if (data.cmd === 'init') {
        importScripts(data.glue);
        // the page sends a module it compiled once, or plain bytes
        const wasm = data.wasm;
        core = await HevcDecoder(wasm instanceof WebAssembly.Module ? {
          instantiateWasm(imports, receive) {
            WebAssembly.instantiate(wasm, imports).then(i => receive(i, wasm),
                                                        e => fail('decoder failed to start: ' + e.message));
            return {};
          },
        } : {wasmBinary: wasm});
        if (core._open_decoder() < 0) throw new Error('HEVC decoder failed to open');
        postMessage({ready: true});
      } else if (data.cmd === 'open' && core && !socket) {
        demux = new TsDemux(sink);
        socket = new WebSocket(data.url);
        socket.binaryType = 'arraybuffer';
        socket.onmessage = ev => { if (socket) demux.feed(new Uint8Array(ev.data)); };
        socket.onclose = ev => {
          // a clean end: show the pictures still held in the decoder
          demux.flushHead();
          if (!socket) return;
          if (!waitEntry) {
            core._flush();
            while (core._step() > 0) {
              pendingFrame = false;   // the stream is over: show every picture
              frame();
              if (!socket) return;
            }
          }
          socket = null;
          postMessage({ended: true, code: ev.code});
        };
      }
    } catch (error) {
      fail(error.message || String(error));
    }
  };
}
