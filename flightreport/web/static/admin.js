// Operator's view of a flight: monitor status, orbits and splat jobs.
// report.js fetches the data and raises 'flightreport' with it.
(function () {
  'use strict';

  const csrf = document.body.dataset.csrf;
  const base = document.body.dataset.base;

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
  }

  function time(t) {
    return t ? new Date(t * 1000).toLocaleTimeString() : '';
  }

  function postForm(path, label, cls, extra) {
    const f = el('form', 'inline');
    f.method = 'post';
    f.action = base + path;
    const token = el('input');
    token.type = 'hidden';
    token.name = 'csrf_token';
    token.value = csrf;
    f.appendChild(token);
    if (extra) f.appendChild(extra);
    f.appendChild(el('button', cls, label));
    return f;
  }

  function fact(dl, name, value) {
    const d = el('div');
    d.appendChild(el('dt', null, name));
    d.appendChild(el('dd', null, value === null || value === undefined ? '' : String(value)));
    dl.appendChild(d);
  }

  const JOB_TEXT = {
    waiting_video: 'Waiting for the video to be recorded',
    waiting_clock: 'Waiting for clock alignment',
    queued: 'Queued for a GPU server',
    running: 'Running',
    done: 'Done',
    failed: 'Failed',
    cancelled: 'Cancelled',
  };

  function drawFacts(r) {
    const s = r.summary || {};
    const dl = document.getElementById('facts');
    dl.textContent = '';
    const age = s.updated ? Math.max(0, Math.round(Date.now() / 1000 - s.updated)) : null;
    fact(dl, 'Monitor last ran', age === null ? 'not yet' : age + ' s ago');
    fact(dl, 'Telemetry log', s.tlog ? s.tlog.split('/').pop() : 'none yet');
    fact(dl, 'Last telemetry', time(s.last_t));
    fact(dl, 'Vehicle', s.sysid ? 'system ' + s.sysid : 'not seen');
    fact(dl, 'Mode', s.mode ? s.mode + (s.armed ? ', armed' : ', disarmed') : '');
    fact(dl, 'Thermal range reports', s.thermal_reports);
    fact(dl, 'Camera detection reports', s.detection_reports);
    fact(dl, 'Hotspot points', s.hotspot_points);
    fact(dl, 'Thermal video frames', s.video_frames);
    fact(dl, 'Camera clock offset', s.clock_offset_us === null || s.clock_offset_us === undefined ?
      'not known' : (s.clock_offset_us / 1e6).toFixed(2) + ' s');
    fact(dl, 'Thermal field of view', s.hfov_deg ? s.hfov_deg.toFixed(1) + '°' : '');
    const notes = [];
    if (s.unavailable_settings) {
      notes.push('The full flight log is unavailable. Showing findings from the last replay ' +
        'with a hotspot threshold of ' + r.threshold_c + ' °C.');
    }
    if (s.messages && !s.sysid) notes.push('No autopilot heartbeat in the telemetry log.');
    if (s.sysid && !s.video_frames) notes.push('Waiting for a thermal recording.');
    if (s.sysid && !s.thermal_reports) notes.push('No thermal range reports: threshold hotspots need them.');
    if (s.sysid && !s.detection_reports) notes.push('No camera detection reports (is detection enabled on the camera?).');
    if (s.hotspot_unprojected) notes.push(s.hotspot_unprojected + ' hot readings had no usable camera pose.');
    document.getElementById('notes').textContent = notes.join(' ');
  }

  function drawOrbits(r) {
    const box = document.getElementById('orbits-admin');
    const open = new Set(Array.from(box.querySelectorAll('details[open]')).map(d => d.dataset.job));
    // leave a form the operator is typing in alone
    if (box.contains(document.activeElement) && document.activeElement.tagName === 'INPUT') return;
    box.textContent = '';
    if (!r.orbits.length) {
      box.appendChild(el('p', 'none', 'No orbits yet. An orbit is recorded when the aircraft leaves ' +
        'an orbit mode.'));
      return;
    }
    const jobs = {};
    (r.jobs || []).forEach(j => {
      if (!jobs[j.orbit] || j.attempt > jobs[j.orbit].attempt) jobs[j.orbit] = j;
    });
    const t = el('table');
    const head = el('tr');
    ['', 'Time', 'Mode', 'Turned', 'Splat job', ''].forEach(h => head.appendChild(el('th', null, h)));
    t.appendChild(head);
    r.orbits.forEach((o, i) => {
      const tr = el('tr');
      const job = jobs[o.key];
      tr.appendChild(el('td', null, 'Orbit ' + (i + 1)));
      tr.appendChild(el('td', null, time(o.start) + ' to ' + time(o.end)));
      tr.appendChild(el('td', null, o.mode + ' then ' + (o.next_mode || 'log break')));
      tr.appendChild(el('td', null, Math.round(o.sweep_deg) + '°, radius ' + Math.round(o.radius_m) + ' m'));
      const state = el('td');
      const act = el('td');
      const active = job && ['waiting_video', 'waiting_clock', 'queued', 'running'].includes(job.state);
      if (job) {
        let text = JOB_TEXT[job.state] || job.state;
        if (job.state === 'running') text += ': ' + (job.stage || '') + (job.host ? ' on ' + job.host : '');
        if (job.frames) text += ' (' + job.frames + ' frames)';
        state.appendChild(el('div', job.state === 'failed' ? 'warn' : null, text));
        if (o.splat && (o.splat.view || o.splat.file)) {
          const a = el('a', null, job.state === 'done' ? 'View model' : 'View earlier model');
          a.href = o.splat.view || o.splat.file;
          a.target = '_blank';
          a.rel = 'noopener';
          state.appendChild(a);
        }
        if (o.splat && o.splat.trim) {
          const t = o.splat.trim;
          const deg = v => (v >= 0 ? '+' : '') + v.toFixed(2) + '\u00b0';
          const d = el('div', null, 'Camera trim (' + t.status + '): roll ' + deg(t.roll) +
            ', tilt ' + deg(t.tilt) + ', pan ' + deg(t.pan) + ' ');
          if (t.file) {
            const a = el('a', null, 'Calibration file');
            a.href = t.file;
            a.download = t.camera_model + '-calibration.json';
            d.appendChild(a);
          }
          state.appendChild(d);
        }
        if (job.error) state.appendChild(el('div', 'warn', job.error));
        if (job.log_tail) {
          const d = el('details');
          d.dataset.job = job.id;
          d.open = open.has(job.id);
          d.appendChild(el('summary', null, 'Log'));
          d.appendChild(el('pre', 'log', job.log_tail));
          state.appendChild(d);
        }
        if (job.has_log) {
          const a = el('a', null, 'Full log');
          a.href = base + 'log/' + encodeURIComponent(job.id);
          a.target = '_blank';
          a.rel = 'noopener';
          state.appendChild(a);
        }
      } else if (o.request) {
        state.textContent = 'Requested';
      } else {
        state.textContent = o.reason ? 'Not made: ' + o.reason : '';
      }
      if (active) {
        act.appendChild(postForm('job/' + encodeURIComponent(job.id) + '/cancel', 'Cancel', 'plain'));
      } else if (!o.request) {
        act.appendChild(postForm('orbit/' + o.key + '/splat', job ? 'Make again' : 'Make splat', 'plain'));
      }
      if (job && job.state === 'waiting_clock') {
        const input = el('input');
        input.type = 'text';
        input.name = 'offset_s';
        input.size = 8;
        input.placeholder = 'offset s';
        input.title = 'Seconds to add to the camera clock to match the telemetry log';
        act.appendChild(postForm('orbit/' + o.key + '/splat', 'Use offset', 'plain', input));
      }
      tr.appendChild(state);
      tr.appendChild(act);
      t.appendChild(tr);
    });
    box.appendChild(t);
  }

  function drawSources(r) {
    const box = document.getElementById('sources-admin');
    box.textContent = '';
    const rows = [];
    (r.all_detections || []).forEach(d => rows.push({
      kind: 'detection', key: d.number, name: 'D' + d.number, how: 'Camera detection',
      peak: d.peak_c, first: d.first_t, n: d.count, hidden: d.hidden,
      acc: d.acc_m, note: d.far ? 'Last seen from a low angle' : ''}));
    (r.all_hotspots || []).forEach(h => rows.push({
      kind: 'hotspot', key: h.number, name: 'H' + h.number,
      how: 'Above ' + r.threshold_c + ' °C', peak: h.max_c, first: h.first_t,
      n: h.count, hidden: h.hidden, acc: h.far ? h.along_m : h.acc_m,
      note: h.far ? 'Seen from far, go and look: not on the public page' :
        (h.count < 3 ? 'Not on the public page (under 3 readings)' : '')}));
    if (!rows.length) {
      box.appendChild(el('p', 'none', 'None yet.'));
      return;
    }
    rows.sort((a, b) => (b.peak || 0) - (a.peak || 0));
    const t = el('table');
    const head = el('tr');
    ['', 'Found by', 'Within about', 'Peak', 'First seen', 'Readings', '', ''].forEach(
      h => head.appendChild(el('th', null, h)));
    t.appendChild(head);
    rows.forEach(x => {
      const tr = el('tr', x.hidden ? 'removed' : null);
      tr.appendChild(el('td', null, x.name));
      tr.appendChild(el('td', null, x.how));
      tr.appendChild(el('td', null, x.acc === null || x.acc === undefined ? '' :
        Math.round(x.acc) + ' m'));
      tr.appendChild(el('td', null, x.peak === null || x.peak === undefined ? '' :
        x.peak.toFixed(0) + ' °C'));
      tr.appendChild(el('td', null, time(x.first)));
      tr.appendChild(el('td', null, x.n));
      tr.appendChild(el('td', null, x.hidden ? 'Removed' : x.note));
      const act = el('td');
      act.appendChild(postForm('source/' + x.kind + '/' + x.key + '/' +
        (x.hidden ? 'restore' : 'remove'), x.hidden ? 'Restore' : 'Remove', 'plain'));
      tr.appendChild(act);
      t.appendChild(tr);
    });
    box.appendChild(t);
  }

  // called by report.js for each heat source marker's popup
  window.flightreportPopup = (div, kind, item) => {
    if (kind === 'combined') {
      item.members.forEach(m => {
        const name = m.kind[0].toUpperCase() + m.number;
        div.appendChild(postForm('source/' + m.kind + '/' + m.number + '/remove',
          'Remove ' + name, 'plain'));
      });
      return;
    }
    const p = el('div', 'popup-act');
    p.appendChild(postForm('source/' + kind + '/' + item.number + '/remove',
      'Remove from report', 'plain'));
    div.appendChild(p);
  };

  document.addEventListener('flightreport', ev => {
    drawFacts(ev.detail);
    drawSources(ev.detail);
    drawOrbits(ev.detail);
  });
})();
