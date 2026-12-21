// Flight report page. Data comes from the JSON named by
// <body data-report>, read again while the flight or a splat is active.
// All text from the data is set with textContent, never as HTML.
(function () {
  'use strict';

  const root = document.getElementById('report');
  const url = document.body.dataset.report;
  const POLL_MS = 10000;
  let map = null;
  let layers = null;
  let layerControl;
  let fitted = false;
  let last = null;

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
  }

  function fmtTime(t) {
    if (!t) return '';
    const d = new Date(t * 1000);
    return d.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit', second: '2-digit'});
  }

  function fmtDate(t) {
    if (!t) return '';
    return new Date(t * 1000).toLocaleString([], {
      year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
      timeZoneName: 'short'});
  }

  function fmtLatLon(lat, lon) {
    return lat.toFixed(6) + ', ' + lon.toFixed(6);
  }

  function fmtMetres(m) {
    return (m >= 100 ? Math.round(m / 10) * 10 : Math.round(m)) + ' m';
  }

  // about how far out a heat source's position may be
  function accuracy(x) {
    return x.acc_m === undefined || x.acc_m === null ? '' :
      'Position within about ' + fmtMetres(x.acc_m);
  }

  // corners of an ellipse with half-lengths along and across a bearing
  function ellipse(lat, lon, along, across, bearing) {
    const b = bearing * Math.PI / 180;
    const points = [];
    for (let i = 0; i < 48; i++) {
      const a = i * Math.PI / 24;
      const u = along * Math.cos(a);
      const v = across * Math.sin(a);
      const north = u * Math.cos(b) - v * Math.sin(b);
      const east = u * Math.sin(b) + v * Math.cos(b);
      points.push([lat + north / 111320,
        lon + east / (111320 * Math.cos(lat * Math.PI / 180))]);
    }
    return points;
  }

  // UTM grid reference (WGS84, which MGA2020 matches to within a couple of metres)
  function utm(lat, lon) {
    const a = 6378137.0, f = 1 / 298.257223563, k0 = 0.9996;
    const e2 = f * (2 - f), ep2 = e2 / (1 - e2);
    const zone = Math.min(60, Math.floor((lon + 180) / 6) + 1);
    const lon0 = ((zone - 1) * 6 - 180 + 3) * Math.PI / 180;
    const phi = lat * Math.PI / 180, lam = lon * Math.PI / 180;
    const N = a / Math.sqrt(1 - e2 * Math.sin(phi) ** 2);
    const T = Math.tan(phi) ** 2, C = ep2 * Math.cos(phi) ** 2;
    const A = Math.cos(phi) * (lam - lon0);
    const M = a * ((1 - e2 / 4 - 3 * e2 * e2 / 64 - 5 * e2 ** 3 / 256) * phi
      - (3 * e2 / 8 + 3 * e2 * e2 / 32 + 45 * e2 ** 3 / 1024) * Math.sin(2 * phi)
      + (15 * e2 * e2 / 256 + 45 * e2 ** 3 / 1024) * Math.sin(4 * phi)
      - (35 * e2 ** 3 / 3072) * Math.sin(6 * phi));
    const E = k0 * N * (A + (1 - T + C) * A ** 3 / 6
      + (5 - 18 * T + T * T + 72 * C - 58 * ep2) * A ** 5 / 120) + 500000;
    let Nn = k0 * (M + N * Math.tan(phi) * (A * A / 2
      + (5 - T + 9 * C + 4 * C * C) * A ** 4 / 24
      + (61 - 58 * T + T * T + 600 * C - 330 * ep2) * A ** 6 / 720));
    if (lat < 0) Nn += 10000000;
    return zone + (lat < 0 ? 'S ' : 'N ') + Math.round(E) + ' ' + Math.round(Nn);
  }

  // kind and item let the operator's page add its controls to a marker
  function popup(lines, kind, item) {
    const d = el('div', 'popup');
    for (const line of lines) if (line) d.appendChild(el('div', null, line));
    if (item && item.images && item.images.length) {
      // a small image that opens the gallery of the source's images
      const name = kind[0].toUpperCase() + item.number;
      const shots = gallery(name, item.images);
      const c = thermalCanvas(item.images[0], 'Thermal image of ' + shots[0].caption, popupCanvases);
      c.title = 'Show the images';
      c.addEventListener('click', () => showLarge(shots, 0));
      const fig = el('figure', 'thumb');
      fig.appendChild(c);
      if (shots.length > 1) fig.appendChild(el('figcaption', null, shots.length + ' images'));
      d.appendChild(fig);
    }
    if (item) {
      d.dataset.kind = kind;
      d.dataset.number = item.number;
    }
    if (kind && window.flightreportPopup) window.flightreportPopup(d, kind, item);
    return d;
  }

  function updateModelLink(popup, report) {
    const box = popup.getContent();
    if (!box.dataset || !box.dataset.kind) return;
    const sources = report[box.dataset.kind === 'combined' ? 'combined' : box.dataset.kind + 's'];
    const item = (sources || []).find(s => s.number === Number(box.dataset.number));
    const old = box.querySelector('.model-link');
    const href = item && item.model_view;
    if (old ? old.getAttribute('href') === href : !href) return;
    if (old) old.remove();
    if (href) {
      const a = link('3D model', href);
      a.className = 'model-link';
      box.appendChild(a);
    }
    popup.update();
  }

  function buildPage() {
    root.textContent = '';
    const head = el('header', 'head');
    head.appendChild(el('h1', null, ''));
    head.appendChild(el('p', 'status'));
    root.appendChild(head);
    const mapDiv = el('div', 'map');
    mapDiv.id = 'map';
    root.appendChild(mapDiv);
    root.appendChild(el('section', 'findings'));
    root.appendChild(el('section', 'orbits'));
    root.appendChild(el('section', 'videos'));
    root.appendChild(el('footer', 'foot'));
    map = L.map(mapDiv, {zoomControl: true});
    map.on('popupopen', ev => updateModelLink(ev.popup, last));
    layers = {
      mission: L.layerGroup().addTo(map),
      track: L.layerGroup().addTo(map),
      orbits: L.layerGroup().addTo(map),
      hotspots: L.layerGroup().addTo(map),
      detections: L.layerGroup().addTo(map),
    };
    layerControl = L.control.layers(null, {
      'Mission': layers.mission, 'Flight track': layers.track,
      'Orbits': layers.orbits, 'Hotspots (threshold)': layers.hotspots,
      'Camera detections': layers.detections,
    }, {collapsed: true}).addTo(map);
    L.control.scale({imperial: false, maxWidth: 160}).addTo(map);
    addRuler();
    addClickPosition();
    map.setView([-35.3, 149.1], 10);
  }

  function fmtDistance(m) {
    return m < 1000 ? Math.round(m) + ' m' : (m / 1000).toFixed(m < 10000 ? 2 : 1) + ' km';
  }

  // A ruler: with it on, click two points, or press and drag between
  // them, for the distance. Escape or the button turns it off.
  function addRuler() {
    const layer = L.layerGroup().addTo(map);
    let on = false, start = null, line = null, done = false, down = null, second = false;
    const button = L.DomUtil.create('a', 'ruler');
    button.href = '#';
    button.title = 'Measure a distance: click two points, or drag between them';
    button.setAttribute('role', 'button');
    button.setAttribute('aria-label', 'Measure a distance');
    button.setAttribute('aria-pressed', 'false');
    button.innerHTML = '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true">' +
      '<path fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" ' +
      'd="M3 17 17 3l4 4L7 21zM7.5 12.5l2 2M10.5 9.5l2 2M13.5 6.5l2 2"/></svg>';

    function draw(to) {
      if (!line) {
        line = L.polyline([start, to], {color: '#00e5ff', weight: 3, interactive: false})
          .addTo(layer);
        line.bindTooltip('', {permanent: true, direction: 'center', className: 'ruler-label'});
      }
      line.setLatLngs([start, to]);
      line.setTooltipContent(fmtDistance(map.distance(start, to)));
    }
    function clear() {
      layer.clearLayers();
      start = line = down = null;
      done = second = false;
    }
    function set(state) {
      on = state;
      clear();
      button.classList.toggle('on', on);
      button.setAttribute('aria-pressed', String(on));
      map.getContainer().classList.toggle('measuring', on);
      if (on) { map.dragging.disable(); map.closePopup(); } else map.dragging.enable();
    }
    map.on('mousedown', ev => {
      if (!on) return;
      second = start !== null && !done;
      if (!second) {
        clear();
        start = ev.latlng;
        L.circleMarker(start, {radius: 4, color: '#00e5ff', interactive: false}).addTo(layer);
      }
      down = ev.containerPoint;
    });
    map.on('mousemove', ev => {
      if (on && start && !done) draw(ev.latlng);
    });
    map.on('mouseup', ev => {
      if (!on || !start || done || !down) return;
      // a drag ends where it is let go; else the second click ends it
      if (second || ev.containerPoint.distanceTo(down) > 6) {
        draw(ev.latlng);
        L.circleMarker(ev.latlng, {radius: 4, color: '#00e5ff', interactive: false}).addTo(layer);
        done = true;
      }
      down = null;
    });
    map.on('popupopen', () => { if (on) map.closePopup(); });
    document.addEventListener('keydown', ev => {
      if (ev.key === 'Escape' && on) set(false);
    });
    L.DomEvent.on(button, 'click', ev => {
      L.DomEvent.stop(ev);
      set(!on);
    });
    L.DomEvent.disableClickPropagation(button);
    const Ruler = L.Control.extend({
      onAdd: () => {
        const box = L.DomUtil.create('div', 'leaflet-bar');
        box.appendChild(button);
        return box;
      },
    });
    new Ruler({position: 'topleft'}).addTo(map);
  }

  // tile choices: [name, url, native zoom, subdomains, attribution]
  const GOOGLE = 'https://mt{s}.google.com/vt/lyrs=';
  const TILES = [
    ['Google Hybrid', GOOGLE + 'y&x={x}&y={y}&z={z}', 20, '0123', 'Imagery &copy; Google'],
    ['Google Satellite', GOOGLE + 's&x={x}&y={y}&z={z}', 20, '0123', 'Imagery &copy; Google'],
    ['Google Terrain', GOOGLE + 'p&x={x}&y={y}&z={z}', 20, '0123', 'Map data &copy; Google'],
    ['ESRI Satellite', 'https://server.arcgisonline.com/ArcGIS/rest/services/' +
      'World_Imagery/MapServer/tile/{z}/{y}/{x}', 19, '',
      'Imagery &copy; Esri and its data providers'],
    ['NSW Topographic', 'https://maps.six.nsw.gov.au/arcgis/rest/services/public/' +
      'NSW_Topo_Map/MapServer/tile/{z}/{y}/{x}', 16, '', '&copy; NSW Spatial Services'],
    ['OpenStreetMap', 'https://tile.openstreetmap.org/{z}/{x}/{y}.png', 19, '',
      '&copy; OpenStreetMap contributors'],
  ];
  const TILES_KEY = 'flightreport-tiles';

  function stored(key, value) {
    try {
      if (value === undefined) return localStorage.getItem(key);
      localStorage.setItem(key, value);
    } catch (e) { /* storage may be turned off */ }
    return null;
  }

  // The report's own tiles are shown first, unless the reader chose
  // others. If they fail before any tile loads, the fallback is used.
  function setTiles(m) {
    const list = TILES.slice();
    if (!list.some(t => t[1] === m.tiles))
      list.unshift(['Default', m.tiles, 20, m.subdomains || 'abc', m.attribution || '']);
    if (m.fallback && !list.some(t => t[1] === m.fallback))
      list.push(['Fallback', m.fallback, 19, '', m.fallback_attribution || '']);
    const byName = {};
    let first = null, fallback = null;
    for (const [name, tiles, zoom, subdomains, attribution] of list) {
      const layer = L.tileLayer(tiles, {
        maxZoom: 21, maxNativeZoom: zoom, subdomains: subdomains || 'abc', attribution});
      byName[name] = layer;
      if (tiles === m.tiles) first = layer;
      if (tiles === m.fallback) fallback = layer;
      layerControl.addBaseLayer(layer, name);
    }
    const chosen = byName[stored(TILES_KEY)];
    (chosen || first).addTo(map);
    map.on('baselayerchange', ev => stored(TILES_KEY, ev.name));
    if (chosen || !fallback || fallback === first) return;
    let loaded = false, errors = 0;
    first.on('tileload', () => { loaded = true; });
    first.on('tileerror', () => {
      if (loaded || ++errors < 3 || !map.hasLayer(first)) return;
      map.removeLayer(first);
      fallback.addTo(map);
    });
  }

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext)
      return navigator.clipboard.writeText(text);
    const t = el('textarea');
    t.value = text;
    t.style.position = 'fixed';
    t.style.opacity = '0';
    document.body.appendChild(t);
    t.select();
    const ok = document.execCommand('copy');
    t.remove();
    return ok ? Promise.resolve() : Promise.reject(new Error('copy failed'));
  }

  // a click on the map shows its position, with a button to copy it
  function addClickPosition() {
    const layer = L.layerGroup().addTo(map);
    const box = L.DomUtil.create('div', 'click-pos leaflet-bar');
    const text = el('span');
    const copy = el('button', null, 'Copy');
    const close = el('button', 'close', '×');
    copy.type = close.type = 'button';
    close.title = 'Clear the position';
    close.setAttribute('aria-label', 'Clear the position');
    box.append(text, copy, close);
    box.hidden = true;
    L.DomEvent.disableClickPropagation(box);
    map.on('click', ev => {
      if (map.getContainer().classList.contains('measuring')) return;
      const p = ev.latlng.wrap();
      text.textContent = p.lat.toFixed(6) + ', ' + p.lng.toFixed(6);
      copy.textContent = 'Copy';
      box.hidden = false;
      layer.clearLayers();
      L.circleMarker(ev.latlng, {radius: 5, color: '#fff', weight: 2, fillColor: '#1d5fb4',
        fillOpacity: 1, interactive: false}).addTo(layer);
    });
    copy.addEventListener('click', () => {
      copyText(text.textContent).then(
        () => { copy.textContent = 'Copied'; }, () => { copy.textContent = 'Copy failed'; });
    });
    close.addEventListener('click', () => {
      box.hidden = true;
      layer.clearLayers();
    });
    const Position = L.Control.extend({onAdd: () => box});
    new Position({position: 'bottomleft'}).addTo(map);
  }

  function drawMap(r) {
    if (!map.tilesSet && r.map && r.map.tiles) {
      setTiles(r.map);
      map.tilesSet = true;
    }
    // active updates leave an open popup alone; the final update redraws
    if (r.active && map._popup && map._popup.isOpen()) {
      updateModelLink(map._popup, r);
      return;
    }
    for (const k in layers) layers[k].clearLayers();
    popupCanvases = [];
    const bounds = [];
    if (r.mission.length) {
      const pts = r.mission.map(p => [p.lat, p.lon]);
      L.polyline(pts, {color: '#ffd60a', weight: 2, dashArray: '6 6'}).addTo(layers.mission);
      r.mission.forEach(p => {
        L.circleMarker([p.lat, p.lon], {radius: 4, color: '#ffd60a', weight: 1,
          fillColor: '#fff', fillOpacity: 1})
          .bindTooltip(String(p.seq)).addTo(layers.mission);
        bounds.push([p.lat, p.lon]);
      });
    }
    if (r.track.length) {
      const pts = r.track.map(p => [p[1], p[2]]);
      L.polyline(pts, {color: '#ffffff', weight: 2, opacity: 0.9}).addTo(layers.track);
      pts.forEach(p => bounds.push(p));
      if (r.status === 'live') {
        const p = r.track[r.track.length - 1];
        L.circleMarker([p[1], p[2]], {radius: 6, color: '#fff', weight: 2,
          fillColor: '#1a202c', fillOpacity: 1})
          .bindTooltip('Aircraft, ' + fmtTime(p[0])).addTo(layers.track);
      }
    }
    r.orbits.forEach((o, i) => {
      L.circle([o.lat, o.lon], {radius: o.radius_m, color: '#6b46c1', weight: 2,
        fill: false}).bindPopup(popup(['Orbit ' + (i + 1),
        fmtTime(o.start) + ' to ' + fmtTime(o.end)])).addTo(layers.orbits);
    });
    r.hotspots.forEach(h => {
      const lines = ['Hotspot H' + h.number, h.max_c.toFixed(0) + ' °C peak',
        h.count + (h.count === 1 ? ' reading' : ' readings'), fmtLatLon(h.lat, h.lon), utm(h.lat, h.lon),
        h.approximate ? 'Position is approximate (no terrain data)' : ''];
      if (h.far) {
        // only on the operator's page: somewhere inside the ellipse
        lines[0] = 'Seen from far: H' + h.number;
        lines.push('Only seen from a low angle (' + Math.round(h.max_elevation) +
          '° below the horizon at most). Go and look: it may be up to ' +
          fmtMetres(h.along_m) + ' nearer or further along the view.');
        L.polygon(ellipse(h.lat, h.lon, h.along_m, h.across_m, h.bearing_deg),
          {color: '#b7791f', weight: 2, dashArray: '6 5', fillColor: '#ecc94b',
            fillOpacity: 0.12, interactive: false}).addTo(layers.hotspots);
        L.circleMarker([h.lat, h.lon], {radius: 6, color: '#b7791f', weight: 2,
          dashArray: '3 3', fillColor: '#ecc94b', fillOpacity: 0.5})
          .bindPopup(popup(lines, 'hotspot', h)).addTo(layers.hotspots);
        return;
      }
      lines.push(accuracy(h));
      L.circleMarker([h.lat, h.lon], {radius: 7, color: '#c05621', weight: 2,
        fillColor: '#ed8936', fillOpacity: 0.7})
        .bindPopup(popup(lines, 'hotspot', h))
        .addTo(layers.hotspots);
      bounds.push([h.lat, h.lon]);
    });
    r.detections.forEach(d => {
      L.circleMarker([d.lat, d.lon], {radius: 7, color: '#9b2c2c', weight: 2,
        fillColor: '#e53e3e', fillOpacity: 0.8})
        .bindPopup(popup(['Detection D' + d.number,
          d.peak_c === null ? '' : d.peak_c.toFixed(0) + ' °C peak',
          d.count + (d.count === 1 ? ' reading' : ' readings'),
          fmtLatLon(d.lat, d.lon), utm(d.lat, d.lon), accuracy(d),
          d.far ? 'Last seen from a low angle: the position may be well off' : ''],
          'detection', d))
        .addTo(layers.detections);
      bounds.push([d.lat, d.lon]);
    });
    const combined = r.combined || [];
    if (combined.length && !layers.combined) {
      layers.combined = L.layerGroup().addTo(map);
      layerControl.addOverlay(layers.combined, 'Combined heat sources');
    } else if (!combined.length && layers.combined) {
      layerControl.removeLayer(layers.combined);
      map.removeLayer(layers.combined);
      delete layers.combined;
    }
    combined.forEach(c => {
      L.circleMarker([c.lat, c.lon], {radius: 8, weight: 2, fillOpacity: 0.8,
        className: 'combined-source'})
        .bindPopup(popup(['Combined source C' + c.number, memberNames(c),
          c.peak_c === null ? '' : c.peak_c.toFixed(0) + ' °C peak',
          c.count + ' readings', fmtTime(c.first_t) + ' to ' + fmtTime(c.last_t),
          fmtLatLon(c.lat, c.lon), utm(c.lat, c.lon)], 'combined', c))
        .addTo(layers.combined);
      bounds.push([c.lat, c.lon]);
    });
    if (!fitted && bounds.length) {
      map.fitBounds(bounds, {padding: [30, 30], maxZoom: 17});
      fitted = true;
    }
  }

  function row(cells, onClick) {
    const tr = el('tr');
    cells.forEach(c => {
      const td = el('td');
      if (c instanceof Node) td.appendChild(c); else td.textContent = c;
      tr.appendChild(td);
    });
    if (onClick) {
      tr.className = 'click';
      tr.addEventListener('click', onClick);
    }
    return tr;
  }

  function table(headings) {
    const t = el('table');
    const tr = el('tr');
    headings.forEach(h => tr.appendChild(el('th', null, h)));
    t.appendChild(el('thead')).appendChild(tr);
    t.appendChild(el('tbody'));
    return t;
  }

  function link(text, href) {
    const a = el('a', null, text);
    a.href = href;
    a.target = '_blank';
    a.rel = 'noopener';
    return a;
  }

  // Thermal images arrive grey (cold dark, hot bright) and are coloured
  // here, so the reader can choose the palette.
  const PALETTES = {
    'Iron': [[0, 0, 0], [40, 10, 90], [140, 30, 120], [220, 70, 50], [250, 160, 20], [255, 245, 180]],
    'White hot': [[0, 0, 0], [255, 255, 255]],
    'Black hot': [[255, 255, 255], [0, 0, 0]],
    'Inferno': [[0, 0, 4], [66, 10, 104], [147, 38, 103], [221, 81, 58], [252, 165, 10], [252, 255, 164]],
    'Rainbow': [[0, 0, 128], [0, 90, 255], [0, 220, 220], [60, 220, 60], [255, 230, 0], [255, 60, 0]],
  };
  let canvases = [];
  let popupCanvases = [];
  let findingsState = null;
  let palette = 'Iron';
  // the temperatures the colours span: each image's own, or the reader's
  const range = {manual: false, low: 10, high: 60};
  try {
    const saved = localStorage.getItem('flightreport-palette');
    if (saved in PALETTES) palette = saved;
    const r = JSON.parse(localStorage.getItem('flightreport-range') || 'null');
    if (r && isFinite(r.low) && isFinite(r.high)) {
      range.manual = !!r.manual;
      range.low = +r.low;
      range.high = +r.high;
    }
  } catch (e) { /* storage is not available */ }

  function lut(name) {
    const stops = PALETTES[name];
    const out = new Uint8Array(256 * 3);
    for (let i = 0; i < 256; i++) {
      const pos = i / 255 * (stops.length - 1);
      const lo = Math.min(Math.floor(pos), stops.length - 2);
      const f = pos - lo;
      for (let k = 0; k < 3; k++) {
        out[i * 3 + k] = Math.round(stops[lo][k] * (1 - f) + stops[lo + 1][k] * f);
      }
    }
    return out;
  }

  function paint(c) {
    const img = c.greyImage;
    if (!img || !img.complete || !img.naturalWidth) return;
    c.width = img.naturalWidth;
    c.height = img.naturalHeight;
    const ctx = c.getContext('2d');
    ctx.drawImage(img, 0, 0);
    const px = ctx.getImageData(0, 0, c.width, c.height);
    const table = lut(palette);
    // a grey level as a fraction of the image's range
    const frac = g => (c.curve === 'sqrt' ? (g / 255) * (g / 255) : g / 255);
    let stretch;
    if (range.manual && c.rangeC && range.high > range.low) {
      // the reader's range, straight across the palette
      const span = c.rangeC[1] - c.rangeC[0];
      const v0 = (range.low - c.rangeC[0]) / span;
      const v1 = (range.high - c.rangeC[0]) / span;
      stretch = new Uint8Array(256);
      for (let g = 0; g < 256; g++) {
        stretch[g] = Math.max(0, Math.min(255, Math.round((frac(g) - v0) / (v1 - v0) * 255)));
      }
      c.note = 'colours span ' + range.low.toFixed(0) + ' to ' + range.high.toFixed(0) + ' \u00b0C';
    } else {
      const hist = new Uint32Array(256);
      for (let i = 0; i < px.data.length; i += 4) hist[px.data[i]]++;
      const tone = toneTable(hist, frac, c.rangeC);
      stretch = tone.table;
      c.note = toneCaption(tone);
    }
    for (let i = 0; i < px.data.length; i += 4) {
      const v = stretch[px.data[i]] * 3;
      px.data[i] = table[v];
      px.data[i + 1] = table[v + 1];
      px.data[i + 2] = table[v + 2];
    }
    ctx.putImageData(px, 0, 0);
    if (c.mark) {
      // a ring round the hot point the camera reported
      const x = c.mark[0] * (c.width - 1);
      const y = c.mark[1] * (c.height - 1);
      for (const [colour, width] of [['#000', 6], ['#fff', 3]]) {
        ctx.beginPath();
        ctx.arc(x, y, 16, 0, 2 * Math.PI);
        ctx.strokeStyle = colour;
        ctx.lineWidth = width;
        ctx.stroke();
      }
    }
  }

  // The automatic colours. The palette is split: its lower part shows the
  // image's own background (ground, canopy), from its cold end up to the
  // "knee", the temperature where the background's histogram runs out.
  // Its upper part is a fixed logarithmic scale of degrees above the
  // knee, so the top colour is reached only by a real heat source and
  // means the same in every image.
  const TONE = {
    BG: 0.60,      // share of the palette given to the background
    EQ: 0.5,       // background: blend of linear (0) and equalised (1)
    LOW_Q: 0.005,  // quantile shown as the coldest colour
    DENS: 0.002,   // knee: pixel density, as a fraction of the peak density
    WIN_C: 1.0,    // window the density is measured over, degrees
    SOFT_C: 3.0,   // softness of the log scale above the knee, degrees
    TOP_C: 30.0,   // degrees above the knee that reach the top colour
  };

  // hist: Uint32Array(256) of grey levels. frac(g): a grey level as a
  // fraction of the image's range (undoes the server's curve). rangeC:
  // [temperature of grey 0, of grey 255] or null if not known.
  // Returns {table, lowC, kneeC, topC, hotC}; the temperatures are null
  // without rangeC.
  function toneTable(hist, frac, rangeC) {
    const T = new Float64Array(256);
    const span = rangeC ? rangeC[1] - rangeC[0] : 1;
    for (let g = 0; g < 256; g++) T[g] = (rangeC ? rangeC[0] : 0) + frac(g) * span;
    // cum[g]: pixels below level g; edge[g]: the cold edge of level g
    const cum = new Float64Array(257);
    const edge = new Float64Array(257);
    for (let g = 0; g < 256; g++) {
      cum[g + 1] = cum[g] + hist[g];
      edge[g] = g ? (T[g] + T[g - 1]) / 2 : T[0];
    }
    edge[256] = T[255];
    const n = cum[256];
    const level = q => {
      let g = 0;
      while (g < 255 && cum[g + 1] < q * n) g++;
      return g;
    };
    const g0 = level(TONE.LOW_Q);
    const med = level(0.5);
    let top = 255;
    while (top > 0 && !hist[top]) top--;
    // one "degree": real if the range is known, else half the spread of
    // the cold half of the image
    const deg = rangeC ? 1 : Math.max((T[med] - T[g0]) / 2, 1e-4);

    // pixels per degree in the window above each level
    const dens = new Float64Array(256);
    let peak = 0;
    for (let g = 0, j = 1; g < 256; g++) {
      if (j <= g) j = g + 1;
      while (j < 256 && edge[j] < T[g] + TONE.WIN_C * deg) j++;
      dens[g] = (cum[j] - cum[g]) / Math.max(edge[j] - edge[g], 1e-6);
      if (dens[g] > peak) peak = dens[g];
    }
    // the knee: up from the median, the first level where the density
    // falls away
    let k = med;
    while (k < 255 && dens[k] >= TONE.DENS * peak) k++;

    const t0 = T[g0];
    const tk = Math.max(T[k], t0 + 0.5 * deg);
    const soft = TONE.SOFT_C * deg;
    const norm = Math.log1p(TONE.TOP_C / TONE.SOFT_C);
    const table = new Uint8Array(256);
    for (let g = 0; g < 256; g++) {
      let p;
      if (T[g] <= tk) {
        const lin = Math.max(0, Math.min(1, (T[g] - t0) / (tk - t0)));
        const eq = Math.min(1, cum[g + 1] / Math.max(cum[k + 1], 1));
        p = TONE.BG * ((1 - TONE.EQ) * lin + TONE.EQ * eq);
      } else {
        const t = Math.min(1, Math.log1p((T[g] - tk) / soft) / norm);
        p = TONE.BG + (1 - TONE.BG) * t;
      }
      table[g] = Math.round(p * 255);
    }
    return {
      table: table,
      lowC: rangeC ? t0 : null,
      kneeC: rangeC ? tk : null,
      topC: rangeC ? tk + TONE.TOP_C : null,
      hotC: rangeC ? T[top] : null,
    };
  }

  // The caption for an automatically mapped image
  function toneCaption(tone) {
    if (tone.kneeC === null) return '';
    const f = v => String(Math.round(v) || 0);
    let s = 'background ' + f(tone.lowC) + ' to ' + f(tone.kneeC) + ' \u00B0C in the darker colours';
    if (tone.hotC > tone.kneeC + 5) {
      s += '; hotter than that in the brighter ones, the top colour at ' +
           f(tone.topC) + ' \u00B0C and above (hottest here ' + f(tone.hotC) + ' \u00B0C)';
    } else {
      s += '; nothing much hotter in view (hottest ' + f(tone.hotC) + ' \u00B0C)';
    }
    return s;
  }


  // list: the canvases repainted with it; none for the large view's own
  function thermalCanvas(im, label, list) {
    const c = el('canvas', 'thermal');
    c.setAttribute('role', 'img');
    c.setAttribute('aria-label', label);
    c.title = 'Show larger';
    c.mark = im.mark || null;
    c.curve = im.curve || null;
    c.rangeC = im.range_c && im.range_c[1] > im.range_c[0] ? im.range_c : null;
    c.greyImage = new Image();
    c.greyImage.onload = () => paint(c);
    c.greyImage.src = 'images/' + im.file;
    if (list) list.push(c);
    return c;
  }

  function repaint() {
    canvases.forEach(paint);
    popupCanvases.forEach(paint);
    if (large) large.paint();
  }

  // the images of a source with their captions, for the large view
  function gallery(name, images) {
    return images.map(im => {
      const angle = im.elevation === undefined ? '' : ' looking down ' + im.elevation + '°';
      const where = 'From the ' + im.from + angle + ', ' + fmtTime(im.t);
      return {im: im, where: where,
        caption: name + ' from the ' + im.from + angle + ', ' + fmtTime(im.t)};
    });
  }

  // Automatic range, or a low and a high temperature for every image
  function rangeChooser() {
    const box = el('span', 'range');
    const mode = el('select');
    ['Auto range', 'Manual range'].forEach((name, i) => {
      const o = el('option', null, name);
      o.selected = (i === 1) === range.manual;
      mode.appendChild(o);
    });
    mode.setAttribute('aria-label', 'Temperature range');
    box.appendChild(mode);
    const inputs = ['low', 'high'].map(key => {
      const label = el('label', null, (key === 'low' ? ' Low ' : ' High '));
      const input = el('input');
      input.type = 'number';
      input.step = '1';
      input.value = range[key];
      label.appendChild(input);
      label.appendChild(document.createTextNode(' \u00b0C'));
      box.appendChild(label);
      return [key, input, label];
    });
    const apply = () => {
      range.manual = mode.selectedIndex === 1;
      inputs.forEach(([key, input, label]) => {
        const v = parseFloat(input.value);
        if (isFinite(v)) range[key] = v;
        label.hidden = !range.manual;
      });
      try { localStorage.setItem('flightreport-range', JSON.stringify(range)); } catch (e) { /* ignore */ }
      repaint();
    };
    mode.addEventListener('change', apply);
    inputs.forEach(([, input]) => input.addEventListener('input', apply));
    inputs.forEach(([, , label]) => { label.hidden = !range.manual; });
    return box;
  }

  function paletteChooser() {
    const label = el('label', 'palette', 'Thermal image colours ');
    const select = el('select');
    Object.keys(PALETTES).forEach(name => {
      const o = el('option', null, name);
      o.selected = name === palette;
      select.appendChild(o);
    });
    select.addEventListener('change', () => {
      palette = select.value;
      try { localStorage.setItem('flightreport-palette', palette); } catch (e) { /* ignore */ }
      repaint();
    });
    label.appendChild(select);
    const box = el('div', 'palette');
    box.appendChild(label);
    box.appendChild(rangeChooser());
    return box;
  }

  function copyCanvas(from, to) {
    to.width = from.width;
    to.height = from.height;
    to.getContext('2d').drawImage(from, 0, 0);
  }

  // A larger view over the page of one of a source's images, with arrows
  // and the arrow keys to go through the rest: click elsewhere or press
  // Escape to close.
  let large = null;

  function showLarge(shots, index) {
    closeLarge();
    const box = el('div', 'lightbox');
    box.setAttribute('role', 'dialog');
    const fig = el('figure');
    const big = el('canvas');
    const text = el('figcaption');
    fig.appendChild(big);
    fig.appendChild(text);
    const close = el('button', 'close', 'Close');
    box.appendChild(close);
    box.appendChild(fig);
    let source = null;
    const paintLarge = () => {
      const img = source.greyImage;
      if (!img.complete || !img.naturalWidth) return;
      paint(source);
      copyCanvas(source, big);
      text.textContent = shots[index].caption +
        (shots.length > 1 ? ' \u00b7 ' + (index + 1) + ' of ' + shots.length : '') +
        (source.note ? ' \u00b7 ' + source.note : '');
    };
    const go = step => {
      index = (index + step + shots.length) % shots.length;
      box.setAttribute('aria-label', shots[index].caption);
      const c = source = thermalCanvas(shots[index].im, shots[index].caption);
      c.greyImage.onload = () => { if (source === c) paintLarge(); };
      paintLarge();
    };
    if (shots.length > 1) {
      [['prev', '\u2039', 'Previous image', -1], ['next', '\u203a', 'Next image', 1]].forEach(
        ([cls, sign, label, step]) => {
          const b = el('button', 'step ' + cls, sign);
          b.setAttribute('aria-label', label);
          b.addEventListener('click', ev => { ev.stopPropagation(); go(step); });
          box.appendChild(b);
        });
    }
    box.addEventListener('click', closeLarge);
    document.body.appendChild(box);
    large = {box: box, paint: paintLarge, go: go, count: shots.length};
    go(0);
    close.focus();
  }

  function closeLarge() {
    if (large) large.box.remove();
    large = null;
  }

  document.addEventListener('keydown', ev => {
    if (!large) return;
    if (ev.key === 'Escape') closeLarge();
    else if (large.count > 1 && ev.key === 'ArrowLeft') large.go(-1);
    else if (large.count > 1 && ev.key === 'ArrowRight') large.go(1);
  });

  function videoLink(o) {
    return o.video ? link('View video', o.video) : link('Download video', o.clip);
  }

  function memberNames(c) {
    return c.members.map(m => m.kind[0].toUpperCase() + m.number).join(', ');
  }

  function drawFindings(r) {
    const sec = root.querySelector('.findings');
    // rebuilt only when something in it changed, so that the images and
    // the palette chooser are not replaced under the reader
    const state = JSON.stringify([r.detections, r.hotspots, r.combined, r.threshold_c, r.status,
      r.orbits.map(o => [o.target, o.video, o.clip])]);
    if (state === findingsState) return;
    findingsState = state;
    sec.textContent = '';
    sec.appendChild(el('h2', null, 'Heat sources'));
    canvases = [];
    const rows = [];
    // the video of an orbit flown around a source
    const videos = {};
    r.orbits.forEach(o => {
      if (o.target && o.target.number && (o.video || o.clip)) {
        videos[o.target.source + o.target.number] = o;
      }
    });
    r.detections.forEach(d => rows.push({
      name: 'D' + d.number, how: 'Camera detection', lat: d.lat, lon: d.lon,
      peak: d.peak_c, first: d.first_t, n: d.count, acc: d.acc_m,
      note: d.far ? 'last seen from a low angle' : '',
      images: d.images, orbit: videos['detection' + d.number]}));
    r.hotspots.forEach(h => rows.push({
      name: 'H' + h.number, how: 'Above ' + r.threshold_c + ' °C', lat: h.lat,
      lon: h.lon, peak: h.max_c, first: h.first_t, n: h.count,
      acc: h.far ? h.along_m : h.acc_m,
      note: h.far ? 'seen from far: go and look' :
        (h.approximate ? 'approximate position' : ''),
      images: h.images, orbit: videos['hotspot' + h.number]}));
    (r.combined || []).forEach(c => {
      const links = el('span');
      c.members.forEach(m => {
        const orbit = videos[m.kind + m.number];
        if (orbit) {
          if (links.childNodes.length) links.appendChild(document.createTextNode(', '));
          links.appendChild(videoLink(orbit));
        }
      });
      rows.push({name: 'C' + c.number, how: 'Combined (' + memberNames(c) + ')',
        lat: c.lat, lon: c.lon, peak: c.peak_c, first: c.first_t, n: c.count,
        images: c.images, links: links, note: 'Last seen ' + fmtTime(c.last_t)});
    });
    if (!rows.length) {
      sec.appendChild(el('p', 'none', r.status === 'live' ?
        'No heat sources found so far.' : 'No heat sources were found.'));
      return;
    }
    rows.sort((a, b) => (b.peak || 0) - (a.peak || 0));
    const t = table(['', 'Found by', 'Latitude, longitude', 'Grid (UTM)', 'Within about',
      'Peak', 'First seen', 'Readings', 'Video', '']);
    rows.forEach(x => {
      const video = x.orbit ? videoLink(x.orbit) : x.links || '';
      const tr = row([
        x.name, x.how, fmtLatLon(x.lat, x.lon), utm(x.lat, x.lon),
        x.acc === undefined || x.acc === null ? '' : fmtMetres(x.acc),
        x.peak === null ? '' : x.peak.toFixed(0) + ' °C', fmtTime(x.first),
        String(x.n), video, x.note,
      ], ev => {
        if (ev.target.closest('a, canvas')) return;
        map.setView([x.lat, x.lon], 17);
        window.scrollTo(0, 0);
      });
      t.tBodies[0].appendChild(tr);
      if (x.images && x.images.length) {
        tr.classList.add('has-images');
        const td = el('td', 'images');
        td.colSpan = 10;
        // the row shows the views from different directions; the large
        // view goes through them all
        const shots = gallery(x.name, x.images);
        shots.forEach((shot, i) => {
          if (shot.im.more) return;
          const fig = el('figure');
          const c = thermalCanvas(shot.im, 'Thermal image of ' + shot.caption, canvases);
          c.addEventListener('click', () => showLarge(shots, i));
          fig.appendChild(c);
          fig.appendChild(el('figcaption', null, shot.where));
          td.appendChild(fig);
        });
        t.tBodies[0].appendChild(el('tr', 'images')).appendChild(td);
      }
    });
    if (canvases.length) sec.appendChild(paletteChooser());
    sec.appendChild(t);
  }

  const SPLAT_TEXT = {queued: 'Queued', processing: 'Being made', failed: 'Could not be made'};

  function drawOrbits(r) {
    const sec = root.querySelector('.orbits');
    sec.textContent = '';
    if (!r.orbits.length) return;
    sec.appendChild(el('h2', null, 'Orbits and 3D thermal models'));
    const t = table(['', 'Time', 'Centre', 'Grid (UTM)', '3D thermal model', 'Thermal video']);
    r.orbits.forEach((o, i) => {
      let model = '';
      let video = '';
      if (o.video || o.clip) video = videoLink(o);
      if (o.splat) {
        const have = o.splat.view || o.splat.file;
        if (have) {
          model = el('span');
          model.appendChild(o.splat.view ? link('View model', o.splat.view) :
            link('Download model', o.splat.file));
          // an earlier model stays on show while a new one is made
          if (o.splat.state !== 'ready') {
            model.appendChild(document.createTextNode(' (a new one is being made)'));
          }
        } else if (o.splat.held) {
          model = 'Made; linked once the report is published';
        } else {
          model = SPLAT_TEXT[o.splat.state] || '';
        }
      }
      t.tBodies[0].appendChild(row([
        'Orbit ' + (i + 1), fmtTime(o.start) + ' to ' + fmtTime(o.end),
        fmtLatLon(o.lat, o.lon), utm(o.lat, o.lon), model, video]));
    });
    sec.appendChild(t);
  }

  function fmtSize(bytes) {
    return bytes < 1e9 ? Math.max(1, Math.round(bytes / 1e6)) + ' MB' :
      (bytes / 1e9).toFixed(1) + ' GB';
  }

  // the recorded video of the whole flight, in the pieces it was recorded in
  function drawVideos(r) {
    const sec = root.querySelector('.videos');
    const videos = r.videos || [];
    const state = JSON.stringify(videos);
    if (state === sec.dataset.state) return;
    sec.dataset.state = state;
    sec.textContent = '';
    if (!videos.length) return;
    sec.appendChild(el('h2', null, 'Flight video'));
    const t = table(['Time', 'Video', 'Size', '', '']);
    videos.forEach(v => {
      t.tBodies[0].appendChild(row([
        fmtTime(v.start) + ' to ' + fmtTime(v.end),
        v.thermal ? 'Thermal (raw)' : 'RGB, stream ' + v.stream,
        fmtSize(v.size),
        v.view ? link('View', v.view) : '',
        link('Download', v.file)]));
    });
    sec.appendChild(t);
  }

  function draw(r) {
    document.title = r.title;
    root.querySelector('h1').textContent = r.title;
    const status = root.querySelector('.status');
    status.textContent = '';
    status.appendChild(el('span', 'badge ' + r.status,
      r.status === 'live' ? 'Flight in progress' : 'Flight complete'));
    let text = ' Started ' + fmtDate(r.start) + '.';
    if (r.last_t) text += ' Last data ' + fmtTime(r.last_t) + '.';
    status.appendChild(document.createTextNode(text));
    drawMap(r);
    drawFindings(r);
    drawOrbits(r);
    drawVideos(r);
    root.querySelector('.foot').textContent =
      'Positions are estimates from aircraft telemetry. Times are in your local time zone.';
  }

  async function load() {
    try {
      const resp = await fetch(url, {cache: 'no-store', credentials: 'same-origin'});
      if (resp.ok) {
        const r = await resp.json();
        if (!last || r.generated !== last.generated) {
          last = r;
          draw(r);
          document.dispatchEvent(new CustomEvent('flightreport', {detail: r}));
        }
      }
    } catch (e) {
      // keep what is shown and try again
    }
    if (!last || last.active) setTimeout(load, POLL_MS);
  }

  buildPage();
  load();
})();
