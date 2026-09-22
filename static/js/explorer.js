/* Session explorer: loads every session once, then filters in the browser.
 *
 * Alpine drives the filters, the sport cards and the table. The calendar, the
 * volume chart and the Leaflet map are drawn imperatively after each change.
 */
(function () {
  'use strict';

  /* ---------- formatting ---------- */
  const pad = (n) => String(n).padStart(2, '0');

  function hms(seconds) {
    if (seconds == null) return '—';
    seconds = Math.floor(seconds);
    const h = Math.floor(seconds / 3600), m = Math.floor(seconds % 3600 / 60), s = seconds % 60;
    return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
  }
  const km = (metres) => (metres ? (metres / 1000).toFixed(2) : '—');
  const metres = (value) => (value ? value.toFixed(0) : '—');
  const speed = (kmh) => (kmh ? kmh.toFixed(1) : '—');
  function pace(kmh) {
    if (!kmh || kmh <= 0) return '—';
    const seconds = Math.round(3600 / kmh);
    return `${Math.floor(seconds / 60)}:${pad(seconds % 60)}`;
  }

  function formatSlider(value, unit, mode) {
    if (mode === 'duration') {
      const h = Math.floor(value / 60), m = value % 60;
      return h ? `${h}h${pad(m)}` : `${m} min`;
    }
    return `${value} ${unit}`;
  }

  /* ---------- dates ---------- */
  // Local getters on purpose: toISOString() converts to UTC and can shift the day.
  const isoDay = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  const mondayOf = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate() - (d.getDay() + 6) % 7);
  function parseDay(value) {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(value || '')) return null;
    const [y, m, d] = value.split('-').map(Number);
    return new Date(y, m - 1, d);
  }

  /* ---------- filters ---------- */
  // Slider fields: URL prefix, sliders' step, how a value compares with a row.
  const RANGES = {
    duration: { step: 5, unit: 'min', mode: 'duration', value: (s) => s.duration, scale: 60 },
    distance: { step: 1, unit: 'km', value: (s) => s.distance, scale: 1000 },
    ascent: { step: 25, unit: 'm', value: (s) => s.ascent, scale: 1 },
  };

  // Column header keys, kept from the server version so old URLs still sort.
  const SORT_KEYS = {
    date: (s) => s.ts,
    sport: (s) => s.label,
    duree: (s) => s.duration,
    distance: (s) => s.distance,
    vitesse: (s) => s.speed,
    denivele: (s) => s.ascent,
    calories: (s) => s.calories,
    ville: (s) => s.city,
    departement: (s) => s.departement,
  };

  const COLUMNS = [
    { key: 'date', label: 'Date' },
    { label: 'Heure' },
    { key: 'sport', label: 'Sport' },
    { key: 'duree', label: 'Durée', numeric: true },
    { key: 'distance', label: 'Distance', numeric: true },
    { key: 'vitesse', label: 'Vitesse / Allure', numeric: true },
    { key: 'denivele', label: 'Dénivelé', numeric: true },
    { key: 'calories', label: 'Calories', numeric: true },
    { key: 'ville', label: 'Ville' },
    { key: 'departement', label: 'Département' },
  ];

  const collator = new Intl.Collator('fr');

  /* Postgres order: NULLs last going up, first going down. */
  function sortRows(rows, order) {
    const desc = order.startsWith('-');
    const key = SORT_KEYS[desc ? order.slice(1) : order];
    if (!key) return rows;
    return rows.slice().sort(function (a, b) {
      const x = key(a), y = key(b);
      let c;
      if (x == null || y == null) c = (x == null) - (y == null);
      else c = typeof x === 'string' ? collator.compare(x, y) : x - y;
      return desc ? -c : c;
    });
  }

  function parseBbox(value) {
    const parts = (value || '').split(',').map(Number);
    return parts.length === 4 && parts.every(Number.isFinite) ? parts : null;
  }

  /* The filters as predicates, grouped so each facet can leave one group out.
   *
   * Same rules as the former server-side filters: a range slider at zero does
   * not filter at all, and a maximum keeps rows with nothing recorded (pool
   * swims, indoor rides) rather than hiding them.
   */
  function compile(f) {
    let from = '', to = '';
    if (/^\d{4}-\d{2}$/.test(f.month)) {
      from = `${f.month}-01`;
      to = `${f.month}-31`;
    } else if (parseDay(f.week)) {
      const monday = mondayOf(parseDay(f.week));
      from = isoDay(monday);
      to = isoDay(new Date(monday.getFullYear(), monday.getMonth(), monday.getDate() + 6));
    }

    const sports = new Set(f.sports);
    const ranges = Object.entries(RANGES).map(([name, spec]) => ({
      value: spec.value,
      min: f[name].min > 0 ? f[name].min * spec.scale : null,
      max: f[name].max > 0 ? f[name].max * spec.scale : null,
    }));
    const box = parseBbox(f.bbox);

    return {
      hasBbox: !!box,
      year: (s) => s.year === f.year,
      period: (s) => !from || (s.date >= from && s.date <= to),
      sport: (s) => !sports.size || sports.has(s.sport),
      ranges: (s) => ranges.every(function (r) {
        const v = r.value(s);
        if (r.min !== null && (v == null || v < r.min)) return false;
        return r.max === null || v == null || v <= r.max;
      }),
      bbox(s) {
        if (!box) return true;
        if (s.lat == null) return false;
        const [south, west, north, east] = box;
        if (s.lat < south || s.lat > north) return false;
        // A viewport straddling the antimeridian has west > east.
        return west <= east ? s.lon >= west && s.lon <= east : s.lon >= west || s.lon <= east;
      },
    };
  }

  function sum(rows, field) {
    let total = null;
    for (const s of rows) if (s[field] != null) total += s[field];
    return total;
  }

  function totalsOf(rows) {
    return {
      count: rows.length,
      distance: sum(rows, 'distance'),
      ascent: sum(rows, 'ascent'),
      duration: rows.length ? sum(rows, 'duration') : null,
    };
  }

  /* Stats cards, which double as the sport filter.
   *
   * A selected sport keeps its card even at zero sessions, otherwise it could
   * not be unticked once other filters had emptied it. Each card wears its
   * sport's colour in the volume chart.
   */
  function sportCards(rows, selected, labels, series) {
    const groups = new Map();
    for (const s of rows) {
      if (!groups.has(s.sport)) groups.set(s.sport, []);
      groups.get(s.sport).push(s);
    }
    for (const sport of selected) if (!groups.has(sport)) groups.set(sport, []);
    return [...groups]
      .map(([sport, group]) => ({
        sport,
        label: labels[sport],
        color: series.get(sport).color,
        selected: selected.includes(sport),
        ...totalsOf(group),
      }))
      .sort((a, b) => b.count - a.count || collator.compare(a.label, b.label));
  }

  /* One marker per city, sized by how many sessions started there. */
  function mapPoints(rows, places) {
    const byPlace = new Map();
    for (const s of rows) {
      if (s.place == null) continue;
      const point = byPlace.get(s.place) || { id: s.place, ...places[s.place], count: 0, metres: 0 };
      point.count += 1;
      point.metres += s.distance || 0;
      byPlace.set(s.place, point);
    }
    return [...byPlace.values()]
      .map((p) => ({ ...p, km: Math.round(p.metres / 100) / 10 }))
      .sort((a, b) => b.count - a.count);
  }

  /* ---------- calendar ---------- */
  const MONTHS = ['Janvier', 'Février', 'Mars', 'Avril', 'Mai', 'Juin', 'Juillet',
                  'Août', 'Septembre', 'Octobre', 'Novembre', 'Décembre'];
  const WEEKDAYS = ['L', 'M', 'M', 'J', 'V', 'S', 'D'];
  const MAX_MARKS = 3;

  function node(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined) el.textContent = text;
    return el;
  }

  /* Sport icons: the SVG sprite is inlined once so every <use> is a local
   * reference. Returns the sports it has a glyph for; the others get a dot. */
  async function loadIcons(url) {
    try {
      const response = await fetch(url);
      if (!response.ok) return new Set();
      const holder = node('div');
      holder.setAttribute('aria-hidden', 'true');
      holder.style.cssText = 'position:absolute;width:0;height:0;overflow:hidden';
      holder.innerHTML = await response.text(); // our own static file
      document.body.append(holder);
      return new Set([...holder.querySelectorAll('symbol')].map((s) => s.id.replace(/^sport-/, '')));
    } catch {
      return new Set(); // the calendar still works with dots
    }
  }

  function sportMark(session, icons) {
    if (!icons.has(session.sport)) {
      const dot = node('i', 'cal-dot');
      dot.style.background = session.color;
      return dot;
    }
    const icon = svg('svg', { class: 'cal-icon', 'aria-hidden': 'true' });
    icon.style.color = session.color;
    icon.append(svg('use', { href: `#sport-${session.sport}` }));
    return icon;
  }

  function buildCalendar(cal, data) {
    cal.replaceChildren();
    const head = node('div', 'cal-weekdays');
    WEEKDAYS.forEach((w) => head.append(node('span', '', w)));
    cal.append(head);

    // The current year stops at this month; there is nothing to show after today.
    const lastMonth = data.year === Number(data.today.slice(0, 4))
      ? Number(data.today.slice(5, 7)) - 1 : 11;

    // Each week is one row, filed under the month its Monday falls in; days
    // belonging to the neighbouring month stay in the row but are greyed out.
    // The week holding 1 January goes under January even if it starts in December.
    let block = null;
    let blockMonth = -1;
    for (let monday = mondayOf(new Date(data.year, 0, 1)); ;
         monday = new Date(monday.getFullYear(), monday.getMonth(), monday.getDate() + 7)) {
      const m = monday.getFullYear() < data.year ? 0
        : monday.getFullYear() > data.year ? 12 : monday.getMonth();
      if (m > lastMonth) break;

      if (m !== blockMonth) {
        blockMonth = m;
        block = node('div', 'cal-month');
        block.dataset.month = `${data.year}-${pad(m + 1)}`;
        const name = node('button', 'cal-month-name', MONTHS[m]);
        name.type = 'button';
        name.title = `Filtrer sur ${MONTHS[m].toLowerCase()} ${data.year}`;
        block.append(name);
        cal.append(block);
      }

      const row = node('div', 'cal-week');
      row.dataset.week = isoDay(monday);
      row.tabIndex = 0;
      row.setAttribute('role', 'button');
      row.title = `Semaine du ${monday.toLocaleDateString('fr-FR')}`;
      for (let i = 0; i < 7; i++) {
        const date = new Date(monday.getFullYear(), monday.getMonth(), monday.getDate() + i);
        const iso = isoDay(date);
        const cell = node('span', 'cal-day');
        cell.dataset.date = iso;
        cell.append(node('span', 'cal-num', date.getDate()));
        if (date.getFullYear() !== data.year || date.getMonth() !== m) cell.classList.add('cal-out');
        const sessions = data.days[iso] || [];
        if (sessions.length) {
          cell.classList.add('has');
          const marks = node('span', 'cal-marks');
          sessions.slice(0, MAX_MARKS).forEach((s) => marks.append(sportMark(s, data.icons)));
          if (sessions.length > MAX_MARKS) marks.append(node('span', 'cal-more', `+${sessions.length - MAX_MARKS}`));
          cell.append(marks);
          cell.title = `${sessions.length} séance${sessions.length > 1 ? 's' : ''} : `
            + sessions.map((s) => s.label).join(', ');
        }
        if (iso === data.today) cell.classList.add('today');
        row.append(cell);
      }
      block.append(row);
    }
  }

  function paintSelection(cal, month, week) {
    cal.querySelectorAll('.selected, .in-month').forEach((n) => n.classList.remove('selected', 'in-month'));
    if (month) {
      cal.querySelector(`.cal-month[data-month="${month}"]`)?.classList.add('selected');
      // Day by day: a month's first days can sit in the previous month's block.
      cal.querySelectorAll(`.cal-day[data-date^="${month}-"]`)
        .forEach((n) => n.classList.add('in-month'));
    } else if (week) {
      cal.querySelectorAll(`.cal-week[data-week="${week}"]`)
        .forEach((n) => n.classList.add('selected'));
    }
  }

  function scrollCalendarToDefault(cal) {
    const target = cal.querySelector('.cal-week.selected, .cal-month.selected');
    if (target) {
      const delta = target.getBoundingClientRect().top - cal.getBoundingClientRect().top;
      cal.scrollTop += delta - cal.clientHeight / 3;
    } else {
      cal.scrollTop = cal.scrollHeight; // latest month at the bottom
    }
  }

  /* ---------- volume chart ---------- */
  // Validated categorical order (colour-blind safe between neighbours). The
  // sports practised most get a colour; past the palette they share "Autres".
  const PALETTE = ['#2a78d6', '#eb6834', '#1baf7a', '#eda100', '#e87ba4', '#008300', '#4a3aa7', '#e34948'];
  const OTHER_COLOR = '#a3a29b';
  const MONTHS_SHORT = ['janv.', 'févr.', 'mars', 'avr.', 'mai', 'juin', 'juil.', 'août',
                        'sept.', 'oct.', 'nov.', 'déc.'];
  const DAYS_SHORT = ['lun.', 'mar.', 'mer.', 'jeu.', 'ven.', 'sam.', 'dim.'];
  const CHART_HEIGHT = 190;

  /* One series per sport, coloured from the whole history so a sport keeps
   * its colour whatever the filters. */
  function sportSeries(rows, labels) {
    const counts = new Map();
    for (const s of rows) counts.set(s.sport, (counts.get(s.sport) || 0) + 1);
    const ranked = [...counts]
      .sort((a, b) => b[1] - a[1] || collator.compare(labels[a[0]] || '', labels[b[0]] || ''))
      .map(([sport]) => sport);
    const coloured = ranked.length <= PALETTE.length ? ranked.length : PALETTE.length - 1;
    const other = { key: '', label: 'Autres', color: OTHER_COLOR, order: coloured };
    return new Map(ranked.map((sport, i) => [sport, i < coloured
      ? { key: sport, label: labels[sport] || sport, color: PALETTE[i], order: i }
      : other]));
  }

  /* The x axis: months of the year, weeks of the month or days of the week. */
  function chartBuckets(f, today) {
    const buckets = [];
    const add = (key, label, title) => buckets.push({ key, label, title, values: new Map(), total: 0 });
    if (f.week) {
      const monday = mondayOf(parseDay(f.week));
      for (let i = 0; i < 7; i++) {
        const d = new Date(monday.getFullYear(), monday.getMonth(), monday.getDate() + i);
        add(isoDay(d), `${DAYS_SHORT[i]} ${d.getDate()}`,
          d.toLocaleDateString('fr-FR', { weekday: 'long', day: 'numeric', month: 'long' }));
      }
    } else if (f.month) {
      const [y, m] = f.month.split('-').map(Number);
      const last = new Date(y, m, 0);
      for (let d = mondayOf(new Date(y, m - 1, 1)); d <= last;
           d = new Date(d.getFullYear(), d.getMonth(), d.getDate() + 7)) {
        add(isoDay(d), `${d.getDate()} ${MONTHS_SHORT[d.getMonth()]}`,
          `Semaine du ${d.toLocaleDateString('fr-FR')}`);
      }
    } else {
      // Like the calendar, the current year stops at this month.
      const lastMonth = f.year === Number(today.slice(0, 4)) ? Number(today.slice(5, 7)) - 1 : 11;
      for (let m = 0; m <= lastMonth; m++) {
        add(`${f.year}-${pad(m + 1)}`, MONTHS_SHORT[m], `${MONTHS[m]} ${f.year}`);
      }
    }
    return buckets;
  }

  /* Distances when every sport shown records them, durations otherwise, so
   * the stack never adds kilometres to hours. */
  function volumeChart(rows, f, today, series) {
    const buckets = chartBuckets(f, today);
    const index = new Map(buckets.map((b, i) => [b.key, i]));
    const keyOf = f.week ? (s) => s.date
      : f.month ? (s) => isoDay(mondayOf(parseDay(s.date)))
      : (s) => s.date.slice(0, 7);
    const withDistance = new Set(rows.filter((s) => s.distance).map((s) => s.sport));
    const km = rows.every((s) => withDistance.has(s.sport));

    const used = new Map(), others = new Set();
    for (const s of rows) {
      const bucket = buckets[index.get(keyOf(s))];
      if (!bucket) continue;
      const serie = series.get(s.sport);
      const value = km ? (s.distance || 0) / 1000 : s.duration / 3600;
      used.set(serie.key, serie);
      if (!serie.key) others.add(s.label);
      bucket.values.set(serie.key, (bucket.values.get(serie.key) || 0) + value);
      bucket.total += value;
    }

    const step = f.week ? 'jour' : f.month ? 'semaine' : 'mois';
    return {
      title: km ? `Distance par ${step} (km)` : `Durée par ${step} (h)`,
      format: km ? (v) => `${v.toFixed(1)} km` : (v) => formatSlider(Math.round(v * 60), '', 'duration'),
      tick: km ? (v) => v.toLocaleString('fr-FR') : (v) => `${v.toLocaleString('fr-FR')} h`,
      buckets,
      series: [...used.values()]
        .sort((a, b) => a.order - b.order)
        .map((s) => (s.key ? s : { ...s, title: [...others].sort(collator.compare).join(', ') })),
    };
  }

  /* Four or five round ticks covering max. */
  function niceScale(max) {
    if (!(max > 0)) return { top: 1, step: 1 };
    const rough = max / 4;
    const magnitude = 10 ** Math.floor(Math.log10(rough));
    const step = [1, 2, 5, 10].map((m) => m * magnitude).find((s) => s >= rough);
    return { top: Math.ceil(max / step) * step, step };
  }

  function svg(tag, attrs) {
    const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const name in attrs) el.setAttribute(name, attrs[name]);
    return el;
  }

  // A column with rounded top corners and a square foot.
  function columnPath(x, y, w, h, r) {
    r = Math.min(r, w / 2, h);
    return `M${x},${y + h}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}`
      + `Q${x + w},${y} ${x + w},${y + r}V${y + h}Z`;
  }

  function chartTooltip(bucket, chart) {
    const tip = node('div', 'chart-tip');
    tip.append(node('strong', '', bucket.title));
    // Top of the stack first, as it reads on screen.
    for (const s of chart.series.slice().reverse()) {
      const value = bucket.values.get(s.key);
      if (!value) continue;
      const row = node('div', 'chart-tip-row');
      const swatch = node('i');
      swatch.style.background = s.color;
      row.append(swatch, node('span', '', s.label), node('b', '', chart.format(value)));
      tip.append(row);
    }
    const total = node('div', 'chart-tip-row chart-tip-total');
    total.append(node('span', '', 'Total'), node('b', '', chart.format(bucket.total)));
    tip.append(total);
    return tip;
  }

  function drawVolumeChart(el, chart) {
    el.replaceChildren();
    const width = el.clientWidth;
    if (!width || !chart) return; // hidden: redrawn by the resize observer once shown

    const height = CHART_HEIGHT;
    const m = { top: 8, bottom: 22, left: 48 };
    const plotW = width - m.left, plotH = height - m.top - m.bottom;
    const { top, step } = niceScale(Math.max(...chart.buckets.map((b) => b.total)));
    const y = (v) => m.top + plotH - (v / top) * plotH;

    const root = svg('svg', { width, height, role: 'img', 'aria-label': chart.title });
    const highlight = svg('rect', { class: 'chart-hover', y: m.top, height: plotH, width: 0 });
    root.append(highlight);

    for (let i = 0; i * step <= top; i++) {
      const value = Number((i * step).toPrecision(6));
      const ty = Math.round(y(value)) + 0.5;
      root.append(svg('line', { class: i ? 'chart-grid' : 'chart-base', x1: m.left, x2: width, y1: ty, y2: ty }));
      const label = svg('text', { class: 'chart-tick', x: m.left - 6, y: ty + 4, 'text-anchor': 'end' });
      label.textContent = chart.tick(value);
      root.append(label);
    }

    const band = plotW / chart.buckets.length;
    const barW = Math.min(24, band * 0.6);
    const labelEvery = Math.ceil(44 / band); // thin the labels rather than overlap them
    chart.buckets.forEach(function (b, i) {
      const x = m.left + i * band + (band - barW) / 2;
      const stack = chart.series.filter((s) => b.values.get(s.key) > 0);
      let base = 0;
      stack.forEach(function (s, j) {
        const value = b.values.get(s.key);
        const bottom = y(base), end = y(base + value);
        base += value;
        // A 2px gap in the surface colour between segments, not a stroke.
        const h = Math.max(bottom - end - (j ? 2 : 0), 1);
        const mark = j === stack.length - 1
          ? svg('path', { d: columnPath(x, end, barW, h, 4) })
          : svg('rect', { x, y: end, width: barW, height: h });
        mark.setAttribute('fill', s.color);
        root.append(mark);
      });
      if (i % labelEvery === 0) {
        const label = svg('text', { class: 'chart-tick', x: m.left + (i + 0.5) * band, y: height - 6,
          'text-anchor': 'middle' });
        label.textContent = b.label;
        root.append(label);
      }
    });

    // Hit areas last, above the bars: the whole column band answers the hover.
    let tip = null;
    chart.buckets.forEach(function (b, i) {
      const x = m.left + i * band;
      const hit = svg('rect', { class: 'chart-hit', x, y: m.top, width: band, height: plotH });
      hit.addEventListener('mouseenter', function () {
        highlight.setAttribute('x', x);
        highlight.setAttribute('width', band);
        tip?.remove();
        if (!b.total) { tip = null; return; }
        tip = chartTooltip(b, chart);
        el.append(tip);
        const left = Math.min(Math.max(x + band / 2 - tip.offsetWidth / 2, 0), width - tip.offsetWidth);
        tip.style.left = `${left}px`;
        tip.style.bottom = `${height - m.top + 4}px`;
      });
      root.append(hit);
    });
    root.addEventListener('mouseleave', function () {
      highlight.setAttribute('width', 0);
      tip?.remove();
      tip = null;
    });
    el.append(root);
  }

  /* ---------- map ---------- */
  function createMap(el) {
    const map = L.map(el, { scrollWheelZoom: true }).setView([46.6, 2.5], 5);

    // Not tile.openstreetmap.org: it answers blocked clients with a valid 200 PNG
    // reading "access blocked", so Leaflet never fires tileerror and an automatic
    // fallback cannot detect it. These are keyless providers; the layer switcher
    // in the map corner lets you move on if one starts refusing traffic.
    const esri = 'https://server.arcgisonline.com/ArcGIS/rest/services/';
    const basemaps = {
      'Clair': L.tileLayer(esri + 'Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}',
        { attribution: 'Fonds de carte &copy; Esri', maxZoom: 16 }),
      'Routes': L.tileLayer(esri + 'World_Street_Map/MapServer/tile/{z}/{y}/{x}',
        { attribution: 'Fonds de carte &copy; Esri', maxZoom: 19 }),
      'Relief': L.tileLayer('https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png',
        { attribution: '&copy; OpenTopoMap (CC-BY-SA)', maxZoom: 17 }),
      'Vélo': L.tileLayer('https://{s}.tile-cyclosm.openstreetmap.fr/cyclosm/{z}/{x}/{y}.png',
        { attribution: '&copy; CyclOSM, contributeurs OpenStreetMap', maxZoom: 19 }),
    };
    basemaps['Clair'].addTo(map);
    L.control.layers(basemaps, null, { position: 'topright' }).addTo(map);
    return map;
  }

  /* Scroll the list to the sessions recorded at a given place, and mark them. */
  function focusPlace(id) {
    const wrap = document.querySelector('.table-wrap');
    if (!wrap) return;
    wrap.querySelectorAll('tr.active').forEach((r) => r.classList.remove('active'));
    const rows = wrap.querySelectorAll(`tr[data-place="${id}"]`);
    if (!rows.length) return;
    rows.forEach((r) => r.classList.add('active'));
    // Measure against the scroll container so this works wherever it sits.
    const delta = rows[0].getBoundingClientRect().top - wrap.getBoundingClientRect().top;
    wrap.scrollTo({ top: wrap.scrollTop + delta - wrap.clientHeight / 3, behavior: 'smooth' });
  }

  /* ---------- rows ---------- */
  function prepare(row, places, labels) {
    const place = places[row.place];
    const [y, m, d] = row.date.split('-');
    return Object.freeze({
      ...row,
      year: Number(y),
      label: labels[row.sport],
      city: place ? place.city : null,
      departement: place ? place.departement : null,
      show: {
        date: `${d}/${m}/${y}`,
        duration: hms(row.duration),
        distance: km(row.distance),
        speed: row.pace ? pace(row.speed) : speed(row.speed),
        speedUnit: row.pace ? 'min/km' : 'km/h',
        ascent: metres(row.ascent),
        calories: row.calories || '—',
        city: (place && place.city) || '—',
        departement: (place && place.departement) || '—',
      },
    });
  }

  function emptyTotals() {
    return { count: 0, distance: null, ascent: null, duration: null };
  }

  document.addEventListener('alpine:init', function () {
    Alpine.data('explorer', function (dataUrl, iconsUrl) {
      // Deliberately outside Alpine's reactive state: wrapping ~1000 rows or
      // Leaflet's objects in proxies would only slow them down (or break them).
      // Rows are also frozen, which keeps Alpine from proxying them later.
      let all = [];
      let places = {};
      let labels = {};
      let map = null;
      let markers = null;
      let suppressMove = false;
      let calendarYear = null;
      let series = new Map();
      let chart = null;
      let icons = new Set();

      return {
        ready: false,
        error: '',
        today: isoDay(new Date()),
        years: [],
        bounds: { duration: 0, distance: 0, ascent: 0 },
        columns: COLUMNS,
        sliders: [
          { name: 'duration', label: 'Durée' },
          { name: 'distance', label: 'Distance' },
          { name: 'ascent', label: 'Dénivelé D+' },
        ],
        km, metres, hms,
        filters: null,
        results: {
          sessions: [], cards: [], totals: emptyTotals(), hiddenWithoutGps: 0, points: [],
          chart: { title: '', series: [] },
        },

        async init() {
          // Synchronous part: runs before Alpine renders the children.
          this.filters = this.defaults();

          const iconsLoaded = loadIcons(iconsUrl);
          try {
            const response = await fetch(dataUrl);
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            const data = await response.json();
            places = data.places;
            labels = data.sports;
            all = data.sessions.map((row) => prepare(row, places, labels));
            this.bounds = data.bounds;
            this.today = data.today;
            this.years = [...new Set(all.map((s) => s.year))].sort((a, b) => b - a);
            series = sportSeries(all, labels);
            icons = await iconsLoaded;
          } catch (err) {
            this.error = `Impossible de charger les séances (${err.message}).`;
            return;
          }

          // Past the await, so the children (and $refs) exist.
          map = createMap(this.$refs.map);
          markers = L.layerGroup().addTo(map);
          map.on('moveend', () => {
            if (!suppressMove) this.filters.bbox = this.viewport();
          });
          // Also covers the chart appearing, since it is hidden while empty.
          new ResizeObserver(() => drawVolumeChart(this.$refs.chart, chart)).observe(this.$refs.chart);

          this.filters = this.fromUrl();
          this.ready = true;
          this.refresh();
          // A shared link with a map filter opens on that area.
          const box = parseBbox(this.filters.bbox);
          if (box) this.moveMap(() => map.fitBounds([[box[0], box[1]], [box[2], box[3]]]));

          // Deep: fires for any filter, including a single slider end.
          this.$watch('filters', () => this.refresh());
        },

        /* ---------- state ---------- */
        defaults() {
          const ranges = {};
          for (const name in RANGES) ranges[name] = { min: 0, max: this.bounds[name] };
          return {
            year: this.years[0] ?? Number(this.today.slice(0, 4)),
            month: '', week: '', sports: [], bbox: '', order: '',
            ...ranges,
          };
        },

        fromUrl() {
          const q = new URLSearchParams(location.search);
          const f = this.defaults();
          const year = Number(q.get('year'));
          if (this.years.includes(year)) f.year = year;
          if (/^\d{4}-\d{2}$/.test(q.get('month'))) f.month = q.get('month');
          else if (parseDay(q.get('week'))) f.week = q.get('week');
          f.sports = q.getAll('sport').filter((s) => s in labels);
          for (const name in RANGES) {
            const clamp = (v, fallback) => {
              const n = Number(v);
              return v !== null && Number.isFinite(n) ? Math.min(Math.max(n, 0), this.bounds[name]) : fallback;
            };
            f[name].min = clamp(q.get(`${name}_min`), 0);
            f[name].max = clamp(q.get(`${name}_max`), this.bounds[name]);
          }
          if (parseBbox(q.get('bbox'))) f.bbox = q.get('bbox');
          if ((q.get('order') || '').replace(/^-/, '') in SORT_KEYS) f.order = q.get('order');
          return f;
        },

        /* Mirror the filters in the address bar so a view can be bookmarked.
         * Replaced rather than pushed: dragging the map would otherwise bury
         * the previous page under dozens of history entries. */
        toUrl() {
          const f = this.filters;
          const q = new URLSearchParams({ year: f.year });
          if (f.month) q.set('month', f.month);
          if (f.week) q.set('week', f.week);
          f.sports.forEach((s) => q.append('sport', s));
          for (const name in RANGES) {
            if (f[name].min > 0) q.set(`${name}_min`, f[name].min);
            if (f[name].max !== this.bounds[name]) q.set(`${name}_max`, f[name].max);
          }
          if (f.bbox) q.set('bbox', f.bbox);
          if (f.order) q.set('order', f.order);
          history.replaceState(null, '', `${location.pathname}?${q}`);
        },

        refresh() {
          const c = compile(this.filters);
          const sessions = [], sportPool = [], calendarPool = [];
          let hiddenWithoutGps = 0;
          // Each facet ignores its own filter: the cards every sport, the
          // calendar the picked month/week, the GPS notice the map viewport.
          for (const s of all) {
            if (!c.year(s)) continue;
            const period = c.period(s), sport = c.sport(s), ranges = c.ranges(s), bbox = c.bbox(s);
            if (period && sport && ranges && bbox) sessions.push(s);
            if (period && ranges && bbox) sportPool.push(s);
            if (sport && ranges && bbox) calendarPool.push(s);
            if (c.hasBbox && period && sport && ranges && s.lat == null) hiddenWithoutGps++;
          }

          const points = mapPoints(sessions, places);
          chart = volumeChart(sessions, this.filters, this.today, series);
          this.results = {
            sessions: sortRows(sessions, this.filters.order),
            cards: sportCards(sportPool, this.filters.sports, labels, series),
            totals: totalsOf(sportPool),
            hiddenWithoutGps,
            points,
            chart: { title: chart.title, series: chart.series },
          };

          this.drawCalendar(calendarPool);
          drawVolumeChart(this.$refs.chart, chart);
          this.drawMarkers(points);
          // Only refit while the map is not itself a filter, so it never
          // fights the user for control of the viewport.
          if (!c.hasBbox) this.fitToPoints(points);
          this.toUrl();
        },

        reset() {
          this.filters = this.defaults();
        },

        /* ---------- sliders ---------- */
        slide(name, end, input) {
          const range = this.filters[name];
          let value = Number(input.value);
          // Keep the handles from crossing over each other.
          if (end === 'min') value = Math.min(value, range.max);
          else value = Math.max(value, range.min);
          input.value = value;
          range[end] = value;
        },

        sliderText(name) {
          const { min, max } = this.filters[name];
          const spec = RANGES[name];
          if (min === 0 && max === this.bounds[name]) return 'indifférent';
          return `${formatSlider(min, spec.unit, spec.mode)} – ${formatSlider(max, spec.unit, spec.mode)}`;
        },

        sliderFill(name) {
          const { min, max } = this.filters[name];
          const bound = this.bounds[name] || 1;
          return { '--from': `${(min / bound) * 100}%`, '--to': `${(max / bound) * 100}%` };
        },

        step: (name) => RANGES[name].step,

        /* ---------- sport cards ---------- */
        toggleSport(sport) {
          const sports = this.filters.sports;
          this.filters.sports = sports.includes(sport)
            ? sports.filter((s) => s !== sport)
            : [...sports, sport];
        },

        cardClass(card) {
          if (card.selected) return 'on';
          return this.filters.sports.length ? 'off' : '';
        },

        /* ---------- table ---------- */
        // Ascending, then descending, then back to the default order.
        cycleSort(key) {
          const current = this.filters.order;
          this.filters.order = current === key ? `-${key}` : current === `-${key}` ? '' : key;
        },

        sortState(key) {
          const order = this.filters.order;
          return order === key ? 'ascending' : order === `-${key}` ? 'descending' : 'none';
        },

        sortArrow(key) {
          return { ascending: '▲', descending: '▼', none: '' }[this.sortState(key)];
        },

        gpsNotice() {
          const n = this.results.hiddenWithoutGps;
          return n > 1
            ? `${n} séances sans GPS sont masquées tant que le filtre carte est actif.`
            : `${n} séance sans GPS est masquée tant que le filtre carte est actif.`;
        },

        /* ---------- calendar ---------- */
        periodLabel() {
          const { month, week, year } = this.filters;
          if (month) {
            const [y, m] = month.split('-').map(Number);
            return `${MONTHS[m - 1]} ${y}`;
          }
          if (week) return `Semaine du ${parseDay(week).toLocaleDateString('fr-FR')}`;
          return `Toute l'année ${year}`;
        },

        pickYear() {
          // A month or week from another year would match nothing.
          this.filters.month = this.filters.week = '';
        },

        pickPeriod(kind, value) {
          const other = kind === 'month' ? 'week' : 'month';
          this.filters[kind] = this.filters[kind] === value ? '' : value; // second click clears
          this.filters[other] = '';
        },

        calendarClick(e) {
          const name = e.target.closest('.cal-month-name');
          if (name) return this.pickPeriod('month', name.parentElement.dataset.month);
          const week = e.target.closest('.cal-week');
          if (week) this.pickPeriod('week', week.dataset.week);
        },

        calendarKey(e) {
          const week = e.target.closest('.cal-week');
          if (week && (e.key === 'Enter' || e.key === ' ')) {
            e.preventDefault();
            this.pickPeriod('week', week.dataset.week);
          }
        },

        drawCalendar(rows) {
          const cal = this.$refs.calendar;
          const days = {};
          // Rows arrive newest first; icons and tooltips read oldest first.
          for (let i = rows.length - 1; i >= 0; i--) {
            const s = rows[i];
            (days[s.date] ??= []).push({ sport: s.sport, label: s.label, color: series.get(s.sport).color });
          }
          const sameYear = this.filters.year === calendarYear;
          const scroll = cal.scrollTop;
          calendarYear = this.filters.year;
          buildCalendar(cal, { year: this.filters.year, today: this.today, days, icons });
          paintSelection(cal, this.filters.month, this.filters.week);
          if (sameYear) cal.scrollTop = scroll;
          else scrollCalendarToDefault(cal);
        },

        /* ---------- map ---------- */
        viewport() {
          const b = map.getBounds();
          return [b.getSouth(), b.getWest(), b.getNorth(), b.getEast()]
            .map((v) => v.toFixed(5)).join(',');
        },

        // Unanimated, Leaflet fires moveend synchronously inside the move, so
        // the flag covers exactly this move and not the user's next one.
        moveMap(move) {
          suppressMove = true;
          try { move(); } finally { suppressMove = false; }
        },

        fitToPoints(points) {
          if (!points.length) return;
          const bounds = L.latLngBounds(points.map((p) => [p.lat, p.lon])).pad(0.25);
          this.moveMap(() => map.fitBounds(bounds, { animate: false }));
        },

        drawMarkers(points) {
          markers.clearLayers();
          if (!points.length) return;
          const max = Math.max(...points.map((p) => p.count));
          points.forEach(function (p) {
            const popup = document.createElement('div');
            popup.append(node('strong', '', p.city), node('br'), p.departement, node('br'),
              `${p.count} séance${p.count > 1 ? 's' : ''} · ${p.km} km`);
            L.circleMarker([p.lat, p.lon], {
              radius: 7 + 13 * Math.sqrt(p.count / max),
              color: '#2f6fed', weight: 2, fillColor: '#2f6fed', fillOpacity: 0.35,
            })
              .bindPopup(popup)
              .on('click', () => focusPlace(p.id))
              .addTo(markers);
          });
        },

        resetMap() {
          this.filters.bbox = '';
        },
      };
    });
  });
})();
