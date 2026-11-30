/*
  Public viewer for a share link.

  Browsers with Media Source Extensions (or Safari's ManagedMediaSource)
  play the live MPEG-TS over a WebSocket, which is the lowest-latency
  path. A browser whose MSE cannot decode HEVC falls back to a software
  decoder (hevc-player.js). Those without MSE fall back to HLS, which
  Safari plays natively; HLS runs several seconds behind, and Safari
  will not play HEVC in TS segments, so an HLS failure tries the
  software decoder too.

  Every path reconnects on its own. A viewer watching a flight is not
  going to reload the page when the publisher restarts.
 */
(function () {
  'use strict';

  var box = document.getElementById('watch');
  if (!box) { return; }
  var video = document.getElementById('player');
  var statusEl = document.getElementById('status');
  var hlsUrl = box.getAttribute('data-hls-url');
  var tokenUrl = box.getAttribute('data-token-url');
  var host = box.getAttribute('data-host');
  var port = box.getAttribute('data-port');
  var number = box.getAttribute('data-number');
  var scheme = (window.location.protocol === 'https:') ? 'wss' : 'ws';

  function say(msg) { statusEl.textContent = msg; }

  var hasMse = !!window.mpegts && mpegts.isSupported();
  var hasHls = !!video.canPlayType('application/vnd.apple.mpegurl');
  var engine = (window.HevcSoftware && HevcSoftware.supported())
      ? HevcSoftware.attach(video, { userPaused: function () { return userPaused; } })
      : null;

  var mode = null;        // 'mse', 'software' or 'hls'
  var gen = 0;            // bumped per attempt; stale callbacks check it
  var timer = null;
  var retryMs = 1000;
  var flips = 0;          // switches into mse/software without sustained playback
  var mseFailed = false;  // MSE could not decode; cleared once software plays HEVC
  var lastSwitch = 0;
  var hlsForSocket = false;
  var mediaErrors = 0;    // consecutive MSE media errors without playback
  var socketFailures = 0; // consecutive MSE connections that never played
  var steady = null;
  var playedGen = -1;
  var modePlayed = false; // the current mode has shown pictures since switching
  var ticks = 0;          // frames or timeupdates: proof of continued progress
  var stopped = false;
  var hls = null;
  var userPaused = false;
  var teardownPause = false;

  function quiet() { teardownPause = true; }
  video.addEventListener('pause', function () {
    if (teardownPause || video.ended || video.error) { return; }
    userPaused = true;
  });
  video.addEventListener('play', function () { teardownPause = false; userPaused = false; });

  // One glitch can raise both an element error and an mpegts.js error;
  // count it once.
  var lastMediaError = -1e9;
  function countMediaError() {
    var now = performance.now();
    if (now - lastMediaError > 1000) { mediaErrors++; }
    lastMediaError = now;
    return mediaErrors;
  }

  function progressed() {
    retryMs = 1000;
    mediaErrors = 0;
    socketFailures = 0;
    playedGen = gen;
    modePlayed = true;
    if (!steady) {
      var my = gen, mark = ticks;
      steady = setTimeout(function () {
        steady = null;
        if (my === gen && ticks - mark >= 40) { flips = 0; }
      }, 20000);
    }
  }
  video.addEventListener('timeupdate', function () { if (mode !== 'software') { ticks++; } });

  video.addEventListener('playing', function () {
    if (mode === 'software') { return; }
    progressed();
    var size = video.videoWidth
        ? ' ' + video.videoWidth + '×' + video.videoHeight : '';
    say('Playing' + size);
  });

  // Is the link itself dead? ws-token answers with the link's own
  // status. Calls back with 'expired', 'invalid' or 'ok' (also on a
  // network error, which is worth retrying).
  function probeLink(done) {
    fetch(tokenUrl, { credentials: 'omit' })
      .then(function (r) {
        done(r.status === 410 ? 'expired' : r.status === 404 ? 'invalid' : 'ok');
      })
      .catch(function () { done('ok'); });
  }

  function linkDeadMessage(state) {
    return state === 'expired' ? 'This link has expired.'
                               : 'This link is no longer valid.';
  }

  // A viewer token for the WebSocket: cb(token), cb(null) to retry, or
  // the page stops if the link is dead.
  function viewerToken(my, cb) {
    fetch(tokenUrl, { credentials: 'omit' })
      .then(function (r) {
        if (r.status === 410 || r.status === 404) {
          stop(r.status === 410 ? 'expired' : 'invalid');
          return null;
        }
        return r.ok ? r.json() : undefined;
      })
      .then(function (j) {
        if (j === null || my !== gen) { return; }
        cb(j && j.token ? j.token : null);
      })
      .catch(function () { if (my === gen) { cb(null); } });
  }

  function socketUrl(tok) {
    return scheme + '://' + host + ':' + port + '/v' + number +
           '?t=' + encodeURIComponent(tok);
  }

  var player = null;
  var remotePlaybackDisabled;

  function teardownMse() {
    if (!player) { return; }
    var p = player;
    player = null;
    quiet();
    try { p.pause(); } catch (e) { /* not playing */ }
    try { p.unload(); } catch (e) { /* not loaded */ }
    try { p.detachMediaElement(); } catch (e) { /* not attached */ }
    try { p.destroy(); } catch (e) { /* already gone */ }
    if (remotePlaybackDisabled !== undefined) { video.disableRemotePlayback = remotePlaybackDisabled; }
  }

  // End whatever is running, ready for the next attempt or mode.
  function halt() {
    gen++;
    clearTimeout(timer);
    timer = null;
    clearTimeout(steady);
    steady = null;
    teardownMse();
    if (hls) { hls.stop(); hls = null; }
    if (engine) { engine.stopWorker(); }
  }

  function stop(state) {
    stopped = true;
    halt();
    if (engine) { engine.detach(); }
    say(linkDeadMessage(state));
  }

  function schedule(msg) {
    if (timer || stopped) { return; }
    if (msg) { say(msg); }
    var wait = retryMs;
    retryMs = Math.min(retryMs * 2, 5000);
    timer = setTimeout(function () { timer = null; connect(); }, wait);
  }

  function setMode(to, why) {
    if (to === 'software' && !engine) { return false; }
    if (to === 'mse' && !hasMse) { return false; }
    if (to === 'hls' && !hasHls) { return false; }
    // HLS is the last resort and always allowed; it retries on its own.
    // Leaving a mode that played is a codec change, not a failed cycle.
    // The budget recovers after a quiet minute.
    if (performance.now() - lastSwitch > 60000) { flips = 0; }
    if (to !== 'hls' && mode !== null && !modePlayed && ++flips > 3) { return false; }
    if (mode !== null) { lastSwitch = performance.now(); }
    // HLS taken only because the WebSocket failed goes back to it later
    hlsForSocket = to === 'hls' && why === 'socket';
    modePlayed = false;
    halt();
    if (to !== 'software' && engine) { quiet(); engine.detach(); }
    mode = to;
    connect();
    return true;
  }

  function connect() {
    if (stopped) { return; }
    halt();
    var my = gen;
    if (mode === 'hls') {
      hls = startHls(my);
    } else if (mode === 'software') {
      startSoftware(my);
    } else {
      say('Connecting…');
      viewerToken(my, function (tok) {
        if (!tok) { schedule('Waiting for the stream…'); return; }
        startMse(socketUrl(tok), my);
      });
    }
  }

  // Nothing here can play it for now; the publisher may change, so try
  // again slowly rather than giving up for good.
  function cannotPlay(why) {
    halt();
    say('This browser cannot play this video format' + (why ? ' (' + why + ')' : '') +
        '. Retrying every 30 s.');
    timer = setTimeout(function () { timer = null; start(); }, 30000);
  }

  // Choose a mode afresh, as at page load.
  function start() {
    flips = 0;
    mseFailed = false;
    mode = null;
    if (setMode('mse') || setMode('hls') || setMode('software')) { return; }
    say('This browser cannot play the live stream.');
  }

  // MSE cannot decode this stream: try software (typically HEVC), then HLS.
  // Only a definite rejection of the codec rules MSE out for this stream;
  // decode errors may be glitches, and MSE that had played saw a change.
  function mseUnplayable(why, definite) {
    mseFailed = definite && !modePlayed;
    if (setMode('software') || setMode('hls')) { return; }
    cannotPlay(why);
  }

  function startMse(url, my) {
    player = mpegts.createPlayer(
      { type: 'mpegts', isLive: true, url: url },
      { enableWorker: true, liveBufferLatencyChasing: true });

    var socketCounted = false;
    function countSocketFailure() {
      if (!socketCounted) { socketCounted = true; socketFailures++; }
      return socketFailures;
    }

    // A publisher going away is a clean close, not an error.
    player.on(mpegts.Events.LOADING_COMPLETE, function () {
      if (my !== gen) { return; }
      // a socket that closes before anything plays is a failed connection
      if (playedGen !== my && countSocketFailure() >= 3 && hasHls && setMode('hls', 'socket')) { return; }
      schedule('Stream ended — waiting for it to return…');
    });
    player.on(mpegts.Events.ERROR, function (type, detail, info) {
      if (my !== gen) { return; }
      if (type === mpegts.ErrorTypes.MEDIA_ERROR) {
        // Undecodable here (typically HEVC): the software decoder can
        // play it, and says so if the stream turns out not to be HEVC.
        var unsupported =
            detail === mpegts.ErrorDetails.MEDIA_CODEC_UNSUPPORTED
            || detail === mpegts.ErrorDetails.MEDIA_FORMAT_UNSUPPORTED
            || (detail === mpegts.ErrorDetails.MEDIA_MSE_ERROR && info &&
                (info.code === 9 || /not ?supported/i.test(info.msg || '')));
        if (countMediaError() >= 3 || unsupported) {
          mseUnplayable(info && info.msg, unsupported);
          return;
        }
      } else if (countSocketFailure() >= 3 && hasHls) {
        // The video port may be unreachable from here while the proxied
        // HLS on this page's own origin still works.
        if (setMode('hls', 'socket')) { return; }
      }
      schedule('Waiting for the stream…');
    });
    remotePlaybackDisabled = video.disableRemotePlayback;
    player.attachMediaElement(video);
    player.load();
    if (!userPaused) {
      video.play().catch(function () { if (my === gen) { say('Ready — press play.'); } });
    }
  }

  function startSoftware(my) {
    var shown = false;
    var slow = false;
    var waitKey = null;
    say('Connecting… (software HEVC decoder)');
    engine.connect(function (cb) {
      viewerToken(my, function (tok) { cb(tok && socketUrl(tok)); });
    }, {
      receiving: function () {
        if (my !== gen) { return; }
        // HEVC confirmed: MSE's failure was the codec, not MSE
        mseFailed = false;
        say('Receiving HEVC — waiting for a keyframe…');
        clearTimeout(waitKey);
        waitKey = setTimeout(function () {
          if (my === gen && !shown) {
            say('Receiving HEVC, but no decodable keyframe yet. The ' +
                'publisher must send VPS/SPS/PPS before each keyframe.');
          }
        }, 10000);
      },
      frame: function (w, h) {
        if (my !== gen) { return; }
        ticks++;
        if (!shown) { shown = true; clearTimeout(waitKey); progressed(); }
        // decoded frames arrive even while the element is paused
        if (video.paused) {
          say(userPaused ? 'Paused' : 'Ready — press play.');
          return;
        }
        say('Playing ' + w + '×' + h + ' (software decoder)' +
            (slow ? ' — falling behind live, skipping ahead' : ''));
      },
      slow: function (on) { if (my === gen) { slow = on; } },
      ended: function () {
        clearTimeout(waitKey);
        // A share link can lapse mid-stream; ask before reconnecting.
        probeLink(function (state) {
          if (my !== gen) { return; }
          if (state !== 'ok') { stop(state); return; }
          if (softwareFailed()) { return; }
          schedule('Stream ended — waiting for it to return…');
        });
      },
      error: function (msg, native, fatal) {
        clearTimeout(waitKey);
        if (my !== gen) { return; }
        if (native) {
          // Not HEVC: back to a native path, preferring one that has not
          // failed; MSE may have rejected an earlier codec of this stream.
          if ((!mseFailed && setMode('mse')) || setMode('hls') || setMode('mse')) { return; }
          cannotPlay(msg);
          return;
        }
        if (fatal) {
          if (setMode('hls')) { return; }
          cannotPlay(msg);
          return;
        }
        if (softwareFailed()) { return; }
        schedule('Waiting for the stream…');
      }
    });

    // Connections that never showed a picture: the video port may be
    // unreachable while this page's own HLS works.
    function softwareFailed() {
      return !shown && ++socketFailures >= 3 && hasHls && setMode('hls', 'socket');
    }
  }

  function startHls(my) {
    var lastTime = -1;
    var hlsRetries = 0;   // retries without playback
    var stuckTicks = 0;
    var mediaFailures = 0;
    var pending = false;

    function live() { return my === gen; }

    function load() {
      if (!live()) { return; }
      // The query only defeats a cached 503; relative segment URLs
      // resolve against the path, so it is not carried onto them.
      video.src = hlsUrl + '?_=' + Date.now();
      video.load();
      if (!userPaused) {
        var p = video.play();
        if (p && p.catch) { p.catch(function () { if (live()) { say('Ready — press play.'); } }); }
      }
    }

    function retry() {
      if (pending || !live()) { return; }
      // HLS that never plays (no segments for a long GOP, or HEVC Safari
      // will not decode) is no better than the other paths: try them
      if (++hlsRetries >= 5) {
        hlsRetries = 0;
        socketFailures = 0;
        if (hlsForSocket && !mseFailed && setMode('mse')) { return; }
        if (setMode('software')) { return; }
      }
      pending = true;
      var wait = retryMs;
      retryMs = Math.min(retryMs * 2, 5000);
      say('Waiting for the stream…');
      // The player cannot tell a dead link from a stream that is down,
      // so ask before trying again.
      timer = setTimeout(function () {
        timer = null;
        probeLink(function (state) {
          pending = false;
          if (!live()) { return; }
          if (state === 'ok') { load(); } else { stop(state); }
        });
      }, wait);
    }

    function onError() {
      if (!live()) { return; }
      // Safari will not decode HEVC in TS segments; a decode or format
      // error repeated may be that, which the software decoder handles.
      var code = video.error && video.error.code;
      if ((code === 3 || code === 4) && ++mediaFailures >= 2 && engine) {
        // the same errors come from a stream that is down; only a playlist
        // that loads points at the codec
        fetch(hlsUrl + '?_=' + Date.now(), { credentials: 'omit' })
          .then(function (r) { return r.ok; }, function () { return false; })
          .then(function (up) {
            if (!live()) { return; }
            if (!(up && setMode('software'))) { retry(); }
          });
        return;
      }
      retry();
    }
    function onEnded() { if (live()) { retry(); } }

    video.addEventListener('error', onError);
    video.addEventListener('ended', onEnded);

    // A live playlist that stops advancing raises no event at all.
    var watchdog = setInterval(function () {
      if (!live() || video.paused || pending) { stuckTicks = 0; return; }
      if (video.currentTime === lastTime) {
        if (++stuckTicks >= 3) { stuckTicks = 0; retry(); }
      } else {
        stuckTicks = 0;
        mediaFailures = 0;
        hlsRetries = 0;
      }
      lastTime = video.currentTime;
    }, 4000);

    say('Connecting…');
    load();

    return {
      stop: function () {
        clearInterval(watchdog);
        video.removeEventListener('error', onError);
        video.removeEventListener('ended', onEnded);
        quiet();
        try { video.pause(); } catch (e) { /* not playing */ }
        video.removeAttribute('src');
        video.load();
      }
    };
  }

  video.addEventListener('ended', function () {
    if (mode === 'mse') { schedule('Stream ended — waiting for it to return…'); }
  });

  // A decode or format error with no matching mpegts.js error: like other
  // media errors it may be a glitch, so it retries a few times.
  video.addEventListener('error', function () {
    var code = video.error && video.error.code;
    if (mode === 'mse' && player && (code === 3 || code === 4)) {
      if (countMediaError() >= 3) {
        mseUnplayable(video.error.message, false);
      } else {
        schedule('Waiting for the stream…');
      }
    }
  });

  start();
})();
