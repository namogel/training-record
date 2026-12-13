/* Heatmap: every route on one map, red where they pile up, blue where only one went.
 *
 * Loads every stored route once (encoded polylines), then filters by sport
 * and date in the browser. Routes not yet fetched from Polar are fetched a few
 * days at a time in the background, and drawn as they arrive.
 */
(function () {
  'use strict';

  const pad = (n) => String(n).padStart(2, '0');
  const isoDay = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  /* ---------- routes ---------- */

  /* Google's encoded polyline, precision 5, into Web Mercator coordinates
   * normalised to [0, 1] (what Leaflet projects at zoom 0, over 256), so each
   * redraw only scales them. */
  function decodeLine(str) {
    const out = [];
    let i = 0, lat = 0, lon = 0;
    while (i < str.length) {
      for (const which of [0, 1]) {
        let shift = 0, result = 0, byte;
        do {
          byte = str.charCodeAt(i++) - 63;
          result |= (byte & 0x1f) << shift;
          shift += 5;
        } while (byte >= 0x20);
        const delta = result & 1 ? ~(result >> 1) : result >> 1;
        if (which === 0) lat += delta; else lon += delta;
      }
      const phi = (lat / 1e5) * Math.PI / 180;
      out.push((lon / 1e5 + 180) / 360, (1 - Math.log(Math.tan(phi) + 1 / Math.cos(phi)) / Math.PI) / 2);
    }
    return Float64Array.from(out);
  }

  function prepare(route) {
    const lines = route.lines.map(decodeLine).filter((l) => l.length >= 4);
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const line of lines) {
      for (let i = 0; i < line.length; i += 2) {
        if (line[i] < x0) x0 = line[i];
        if (line[i] > x1) x1 = line[i];
        if (line[i + 1] < y0) y0 = line[i + 1];
        if (line[i + 1] > y1) y1 = line[i + 1];
      }
    }
    return { id: route.id, sport: route.sport, date: route.date, year: +route.date.slice(0, 4), lines, box: [x0, y0, x1, y1] };
  }

  const unproject = (x, y) => L.latLng(
    Math.atan(Math.sinh(Math.PI * (1 - 2 * y))) * 180 / Math.PI,
    x * 360 - 180,
  );

  /* ---------- colours ---------- */
  // From one route (blue) to the most taken in view (red); same stops as .heat-ramp.
  const RAMP = [[0, '#1d4ed8'], [0.35, '#06b6d4'], [0.6, '#facc15'], [0.8, '#f97316'], [1, '#dc2626']];

  function rampTable() {
    const canvas = document.createElement('canvas');
    canvas.width = 256;
    canvas.height = 1;
    const ctx = canvas.getContext('2d');
    const gradient = ctx.createLinearGradient(0, 0, 256, 0);
    RAMP.forEach(([at, color]) => gradient.addColorStop(at, color));
    ctx.fillStyle = gradient;
    ctx.fillRect(0, 0, 256, 1);
    return ctx.getImageData(0, 0, 256, 1).data;
  }

  /* ---------- heat layer ---------- */

  /* A canvas over the map, redrawn after each move. Every route is stroked once
   * onto an offscreen canvas adding 1/255 of alpha per route ('lighter'), so a
   * pixel's alpha counts the routes through it: a route that goes out and back
   * on the same road is one stroke, and counts once. The counts then become
   * colours, on a log scale up to the busiest pixel in view. Alpha stops at
   * 255, so every BATCH routes the counts are read off into a wider array and
   * the canvas cleared. */
  const BATCH = 250;

  const HeatLayer = L.Layer.extend({
    initialize(onDraw) {
      this._routes = [];
      this._onDraw = onDraw;
      this._ramp = rampTable();
    },
    setRoutes(routes) {
      this._routes = routes;
      if (this._map) this._redraw();
    },
    onAdd(map) {
      this._canvas = L.DomUtil.create('canvas', 'heat-canvas leaflet-zoom-hide');
      this._counts = document.createElement('canvas');
      map.getPanes().overlayPane.append(this._canvas);
      map.on('moveend resize', this._redraw, this);
      this._redraw();
    },
    onRemove(map) {
      map.off('moveend resize', this._redraw, this);
      this._canvas.remove();
    },
    _redraw() {
      const map = this._map, size = map.getSize();
      const dpr = window.devicePixelRatio || 1;
      const w = Math.round(size.x * dpr), h = Math.round(size.y * dpr);
      const topLeft = map.containerPointToLayerPoint([0, 0]);
      L.DomUtil.setPosition(this._canvas, topLeft);
      for (const c of [this._canvas, this._counts]) {
        c.width = w;
        c.height = h;
      }
      this._canvas.style.width = `${size.x}px`;
      this._canvas.style.height = `${size.y}px`;

      // Canvas pixel of a normalised point: scale, minus the canvas's corner.
      const zoom = map.getZoom();
      const scale = 256 * 2 ** zoom * dpr;
      const origin = map.getPixelOrigin().add(topLeft).multiplyBy(dpr);
      const view = [origin.x / scale, origin.y / scale, (origin.x + w) / scale, (origin.y + h) / scale];

      const ctx = this._counts.getContext('2d', { willReadFrequently: true });
      ctx.globalCompositeOperation = 'lighter';
      ctx.strokeStyle = 'rgba(0, 0, 0, 0.004)'; // one alpha step: 1/255
      // Wider when zoomed out, or a whole region's routes shrink to a few dots.
      ctx.lineWidth = (zoom < 9 ? 3.5 : zoom < 14 ? 2.5 : 3) * dpr;
      ctx.lineJoin = 'round';
      ctx.lineCap = 'round';
      let drawn = 0, inBatch = 0;
      const total = new Uint32Array(w * h);
      const flush = () => {
        if (!inBatch) return;
        const alpha = ctx.getImageData(0, 0, w, h).data;
        for (let p = 0, i = 3; p < total.length; p++, i += 4) total[p] += alpha[i];
        ctx.clearRect(0, 0, w, h);
        inBatch = 0;
      };
      for (const route of this._routes) {
        const b = route.box;
        if (b[2] < view[0] || b[0] > view[2] || b[3] < view[1] || b[1] > view[3]) continue;
        drawn++;
        ctx.beginPath();
        for (const line of route.lines) {
          let px = line[0] * scale - origin.x, py = line[1] * scale - origin.y;
          ctx.moveTo(px, py);
          for (let i = 2; i < line.length; i += 2) {
            const x = line[i] * scale - origin.x, y = line[i + 1] * scale - origin.y;
            // Points under a pixel apart add nothing at this zoom.
            if (Math.abs(x - px) < 0.7 && Math.abs(y - py) < 0.7 && i < line.length - 2) continue;
            ctx.lineTo(x, y);
            px = x;
            py = y;
          }
        }
        ctx.stroke();
        if (++inBatch === BATCH) flush();
      }
      flush();

      const out = this._canvas.getContext('2d');
      let max = 0;
      if (drawn) {
        for (let p = 0; p < total.length; p++) if (total[p] > max) max = total[p];
        const image = out.createImageData(w, h);
        const px = image.data, ramp = this._ramp;
        const logMax = Math.log(Math.max(max, 2));
        for (let p = 0, i = 0; p < total.length; p++, i += 4) {
          const c = total[p];
          if (!c) continue;
          const at = max > 1 ? Math.round(Math.log(c) / logMax * 255) * 4 : 0;
          px[i] = ramp[at];
          px[i + 1] = ramp[at + 1];
          px[i + 2] = ramp[at + 2];
          px[i + 3] = 235;
        }
        out.putImageData(image, 0, 0);
      }
      this._onDraw?.({ drawn, max });
    },
  });

  /* ---------- map ---------- */
  // The same base maps as the explorer's, so a circuit looks the same on both.
  const MAPBOX_STYLES = {
    'Relief': 'outdoors-v11',
    'Plan': 'streets-v11',
    'Satellite': 'satellite-streets-v11',
  };

  function basemaps(token) {
    if (token) {
      return Object.fromEntries(Object.entries(MAPBOX_STYLES).map(([name, style]) => [name, L.tileLayer(
        `https://api.mapbox.com/styles/v1/mapbox/${style}/tiles/512/{z}/{x}/{y}{r}?access_token=${token}`,
        {
          tileSize: 512,
          zoomOffset: -1,
          maxZoom: 20,
          attribution: '&copy; <a href="https://www.mapbox.com/about/maps/" target="_blank">Mapbox</a>'
            + ' &copy; <a href="https://www.openstreetmap.org/copyright" target="_blank">OpenStreetMap</a>'
            + ' <strong><a href="https://apps.mapbox.com/feedback/" target="_blank">Améliorer cette carte</a></strong>',
        },
      )]));
    }
    const esri = 'https://server.arcgisonline.com/ArcGIS/rest/services/';
    return {
      'Clair': L.tileLayer(esri + 'Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}',
        { attribution: 'Fonds de carte &copy; Esri', maxZoom: 16 }),
      'Routes': L.tileLayer(esri + 'World_Street_Map/MapServer/tile/{z}/{y}/{x}',
        { attribution: 'Fonds de carte &copy; Esri', maxZoom: 19 }),
      'Relief': L.tileLayer('https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png',
        { attribution: '&copy; OpenTopoMap (CC-BY-SA)', maxZoom: 17 }),
      'Vélo': L.tileLayer('https://{s}.tile-cyclosm.openstreetmap.fr/cyclosm/{z}/{x}/{y}.png',
        { attribution: '&copy; CyclOSM, contributeurs OpenStreetMap', maxZoom: 19 }),
    };
  }

  /* Mapbox's terms want its wordmark on the map, not only in the attribution. */
  const MapboxLogo = L.Control.extend({
    options: { position: 'bottomright' },
    onAdd() {
      const link = L.DomUtil.create('a', 'mapbox-logo');
      link.href = 'https://www.mapbox.com/';
      link.target = '_blank';
      link.setAttribute('aria-label', 'Mapbox');
      return link;
    },
  });

  const FullscreenControl = L.Control.extend({
    options: { position: 'topleft' },
    onAdd(map) {
      const bar = L.DomUtil.create('div', 'leaflet-bar');
      const button = L.DomUtil.create('a', 'map-fullscreen', bar);
      button.href = '#';
      button.setAttribute('role', 'button');
      const svg = (cls, d) => `<svg class="${cls}" viewBox="0 0 16 16" fill="none" stroke="currentColor"`
        + ` stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="${d}"/></svg>`;
      button.innerHTML = svg('enter', 'M2 6V2h4M10 2h4v4M14 10v4h-4M6 14H2v-4')
        + svg('exit', 'M6 2v4H2M14 6h-4V2M10 14v-4h4M2 10h4v4');
      const label = () => {
        const text = document.fullscreenElement ? 'Quitter le plein écran' : 'Plein écran';
        button.title = text;
        button.setAttribute('aria-label', text);
      };
      label();
      L.DomEvent.disableClickPropagation(bar);
      L.DomEvent.on(button, 'click', (e) => {
        L.DomEvent.preventDefault(e);
        if (document.fullscreenElement) document.exitFullscreen();
        else map.getContainer().parentElement.requestFullscreen?.();
      });
      document.addEventListener('fullscreenchange', label);
      return bar;
    },
  });

  /* ---------- URL ---------- */
  function readUrl() {
    const q = new URLSearchParams(location.search);
    const day = (v) => (/^\d{4}-\d{2}-\d{2}$/.test(v || '') ? v : '');
    return {
      sports: (q.get('sports') || '').split(',').filter(Boolean),
      from: day(q.get('from')),
      to: day(q.get('to')),
    };
  }

  function writeUrl(f) {
    const q = new URLSearchParams();
    if (f.sports.length) q.set('sports', f.sports.join(','));
    if (f.from) q.set('from', f.from);
    if (f.to) q.set('to', f.to);
    const query = q.toString().replace(/%2C/g, ',');
    history.replaceState(null, '', query ? `?${query}` : location.pathname);
  }

  /* ---------- page ---------- */
  window.heatmap = function (urls) {
    // Outside Alpine's reactivity: thousands of typed arrays need no proxies.
    let routes = [];
    let map = null, layer = null;

    return {
      ready: false,
      error: '',
      today: isoDay(new Date()),
      labels: {},
      filters: readUrl(),
      loader: { message: '', failed: false, next: null },
      maxCount: 0,
      shown: 0,
      version: 0, // bumped when routes arrive, so the counts recompute

      async init() {
        map = L.map(this.$refs.map, { scrollWheelZoom: true, zoomSnap: 0.5 }).setView([46.6, 2.5], 6);
        this.$watch('filters', () => { writeUrl(this.filters); this.draw(); }, { deep: true });
        let data;
        try {
          const response = await fetch(urls.data, { headers: { Accept: 'application/json' } });
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          data = await response.json();
        } catch (exc) {
          this.error = `Impossible de charger les circuits (${exc.message}).`;
          return;
        }
        const layers = basemaps(data.mapbox_token);
        Object.values(layers)[0].addTo(map);
        L.control.layers(layers, null, { position: 'topright' }).addTo(map);
        if (data.mapbox_token) new MapboxLogo().addTo(map);
        new FullscreenControl().addTo(map);
        layer = new HeatLayer(({ drawn, max }) => { this.shown = drawn; this.maxCount = max; }).addTo(map);

        this.labels = data.sports;
        this.today = data.today;
        routes = data.routes.map(prepare);
        this.version++;
        this.ready = true;
        map.invalidateSize(); // the layout may have settled since L.map()
        this.draw();
        this.fit(true);
        if (data.missing) {
          this.loader.message = `${data.missing} circuits à récupérer depuis Polar…`;
          this.fetchMissing();
        }
      },

      /* Polar gives routes one day per request: a step does a few days, and the
       * page asks for the next until every day has been asked for. */
      async fetchMissing() {
        this.loader.failed = false;
        for (;;) {
          let result;
          try {
            const response = await fetch(urls.fetch, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
              body: JSON.stringify({ before: this.loader.next }),
            });
            result = await response.json().catch(() => ({}));
            if (!response.ok) throw new Error(result.message || `HTTP ${response.status}`);
          } catch (exc) {
            this.loader.failed = true;
            this.loader.message = `Récupération des circuits interrompue : ${exc.message}`;
            return;
          }
          if (result.routes.length) {
            routes = routes.concat(result.routes.map(prepare));
            this.version++;
            this.draw();
          }
          this.loader.next = result.next;
          if (!result.next) {
            this.loader.message = '';
            return;
          }
          this.loader.message = `Récupération des circuits depuis Polar… encore ${result.missing}`;
          await sleep(400); // gentle on Polar's rate limit, shared by every user
        }
      },

      inDates(r) {
        return (!this.filters.from || r.date >= this.filters.from) && (!this.filters.to || r.date <= this.filters.to);
      },

      filtered() {
        const sports = this.filters.sports;
        return routes.filter((r) => this.inDates(r) && (!sports.length || sports.includes(r.sport)));
      },

      draw() {
        if (layer) layer.setRoutes(this.filtered());
      },

      /* The routes around where most of them are: home, rather than the whole
       * world when a few were recorded on trips. Routes are binned by the
       * centre of their box into cells of about 50 km; the busiest cell and
       * the cells around it make the area. */
      busiestArea(shown) {
        const cells = 2 ** 9;
        const cell = (r) => [Math.floor((r.box[0] + r.box[2]) / 2 * cells), Math.floor((r.box[1] + r.box[3]) / 2 * cells)];
        const counts = new Map();
        let best = null, bestCount = 0;
        for (const r of shown) {
          const key = cell(r).join();
          const n = (counts.get(key) || 0) + 1;
          counts.set(key, n);
          if (n > bestCount) { best = cell(r); bestCount = n; }
        }
        return shown.filter((r) => {
          const [cx, cy] = cell(r);
          return Math.abs(cx - best[0]) <= 1 && Math.abs(cy - best[1]) <= 1;
        });
      },

      /* Fits the map to the routes shown, or with `busiest`, to the area most are in. */
      fit(busiest = false) {
        let shown = this.filtered();
        if (!shown.length) return;
        if (busiest) shown = this.busiestArea(shown);
        let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
        for (const { box } of shown) {
          x0 = Math.min(x0, box[0]); y0 = Math.min(y0, box[1]);
          x1 = Math.max(x1, box[2]); y1 = Math.max(y1, box[3]);
        }
        map.fitBounds(L.latLngBounds(unproject(x0, y1), unproject(x1, y0)), { padding: [30, 30] });
      },

      /* Sports with routes in the picked dates, most routes first; picked ones stay. */
      sportChips() {
        void this.version;
        const counts = new Map();
        for (const r of routes) if (this.inDates(r)) counts.set(r.sport, (counts.get(r.sport) || 0) + 1);
        for (const s of this.filters.sports) if (!counts.has(s)) counts.set(s, 0);
        return [...counts].sort((a, b) => b[1] - a[1])
          .map(([code, count]) => ({ code, count, label: this.labels[code] || code }));
      },

      totalCount() {
        void this.version;
        return routes.filter((r) => this.inDates(r)).length;
      },

      toggleSport(code) {
        const at = this.filters.sports.indexOf(code);
        if (at >= 0) this.filters.sports.splice(at, 1);
        else this.filters.sports.push(code);
      },

      years() {
        void this.version;
        const years = new Set(routes.map((r) => r.year));
        return [...years].sort((a, b) => b - a);
      },

      isYear(y) {
        return this.filters.from === `${y}-01-01` && this.filters.to === `${y}-12-31`;
      },

      pickYear(y) {
        if (this.isYear(y)) this.clearDates();
        else Object.assign(this.filters, { from: `${y}-01-01`, to: `${y}-12-31` });
      },

      clearDates() {
        Object.assign(this.filters, { from: '', to: '' });
      },

      shownLabel() {
        void this.version;
        const total = this.filtered().length;
        if (!total) return 'Aucun circuit ne correspond à ces filtres.';
        const plural = (n) => (n > 1 ? 's' : '');
        return this.shown === total
          ? `${total} circuit${plural(total)}`
          : `${this.shown} circuit${plural(this.shown)} dans la vue, sur ${total}`;
      },
    };
  };
}());
