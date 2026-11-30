/*
  Page side of the software HEVC fallback (see hevc-worker.js).

  The worker posts decoded frames; they are drawn into a canvas whose
  captureStream() feeds the page's own <video>, so its controls, pause
  and Picture-in-Picture keep working. The canvas and its track live as
  long as the slot: a reconnect replaces only the worker, so PiP and a
  user's pause survive it.

  Asset URLs come from this script tag's data attributes, versioned by
  the server so a deploy never mixes old and new decoder files.
 */
(function () {
  'use strict';

  var tag = document.currentScript;
  var assets = {
    worker: tag.getAttribute('data-worker'),
    glue: tag.getAttribute('data-glue'),
    wasm: tag.getAttribute('data-wasm')
  };
  var loading = null;

  function get(url, type) {
    // Revalidated, so a page open across a deploy still gets a glue and
    // WASM pair from the same release.
    return fetch(url, { credentials: 'same-origin', cache: 'no-cache' })
      .then(function (r) {
        if (!r.ok) { throw new Error('decoder download failed: HTTP ' + r.status); }
        return type === 'text' ? r.text() : r.arrayBuffer();
      });
  }

  function blobUrl(text) {
    return URL.createObjectURL(new Blob([text], { type: 'text/javascript' }));
  }

  // One download per page, shared by every slot; retried after a failure.
  // The worker script comes with the glue and WASM, so a page open across a
  // deploy never runs an old cached worker against a new decoder.
  function loadDecoder() {
    if (!loading) {
      loading = Promise.all([get(assets.glue, 'text'), get(assets.wasm, 'buffer'),
                             get(assets.worker, 'text')])
        .then(function (parts) {
          var buf = parts[1];
          var b = new Uint8Array(buf, 0, 2);
          var wasm = buf;
          // Normally served with Content-Encoding: gzip and already inflated.
          if (b[0] === 0x1f && b[1] === 0x8b && window.DecompressionStream) {
            wasm = new Response(new Blob([buf]).stream()
              .pipeThrough(new DecompressionStream('gzip'))).arrayBuffer();
          }
          // compiled once here, so a reconnect does not recompile it
          return Promise.resolve(wasm).then(function (w) {
            return WebAssembly.compile(w).catch(function (e) {
              // A valid empty module distinguishes bad bytes from blocked compilation.
              var empty = new Uint8Array([0, 97, 115, 109, 1, 0, 0, 0]);
              var err = new Error('cannot compile the decoder: ' + e.message);
              return WebAssembly.compile(empty).then(function () { throw err; }, function () {
                throw Object.assign(err, { fatal: true });
              });
            });
          }).then(function (module) {
            // not revoked: another slot's worker may still be loading them
            return { glue: blobUrl(parts[0]), wasm: module, worker: blobUrl(parts[2]) };
          });
        });
      loading.catch(function (e) { if (!e.fatal) { loading = null; } });
    }
    return loading;
  }

  function supported() {
    try {
      if (!window.Worker || !window.WebAssembly || typeof WebAssembly.compile !== 'function' || !window.OffscreenCanvas) { return false; }
      var c = document.createElement('canvas');
      return typeof c.captureStream === 'function' && !!c.getContext('bitmaprenderer');
    } catch (e) {
      return false;
    }
  }

  /*
    Software playback into `video`. connect() starts a fresh worker;
    getUrl(cb) is asked for the WebSocket URL only once the decoder is
    ready, so a short-lived token is not spent on the download.

    handlers: receiving(), frame(w, h), slow(on), ended(),
              error(msg, native, fatal)
    native: the stream is not HEVC, so native playback should handle it
    fatal:  leave software playback for this attempt
   */
  function attach(video, opts) {
    var canvas = document.createElement('canvas');
    var ctx = canvas.getContext('bitmaprenderer');
    var stream = null;
    var worker = null;
    var gen = 0;
    // A deploy between fetching the glue and the WASM can pair them
    // wrongly; one refetch on an init failure covers it.
    var refetched = false;
    var downloadFailures = 0;

    function stopWorker() {
      gen++;
      if (worker) { worker.terminate(); worker = null; }
    }

    function connect(getUrl, h) {
      stopWorker();
      var my = gen;
      var ready = false;
      var w = null;
      function live() { return my === gen; }
      function fail(msg, native, fatal) {
        if (!live()) { return; }
        stopWorker();
        if (!ready && !native && !refetched) {
          refetched = true;
          loading = null;
          connect(getUrl, h);
          return;
        }
        h.error(msg, native, !!fatal || (!ready && !native));
      }
      function onError(ev) {
        ev.preventDefault();
        fail(ev.message || 'decoder failed', false);
      }
      function onMessage(ev) {
        var d = ev.data;
        if (!live()) {
          if (d.frame) { d.frame.close(); }
          return;
        }
        if (d.frame) {
          try {
            if (canvas.width !== d.frame.width || canvas.height !== d.frame.height) {
              canvas.width = d.frame.width;
              canvas.height = d.frame.height;
            }
            ctx.transferFromImageBitmap(d.frame);
            if (!stream || video.srcObject !== stream) {
              stream = stream || canvas.captureStream();
              video.srcObject = stream;
              if (!opts.userPaused()) {
                video.play().catch(function () {});
              }
            }
          } catch (e) {
            // capture does not work here: nothing will ever be shown
            stopWorker();
            h.error('cannot display decoded video: ' + e.message, false, true);
            return;
          }
          w.postMessage('displayed');
          h.frame(canvas.width, canvas.height);
        } else if (d.ready) {
          ready = true;
          refetched = false;
          getUrl(function (url) {
            if (!live()) { return; }
            if (!url) { fail('no viewer token', false); return; }
            w.postMessage({ cmd: 'open', url: url });
          });
        } else if (d.receiving) {
          h.receiving();
        } else if ('slow' in d) {
          h.slow(d.slow);
        } else if (d.ended) {
          stopWorker();
          h.ended();
        } else if (d.error) {
          fail(d.error, d.native, d.fatal);
        }
      }
      loadDecoder().then(function (dec) {
        if (!live()) { return; }
        downloadFailures = 0;
        try {
          w = new Worker(dec.worker);
        } catch (e) {
          h.error('cannot start the decoder: ' + e.message, false, e.name === 'SecurityError');
          return;
        }
        worker = w;
        w.onerror = onError;
        w.onmessage = onMessage;
        w.postMessage({ cmd: 'init', glue: dec.glue, wasm: dec.wasm });
      }, function (err) {
        if (!live()) { return; }
        stopWorker();
        h.error(err.message, false, !!err.fatal || ++downloadFailures >= 3);
      });
    }

    // Leave software mode: release the track so native playback can attach.
    function detach() {
      stopWorker();
      if (stream) {
        stream.getTracks().forEach(function (t) { t.stop(); });
        stream = null;
      }
      if (video.srcObject) { video.srcObject = null; }
    }

    return { connect: connect, stopWorker: stopWorker, detach: detach };
  }

  window.HevcSoftware = { supported: supported, attach: attach };
})();
