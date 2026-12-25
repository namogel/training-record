/* Session explorer: loads every session once, then filters in the browser.
 *
 * Alpine drives the filters, the sport cards and the table. The calendar, the
 * volume chart and the Leaflet map are drawn imperatively after each change.
 */
(function () {
  'use strict';

  const MAX_RESULTS_BYTES = 10 * 1024 * 1024; // as in training/competitions.py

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
  // A slider's filter is { min, max } in the slider's unit, null for an end
  // left open, so it stays open when the sliders' extent changes.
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
  /* The picked year, month, week or day as a date range, or null. `until`
   * stretches a month, week or day to a later one of the same kind, picked on
   * the chart or the calendar. */
  function periodRange(f) {
    if (f.year) return { from: `${f.year}-01-01`, to: `${f.year}-12-31` };
    if (parseDay(f.day)) return { from: f.day, to: f.until || f.day };
    if (/^\d{4}-\d{2}$/.test(f.month)) return { from: `${f.month}-01`, to: `${f.until || f.month}-31` };
    if (!parseDay(f.week)) return null;
    const last = mondayOf(parseDay(f.until || f.week));
    return {
      from: isoDay(mondayOf(parseDay(f.week))),
      to: isoDay(new Date(last.getFullYear(), last.getMonth(), last.getDate() + 6)),
    };
  }

  /* `isCompetition` tells whether a row's session is flagged as one. */
  function compile(f, isCompetition) {
    const { from, to } = periodRange(f) || { from: '', to: '' };

    const sports = new Set(f.sports);
    const ranges = Object.entries(RANGES).map(([name, spec]) => ({
      value: spec.value,
      min: f[name].min != null ? f[name].min * spec.scale : null,
      max: f[name].max != null ? f[name].max * spec.scale : null,
    }));
    const box = parseBbox(f.bbox);

    return {
      hasBbox: !!box,
      competition: (s) => !f.competition || isCompetition(s),
      period: (s) => !from || (s.date >= from && s.date <= to),
      // A triathlon's leg comes up when filtering on its sport, unless the
      // whole triathlon does too, or it would count twice.
      sport: (s) => (s.parent
        ? sports.has(s.sport) && !sports.has(s.parent)
        : !sports.size || sports.has(s.sport)),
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

  const LEG_ORDER = ['SWIMMING', 'CYCLING', 'RUNNING'];

  /* Stats cards, which double as the sport filter.
   *
   * A selected sport keeps its card even at zero sessions, otherwise it could
   * not be unticked once other filters had emptied it. Each card wears its
   * sport's colour in the volume chart.
   *
   * Grouped sports share one card, with a part for each of them, even those
   * without sessions, so the card keeps its shape as the filters change.
   * A triathlon's card shows the totals of its legs by sport: only figures,
   * highlighted when their sport is picked, as it then counts them.
   */
  function sportCards(rows, selected, labels, series, groups) {
    const bySport = new Map();
    for (const s of rows) {
      if (!bySport.has(s.sport)) bySport.set(s.sport, []);
      bySport.get(s.sport).push(s);
    }
    for (const sport of selected) if (!bySport.has(sport)) bySport.set(sport, []);
    for (const s of rows) if (s.parent && !bySport.has(s.parent)) bySport.set(s.parent, []);

    // Picked through their sport, unless the whole triathlons are.
    const legCards = (parent) => LEG_ORDER
      .map((sport) => ({ sport, legs: rows.filter((s) => s.parent === parent && s.sport === sport) }))
      .filter(({ legs }) => legs.length)
      .map(({ sport, legs }) => ({
        key: sport,
        label: labels[sport],
        color: series.get(sport).color,
        state: selected.includes(parent) || !selected.length ? '' : selected.includes(sport) ? 'on' : 'off',
        ...totalsOf(legs),
      }));

    const byCount = (a, b) => b.count - a.count || collator.compare(a.label, b.label);
    const card = (sport) => ({
      key: sport,
      sports: [sport],
      label: labels[sport],
      colors: [series.get(sport).color],
      selected: selected.includes(sport),
      parts: [],
      legs: legCards(sport),
      fromLegs: (bySport.get(sport) || []).filter((s) => s.parent).length,
      ...totalsOf(bySport.get(sport) || []),
    });
    const cards = [];
    for (const group of groups) {
      if (!group.some((sport) => bySport.has(sport))) continue;
      const parts = group.map(card).sort(byCount);
      cards.push({
        key: group.join('+'),
        sports: group,
        label: parts.map((p) => p.label).join(' + '),
        colors: [...new Set(parts.flatMap((p) => p.colors))],
        selected: parts.every((p) => p.selected),
        parts,
        legs: [],
        fromLegs: parts.reduce((n, p) => n + p.fromLegs, 0),
        ...totalsOf(group.flatMap((sport) => bySport.get(sport) || [])),
      });
    }
    const grouped = new Set(groups.flat());
    for (const sport of bySport.keys()) if (!grouped.has(sport)) cards.push(card(sport));
    return cards.sort(byCount);
  }

  /* One marker per city, sized by how many sessions started there. Places are
   * geocoding cache cells (~110 m), so a city usually spans many of them: the
   * marker sits at the sessions' average start, and remembers every place id
   * so a click can highlight all of the city's rows. */
  function mapPoints(rows, places) {
    const byCity = new Map();
    for (const s of rows) {
      if (s.place == null) continue;
      const place = places[s.place];
      const key = place.city ? `${place.city}|${place.departement}` : `#${s.place}`;
      const point = byCity.get(key) ||
        { city: place.city, departement: place.departement, ids: new Set(), count: 0, metres: 0, latSum: 0, lonSum: 0 };
      point.ids.add(s.place);
      point.count += 1;
      point.metres += s.distance || 0;
      point.latSum += place.lat;
      point.lonSum += place.lon;
      byCity.set(key, point);
    }
    return [...byCity.values()]
      .map(({ latSum, lonSum, ids, ...p }) => ({
        ...p,
        ids: [...ids],
        lat: latSum / p.count,
        lon: lonSum / p.count,
        km: Math.round(p.metres / 100) / 10,
      }))
      .sort((a, b) => b.count - a.count);
  }

  /* ---------- calendar ---------- */
  const MONTHS = ['Janvier', 'Février', 'Mars', 'Avril', 'Mai', 'Juin', 'Juillet',
                  'Août', 'Septembre', 'Octobre', 'Novembre', 'Décembre'];
  const WEEKDAYS = ['L', 'M', 'M', 'J', 'V', 'S', 'D'];
  const PERIODS = ['year', 'month', 'week', 'day'];
  const MAX_MARKS = 3;

  /* The session ended (logged out elsewhere, password changed): log in again,
   * then come back to this very view. */
  function toLogin() {
    location.href = `/login?${new URLSearchParams({ next: location.pathname + location.search })}`;
    return new Promise(() => {}); // never settles: nothing more to do on this page
  }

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

  // ISO 8601: week 1 is the one holding the year's first Thursday.
  function isoWeek(monday) {
    const thursday = new Date(monday.getFullYear(), monday.getMonth(), monday.getDate() + 3);
    const days = Math.round((thursday - new Date(thursday.getFullYear(), 0, 1)) / 86400000);
    return Math.floor(days / 7) + 1;
  }

  /* Every year from `first` to the end of this one, oldest on top, in one
   * scrolling grid; the days still to come are faded. Each month holds its
   * own days only: a week straddling two months has a row in both, with the
   * same number and `data-week`, so picking either picks the whole week. */
  function buildCalendar(cal, data) {
    cal.replaceChildren();
    const head = node('div', 'cal-weekdays');
    head.append(node('span', 'cal-weeknum-head', 'S.'));
    WEEKDAYS.forEach((w) => head.append(node('span', '', w)));
    cal.append(head);

    const lastYear = parseDay(data.today).getFullYear();
    for (let y = data.first; y <= lastYear; y++) {
      const yearBlock = node('div', 'cal-year');
      yearBlock.dataset.year = y;
      const name = node('button', 'cal-year-name', y);
      name.type = 'button';
      name.title = `Filtrer sur ${y}`;
      yearBlock.append(name);
      for (let m = 0; m < 12; m++) yearBlock.append(monthBlock(y, m, data));
      cal.append(yearBlock);
    }
  }

  function monthBlock(y, m, data) {
    const block = node('div', 'cal-month');
    block.dataset.month = `${y}-${pad(m + 1)}`;
    const name = node('button', 'cal-month-name', MONTHS[m]);
    name.type = 'button';
    name.title = `Filtrer sur ${MONTHS[m].toLowerCase()} ${y}`;
    block.append(name);

    const end = new Date(y, m + 1, 0);
    for (let monday = mondayOf(new Date(y, m, 1)); monday <= end;
         monday = new Date(monday.getFullYear(), monday.getMonth(), monday.getDate() + 7)) {
      const row = node('div', 'cal-week');
      row.dataset.week = isoDay(monday);
      const number = node('button', 'cal-weeknum', isoWeek(monday));
      number.type = 'button';
      number.title = `Filtrer sur la semaine du ${monday.toLocaleDateString('fr-FR')}`;
      row.append(number);
      for (let i = 0; i < 7; i++) {
        const date = new Date(monday.getFullYear(), monday.getMonth(), monday.getDate() + i);
        if (date.getMonth() !== m) {
          row.append(node('span', 'cal-blank'));
          continue;
        }
        const iso = isoDay(date);
        const cell = node('span', 'cal-day');
        cell.dataset.date = iso;
        cell.append(node('span', 'cal-num', date.getDate()));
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
        else if (iso > data.today) cell.classList.add('cal-future');
        row.append(cell);
      }
      block.append(row);
    }
    return block;
  }

  // Where the scrolling area starts, below the sticky weekday header.
  const calendarTop = (cal) => cal.getBoundingClientRect().top + cal.querySelector('.cal-weekdays').offsetHeight;

  /* The year in view: the last one whose block starts above the top of the
   * scrolling area, or the latest once scrolled to the very bottom (a year
   * just begun is too short to ever reach the top). */
  function yearInView(cal) {
    const blocks = [...cal.querySelectorAll('.cal-year')];
    if (!blocks.length) return null;
    if (cal.scrollTop + cal.clientHeight >= cal.scrollHeight - 2) return Number(blocks.at(-1).dataset.year);
    const line = calendarTop(cal) + 8;
    let year = Number(blocks[0].dataset.year);
    for (const block of blocks) {
      if (block.getBoundingClientRect().top > line) break;
      year = Number(block.dataset.year);
    }
    return year;
  }

  /* The pickable period under the pointer: a year or month name, a week
   * number or a day. While dragging over weeks, anywhere on a week's row
   * counts. */
  function calendarCell(target, kind) {
    if (kind === 'week') {
      const row = target.closest('.cal-week');
      return row && { kind, value: row.dataset.week };
    }
    const year = target.closest('.cal-year-name');
    if (year) return { kind: 'year', value: Number(year.parentElement.dataset.year) };
    const name = target.closest('.cal-month-name');
    if (name) return { kind: 'month', value: name.parentElement.dataset.month };
    const number = target.closest('.cal-weeknum');
    if (number) return { kind: 'week', value: number.parentElement.dataset.week };
    const day = target.closest('.cal-day');
    return day && { kind: 'day', value: day.dataset.date };
  }

  function paintSelection(cal, f) {
    cal.querySelectorAll('.selected').forEach((n) => n.classList.remove('selected'));
    const range = periodRange(f);
    if (!range) return;
    const within = (value) => value >= range.from && value <= range.to;
    if (f.year) {
      cal.querySelector(`.cal-year[data-year="${f.year}"]`)?.classList.add('selected');
    } else if (f.day) {
      cal.querySelectorAll('.cal-day').forEach((n) => within(n.dataset.date) && n.classList.add('selected'));
    } else if (f.month) {
      cal.querySelectorAll('.cal-month')
        .forEach((n) => within(`${n.dataset.month}-01`) && n.classList.add('selected'));
    } else {
      cal.querySelectorAll('.cal-week').forEach((n) => within(n.dataset.week) && n.classList.add('selected'));
    }
  }

  /* How far to scroll the calendar to show the picked period: a year from its
   * start, anything else a third of the way down. Null with nothing picked,
   * or, when `onlyIfHidden`, if it is already in view. */
  function selectionTop(cal, onlyIfHidden) {
    return scrollTopFor(cal, cal.querySelector('.cal-year.selected, .cal-week.selected, .cal-month.selected, .cal-day.selected'), onlyIfHidden);
  }

  // How far to scroll the calendar to show this week a third of the way down.
  const todayTop = (cal) => scrollTopFor(cal, cal.querySelector('.cal-day.today')?.closest('.cal-week'), false);

  function scrollTopFor(cal, target, onlyIfHidden) {
    if (!target) return null;
    const top = calendarTop(cal), bottom = cal.getBoundingClientRect().bottom;
    const place = target.getBoundingClientRect();
    if (target.classList.contains('cal-year')) return cal.scrollTop + place.top - top;
    if (onlyIfHidden && place.top >= top && place.bottom <= bottom) return null;
    return cal.scrollTop + place.top - top - cal.clientHeight / 3;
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

  /* The chart covers one year, by month or week, or every year, by year or
   * month, as picked with the toggle; there, a picked period is highlighted,
   * not zoomed into. A picked month, weeks or days get a chart of their own,
   * by week or day. */
  const UNIT_KEYS = {
    year: (date) => date.slice(0, 4),
    month: (date) => date.slice(0, 7),
    week: (date) => isoDay(mondayOf(parseDay(date))),
    day: (date) => date,
  };
  const UNIT_NAMES = { year: 'an', month: 'mois', week: 'semaine', day: 'jour' };

  /* Bars from `from` to `to` (ISO days): whole years for the year and month
   * units, any range for the week and day ones. `period`: the chart of a
   * picked period, which labels its weeks by date rather than by month. */
  function chartBuckets(from, to, unit, today, period) {
    const first = parseDay(from);
    const firstYear = first.getFullYear();
    let last = parseDay(to < today ? to : today); // like the calendar, stop today

    const buckets = [];
    const add = (from, to, label, title) => buckets.push({
      key: UNIT_KEYS[unit](isoDay(from)), from: isoDay(from), to: isoDay(to),
      label, title, values: new Map(), total: 0,
    });
    if (unit === 'day') {
      // Each day by its number, and the first of a month by its name too.
      for (let d = first; d <= last; d = new Date(d.getFullYear(), d.getMonth(), d.getDate() + 1)) {
        const label = d.getDate() === 1 ? `1 ${MONTHS_SHORT[d.getMonth()]}` : String(d.getDate());
        const title = d.toLocaleDateString('fr-FR', { weekday: 'long', day: 'numeric', month: 'long' });
        add(d, d, label, title[0].toUpperCase() + title.slice(1));
      }
    } else if (period && unit === 'week') {
      for (let d = mondayOf(first); d <= last; d = new Date(d.getFullYear(), d.getMonth(), d.getDate() + 7)) {
        add(d, new Date(d.getFullYear(), d.getMonth(), d.getDate() + 6),
          `${d.getDate()} ${MONTHS_SHORT[d.getMonth()]}`, `Semaine du ${d.toLocaleDateString('fr-FR')}`);
      }
    } else if (unit === 'year') {
      for (let y = firstYear; y <= last.getFullYear(); y++) {
        add(new Date(y, 0, 1), new Date(y, 11, 31), String(y), `Année ${y}`);
      }
    } else if (unit === 'month') {
      // Over several years, only each January is labelled, by its year.
      const several = firstYear !== last.getFullYear();
      for (let d = first; d <= last; d = new Date(d.getFullYear(), d.getMonth() + 1, 1)) {
        const label = !several ? MONTHS_SHORT[d.getMonth()] : d.getMonth() === 0 ? String(d.getFullYear()) : '';
        add(d, new Date(d.getFullYear(), d.getMonth() + 1, 0), label, `${MONTHS[d.getMonth()]} ${d.getFullYear()}`);
      }
    } else {
      // Only the first week of each month is labelled, by the month's name.
      // The first week can start in December.
      let labelled = -1;
      for (let d = mondayOf(first); d <= last; d = new Date(d.getFullYear(), d.getMonth(), d.getDate() + 7)) {
        const month = d < first ? 0 : d.getMonth();
        add(d, new Date(d.getFullYear(), d.getMonth(), d.getDate() + 6),
          month === labelled ? '' : MONTHS_SHORT[month], `Semaine du ${d.toLocaleDateString('fr-FR')}`);
        labelled = month;
      }
    }
    return buckets;
  }

  /* Durations, or distances with the toggle, over `scope`: { from, to, unit,
   * when, period }, the days covered, the bars' unit, the span for the title
   * and whether it is a picked period's own chart. In kilometres, the
   * sessions without a distance (indoor rides) simply do not count. */
  function volumeChart(rows, scope, f, today, series) {
    const { from, to, unit } = scope;
    const km = f.measure === 'distance';
    const buckets = chartBuckets(from, to, unit, today, scope.period);
    const index = new Map(buckets.map((b, i) => [b.key, i]));

    const used = new Map(), others = new Set();
    for (const s of rows) {
      // Only the covered days': the first week bucket can start before them.
      const inside = s.date >= from && s.date <= to;
      const bucket = inside && buckets[index.get(UNIT_KEYS[unit](s.date))];
      const value = km ? (s.distance || 0) / 1000 : s.duration / 3600;
      if (!bucket || !value) continue;
      const serie = series.get(s.sport);
      used.set(serie.key, serie);
      if (!serie.key) others.add(s.label);
      bucket.values.set(serie.key, (bucket.values.get(serie.key) || 0) + value);
      bucket.total += value;
    }

    const range = periodRange(f);
    for (const b of buckets) b.selected = !range || (b.from <= range.to && b.to >= range.from);

    const what = `${km ? 'Distance' : 'Durée'} par ${UNIT_NAMES[unit]}`;
    return {
      unit,
      title: `${what} ${scope.when} (${km ? 'km' : 'h'})`,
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

  /* onPick(first, last, extend) runs when a bar is clicked or activated from
   * the keyboard (first === last), when a drag across bars ends, and with
   * extend set on shift-click, to stretch the selection up to that bar. */
  function drawVolumeChart(el, chart, onPick) {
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
    let labelEnd = -Infinity; // right edge of the last label drawn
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
        if (!b.selected) mark.classList.add('chart-dim');
        root.append(mark);
      });
      // Skip a label that would run into the previous one (~6px a character).
      const centre = m.left + (i + 0.5) * band, half = b.label.length * 3 + 4;
      if (b.label && centre - half >= labelEnd) {
        const label = svg('text', { class: 'chart-tick', x: centre, y: height - 6, 'text-anchor': 'middle' });
        label.textContent = b.label;
        root.append(label);
        labelEnd = centre + half;
      }
    });

    // Hit areas last, above the bars: the whole column band answers the
    // hover and the click, which is easier to aim at than a thin bar.
    let tip = null;
    let dragFrom = null, dragTo = null;
    const hide = function () {
      if (dragFrom !== null) return; // the drag keeps its band until the button is released
      highlight.setAttribute('width', 0);
      tip?.remove();
      tip = null;
    };
    const span = function (i, j) {
      highlight.setAttribute('x', m.left + Math.min(i, j) * band);
      highlight.setAttribute('width', (Math.abs(j - i) + 1) * band);
    };
    chart.buckets.forEach(function (b, i) {
      const x = m.left + i * band;
      const hit = svg('rect', { class: 'chart-hit', x, y: m.top, width: band, height: plotH,
        tabindex: 0, role: 'button', 'aria-label': `Filtrer sur : ${b.title.toLowerCase()}` });
      const show = function () {
        if (dragFrom !== null) {
          dragTo = i;
          span(dragFrom, dragTo);
          return;
        }
        span(i, i);
        tip?.remove();
        if (!b.total) { tip = null; return; }
        tip = chartTooltip(b, chart);
        el.append(tip);
        const left = Math.min(Math.max(x + band / 2 - tip.offsetWidth / 2, 0), width - tip.offsetWidth);
        tip.style.left = `${left}px`;
        tip.style.bottom = `${height - m.top + 4}px`;
      };
      hit.addEventListener('mouseenter', show);
      hit.addEventListener('focus', show);
      hit.addEventListener('blur', hide);
      hit.addEventListener('mousedown', function (e) {
        if (e.button !== 0) return;
        e.preventDefault(); // no text selection while dragging
        if (e.shiftKey) return onPick(b, b, true);
        tip?.remove();
        tip = null;
        dragFrom = dragTo = i;
        // On the window, so a drag released outside the chart still ends.
        window.addEventListener('mouseup', function () {
          const [first, last] = [chart.buckets[dragFrom], chart.buckets[dragTo]];
          dragFrom = dragTo = null;
          onPick(first, last, false);
        }, { once: true });
      });
      hit.addEventListener('keydown', function (e) {
        if (e.key !== 'Enter' && e.key !== ' ') return;
        e.preventDefault();
        onPick(b, b, e.shiftKey);
      });
      root.append(hit);
    });
    root.addEventListener('mouseleave', hide);
    el.append(root);
  }

  /* ---------- map ---------- */
  /* Mapbox's own styles, the ones Polar Flow uses, when the server has a token:
   * raster tiles from the Static Tiles API, so Leaflet stays the only map library. */
  const MAPBOX_STYLES = {
    'Relief': 'outdoors-v11',
    'Plan': 'streets-v11',
    'Satellite': 'satellite-streets-v11',
  };

  function mapboxLayer(style, token) {
    return L.tileLayer(
      `https://api.mapbox.com/styles/v1/mapbox/${style}/tiles/512/{z}/{x}/{y}{r}?access_token=${token}`,
      {
        // 512 px tiles, one zoom level up, so labels keep their usual size.
        tileSize: 512,
        zoomOffset: -1,
        maxZoom: 20,
        attribution: '&copy; <a href="https://www.mapbox.com/about/maps/" target="_blank">Mapbox</a>'
          + ' &copy; <a href="https://www.openstreetmap.org/copyright" target="_blank">OpenStreetMap</a>'
          + ' <strong><a href="https://apps.mapbox.com/feedback/" target="_blank">Améliorer cette carte</a></strong>',
      },
    );
  }

  /* Mapbox's terms want its wordmark on the map, not only in the attribution. */
  const MapboxLogo = L.Control.extend({
    options: { position: 'bottomleft' },
    onAdd() {
      const link = node('a', 'mapbox-logo');
      link.href = 'https://www.mapbox.com/';
      link.target = '_blank';
      link.setAttribute('aria-label', 'Mapbox');
      return link;
    },
  });

  function keylessBasemaps() {
    // Not tile.openstreetmap.org: it answers blocked clients with a valid 200 PNG
    // reading "access blocked", so Leaflet never fires tileerror and an automatic
    // fallback cannot detect it. The layer switcher in the map corner lets you
    // move on if one starts refusing traffic.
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

  /* With a Mapbox token, Polar Flow's maps; without (e.g. a local run with
   * none configured), keyless providers. */
  function createMap(el, mapboxToken) {
    const map = L.map(el, { scrollWheelZoom: true }).setView([46.6, 2.5], 5);
    const basemaps = mapboxToken
      ? Object.fromEntries(Object.entries(MAPBOX_STYLES).map(([name, style]) => [name, mapboxLayer(style, mapboxToken)]))
      : keylessBasemaps();
    Object.values(basemaps)[0].addTo(map);
    L.control.layers(basemaps, null, { position: 'topright' }).addTo(map);
    if (mapboxToken) new MapboxLogo().addTo(map);
    new FullscreenControl().addTo(map);
    return map;
  }

  /* Small chevrons on a route's line, pointing the way it was run. Spaced in
   * screen pixels, so redrawn at each zoom, and only those in view are drawn. */
  const RouteArrows = L.Layer.extend({
    initialize(lines, spacing = 130) {
      this._lines = lines;
      this._spacing = spacing;
      this._group = L.layerGroup();
    },
    onAdd(map) {
      this._group.addTo(map);
      map.on('moveend', this._draw, this);
      this._draw();
    },
    onRemove(map) {
      map.off('moveend', this._draw, this);
      this._group.remove();
    },
    // Lets the feature group it sits in compute its bounds.
    getBounds() { return L.latLngBounds(this._lines.flat()); },
    _draw() {
      const map = this._map;
      this._group.clearLayers();
      const zoom = map.getZoom();
      const view = map.getPixelBounds().pad(0.1);
      const icon = (angle) => L.divIcon({
        className: 'route-arrow',
        iconSize: [18, 18],
        html: `<svg viewBox="0 0 18 18" style="transform: rotate(${angle}deg)" aria-hidden="true">`
          + '<path d="M6 2.5 11.5 9 6 15.5"/></svg>',
      });
      this._lines.forEach((line) => {
        const pts = line.map((ll) => map.project(ll, zoom));
        const dist = [0];
        for (let i = 1; i < pts.length; i++) dist.push(dist[i - 1] + pts[i].distanceTo(pts[i - 1]));
        const total = dist[dist.length - 1];
        let i = 0;
        const at = (d) => { // the point d pixels along the line
          d = Math.max(0, Math.min(total, d));
          while (i > 0 && dist[i] > d) i--;
          while (i < pts.length - 2 && dist[i + 1] < d) i++;
          const span = dist[i + 1] - dist[i] || 1;
          const t = (d - dist[i]) / span;
          return pts[i].add(pts[i + 1].subtract(pts[i]).multiplyBy(t));
        };
        if (pts.length < 2 || total < this._spacing) return;
        for (let d = this._spacing / 2; d < total - this._spacing / 4; d += this._spacing) {
          const p = at(d);
          if (!view.contains(p)) continue;
          // Heading over a few pixels either side: a single GPS step is noisy.
          const a = at(d - 6), b = at(d + 6);
          const angle = Math.atan2(b.y - a.y, b.x - a.x) * 180 / Math.PI;
          L.marker(map.unproject(p, zoom), { icon: icon(angle), interactive: false, keyboard: false })
            .addTo(this._group);
        }
      });
    },
  });

  /* Under the zoom buttons. Fullscreens the map's wrapper rather than the map,
   * so the bar of the route on show comes along. */
  const FullscreenControl = L.Control.extend({
    options: { position: 'topleft' },
    onAdd(map) {
      const bar = node('div', 'leaflet-bar');
      const button = node('a', 'map-fullscreen');
      button.href = '#';
      button.setAttribute('role', 'button');
      button.title = 'Plein écran';
      button.setAttribute('aria-label', 'Plein écran');
      const svg = (cls, d) => `<svg class="${cls}" viewBox="0 0 16 16" fill="none" stroke="currentColor"`
        + ` stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="${d}"/></svg>`;
      button.innerHTML = svg('enter', 'M2 6V2h4M10 2h4v4M14 10v4h-4M6 14H2v-4')
        + svg('exit', 'M6 2v4H2M14 6h-4V2M10 14v-4h4M2 10h4v4');
      L.DomEvent.disableClickPropagation(bar);
      L.DomEvent.on(button, 'click', (e) => {
        L.DomEvent.preventDefault(e);
        const wrap = map.getContainer().parentElement;
        if (document.fullscreenElement) document.exitFullscreen();
        else wrap.requestFullscreen?.();
      });
      document.addEventListener('fullscreenchange', () => {
        const label = document.fullscreenElement ? 'Quitter le plein écran' : 'Plein écran';
        button.title = label;
        button.setAttribute('aria-label', label);
      });
      bar.append(button);
      return bar;
    },
  });

  /* The map's size, as its edges were last dragged to; kept per browser. */
  const MAP_SIZE_KEY = 'training.mapSize';

  function applyMapSize(layout, size) {
    // Never so wide that the list beside it gets squeezed out.
    if (size.width) layout.style.setProperty('--map-width', `minmax(320px, min(${size.width}px, calc(100% - 360px)))`);
    else layout.style.removeProperty('--map-width');
    if (size.height) layout.style.setProperty('--map-height', `${size.height}px`);
    else layout.style.removeProperty('--map-height');
  }

  /* Drag the grips on the map's left and bottom borders to resize it;
   * a double-click on one goes back to the default size. */
  function makeMapResizable(wrap, layout) {
    let size = {};
    try { size = JSON.parse(localStorage.getItem(MAP_SIZE_KEY)) || {}; } catch { /* default size */ }
    applyMapSize(layout, size);
    const save = () => {
      try { localStorage.setItem(MAP_SIZE_KEY, JSON.stringify(size)); } catch { /* not kept */ }
    };

    wrap.querySelectorAll('.map-resize').forEach((grip) => {
      const axis = grip.dataset.resize;
      grip.addEventListener('pointerdown', (e) => {
        if (e.button !== 0) return;
        e.preventDefault();
        grip.setPointerCapture(e.pointerId);
        grip.classList.add('dragging');
        document.body.classList.add('resizing-map');
        document.body.dataset.resize = axis;
        const startX = e.clientX;
        const startY = e.clientY;
        const startWidth = wrap.offsetWidth;
        const startHeight = wrap.querySelector('#map').offsetHeight;
        const onMove = (ev) => {
          if (axis.includes('x')) {
            const max = layout.clientWidth - 360;
            size.width = Math.round(Math.min(max, Math.max(320, startWidth + startX - ev.clientX)));
          }
          if (axis.includes('y')) {
            size.height = Math.round(Math.min(window.innerHeight * 1.5, Math.max(200, startHeight + ev.clientY - startY)));
          }
          applyMapSize(layout, size);
        };
        const onUp = () => {
          grip.removeEventListener('pointermove', onMove);
          grip.removeEventListener('pointerup', onUp);
          grip.removeEventListener('pointercancel', onUp);
          grip.classList.remove('dragging');
          document.body.classList.remove('resizing-map');
          delete document.body.dataset.resize;
          save();
        };
        grip.addEventListener('pointermove', onMove);
        grip.addEventListener('pointerup', onUp);
        grip.addEventListener('pointercancel', onUp);
      });
      grip.addEventListener('dblclick', () => {
        if (axis.includes('x')) delete size.width;
        if (axis.includes('y')) delete size.height;
        applyMapSize(layout, size);
        save();
      });
    });
  }

  /* Scroll the list to the sessions recorded at a given place, and mark them. */
  function focusPlaces(ids) {
    const wrap = document.querySelector('.table-wrap');
    if (!wrap) return;
    wrap.querySelectorAll('tr.active').forEach((r) => r.classList.remove('active'));
    const rows = wrap.querySelectorAll(ids.map((id) => `tr[data-place="${id}"]`).join(','));
    if (!rows.length) return;
    rows.forEach((r) => r.classList.add('active'));
    // Measure against the scroll container so this works wherever it sits.
    const delta = rows[0].getBoundingClientRect().top - wrap.getBoundingClientRect().top;
    wrap.scrollTo({ top: wrap.scrollTop + delta - wrap.clientHeight / 3, behavior: 'smooth' });
  }

  /* A change to a session's competition: its state after it. `path` is what
   * follows /competition in the URL. */
  async function competitionApi(id, method, path = '', options = {}) {
    const response = await fetch(`/api/sessions/${id}/competition${path}`, { method, ...options });
    if (response.status === 401) {
      toLogin();
      return new Promise(() => {}); // the page is on its way out
    }
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(body.message || `HTTP ${response.status}`);
    return body.competition;
  }

  // For comparing names as they are searched: without case nor accents.
  const plain = (text) => text.normalize('NFD').replace(/\p{M}/gu, '').toLowerCase().trim();
  const sameName = (a, b) => a.trim().toLowerCase() === b.trim().toLowerCase();

  const COMPETITION_FIELDS = ['name', 'url', 'ranking'];

  /* ---------- rows ---------- */
  /* A triathlon's legs as rows of their own: the session's, with the leg's
   * figures. Only filtering on their sport brings them up. */
  function legRows(row) {
    return row.legs.map((leg) => ({
      ...row,
      ...leg,
      id: `${row.id}-${leg.leg}`,
      session: row.id,
      parent: row.sport,
    }));
  }

  function prepare(row, places, labels) {
    const place = places[row.place];
    const [y, m, d] = row.date.split('-');
    const label = row.parent ? `${labels[row.sport]} (${labels[row.parent].toLowerCase()})` : labels[row.sport];
    return Object.freeze({
      ...row,
      year: Number(y),
      label,
      city: place ? place.city : null,
      departement: place ? place.departement : null,
      show: {
        sport: label,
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

  /* Each slider's extent: the smallest and largest values among `rows`,
   * rounded out to the slider's step. */
  function sliderBounds(rows) {
    const bounds = {};
    for (const [name, spec] of Object.entries(RANGES)) {
      let low = Infinity, high = -Infinity;
      for (const s of rows) {
        const v = spec.value(s);
        if (v == null) continue;
        if (v < low) low = v;
        if (v > high) high = v;
      }
      if (low > high) low = high = 0; // nothing recorded
      const lo = Math.floor(low / spec.scale / spec.step) * spec.step;
      const hi = Math.ceil(high / spec.scale / spec.step) * spec.step;
      bounds[name] = { lo, hi: hi > lo ? hi : lo + spec.step };
    }
    return bounds;
  }

  function emptyTotals() {
    return { count: 0, distance: null, ascent: null, duration: null };
  }

  document.addEventListener('alpine:init', function () {
    // urls: { data, icons, sync }
    Alpine.data('explorer', function (urls) {
      // Deliberately outside Alpine's reactive state: wrapping ~1000 rows or
      // Leaflet's objects in proxies would only slow them down (or break them).
      // Rows are also frozen, which keeps Alpine from proxying them later.
      let all = [];
      let subRows = new Map(); // triathlon id -> its legs, as rows under it in the table
      let rows = []; // every session and every triathlon leg, newest first
      let places = {};
      let labels = {};
      let sportGroups = []; // lists of sports shown as one card
      let map = null;
      let mapboxToken = ''; // from the server, with the sessions
      let markers = null;
      let routeLayer = null; // the route on show, drawn instead of the markers
      let viewBeforeRoute = null; // where the map was, to go back there
      const routeCache = new Map(); // session id -> its lines, once fetched
      let suppressMove = false;
      let dataVersion = 0; // bumped by each load, so the calendar rebuilds after a sync
      let calendarKey = null; // what the calendar was last built from
      let calendarRows = []; // the calendar's (and the chart's) sessions
      let autoScroll = false; // the calendar is scrolling on its own: ignore it
      let series = new Map();
      let chart = null;
      let icons = new Set();
      let revealSelection = false; // scroll the calendar to a period picked on the chart
      let periodKey = null; // the period filters the chart was last scoped for
      let pickedOnChart = false; // the period filters just changed from a click on the chart

      return {
        ready: false,
        error: '',
        syncing: false,
        sync: { message: '', failed: false },
        // The session whose route the map shows, instead of the dots:
        // { id, title, note } (note: loading, no GPS, an error).
        route: null,
        // Session id -> { competition, name, url, ranking, file } for those
        // flagged as competitions; `competition`, the id behind the name and
        // url, is common to the sessions of the same one. Apart from the
        // rows, which are frozen.
        competitions: {},
        menuRow: null, // the row whose settings menu was opened last
        menuWasOpen: false,
        // The competition popup: { id, title, name, url, ranking, editing,
        // urlFrom, urlTyped, search, saved, busy, error }. The texts are as
        // typed, `editing` says which are inputs, `saved` is what is stored.
        // `urlFrom` is the competition the url came with, unless `urlTyped`.
        // `search` is the list under the name.
        details: null,
        today: isoDay(new Date()),
        years: [], // every year from the first session's to this one, oldest first
        viewYear: null, // the year in view in the calendar, which the chart shows
        yearSlots: 99, // how many year buttons fit
        // What the chart covers: 'year', the year in view, while a year
        // filter is on; 'all', every year, from "Toutes les années". Picking
        // a month, week or day leaves it as it is.
        chartScope: 'all',
        // A picked month, weeks or days, which the chart then covers alone:
        // { from, to, label, selection } (selection: the filters to go back to).
        // Picking on that chart narrows the list down but keeps the chart.
        chartPeriod: null,
        // The sliders' extents, from the sessions the other filters keep.
        bounds: sliderBounds([]),
        columns: COLUMNS,
        sliders: [
          { name: 'duration', label: 'Durée' },
          { name: 'distance', label: 'Distance' },
          { name: 'ascent', label: 'Dénivelé D+' },
        ],
        km, metres, hms,
        filters: null,
        results: {
          sessions: [], rows: [], cards: [], totals: emptyTotals(), hiddenWithoutGps: 0,
          competitionCount: 0, points: [],
          chart: { title: '', series: [] },
        },

        async init() {
          // Synchronous part: runs before Alpine renders the children.
          this.filters = this.defaults();

          const iconsLoaded = loadIcons(urls.icons);
          try {
            await this.load();
            icons = await iconsLoaded;
          } catch (err) {
            this.error = `Impossible de charger les séances (${err.message}).`;
            return;
          }

          // Past the await, so the children (and $refs) exist.
          map = createMap(this.$refs.map, mapboxToken);
          markers = L.layerGroup().addTo(map);
          map.on('moveend', () => {
            // Around a route, the map is only for looking: it filters nothing.
            if (!suppressMove && !this.route) this.filters.bbox = this.viewport();
          });
          routeLayer = L.featureGroup().addTo(map);
          makeMapResizable(this.$refs.mapWrap, this.$refs.mapWrap.closest('.layout'));
          // Resized by its grips or fullscreened: Leaflet only follows the
          // window by itself. A bigger map shows more but filters the same area.
          let sizing = false;
          new ResizeObserver(() => {
            if (sizing) return;
            sizing = true;
            requestAnimationFrame(() => {
              sizing = false;
              this.moveMap(() => map.invalidateSize({ animate: false }));
            });
          }).observe(this.$refs.map);
          document.addEventListener('keydown', (e) => {
            // The popup and the menu close on Escape by themselves, before the route.
            if (this.$refs.details.open || this.menuOpen()) return;
            if (e.key === 'Escape' && this.route) this.closeRoute();
          });
          // The menu stays where it opened: scrolled away from its row, it goes.
          document.addEventListener('scroll', () => this.closeMenu(), { capture: true, passive: true });
          // Also covers the chart appearing, since it is hidden while empty.
          new ResizeObserver(() => this.drawChart()).observe(this.$refs.chart);
          // Year buttons: fixed-width slots, as many as the calendar is wide.
          new ResizeObserver(([entry]) => {
            this.yearSlots = Math.max(1, Math.floor((entry.contentRect.width + 4) / (58 + 4)));
          }).observe(this.$refs.yearBar);
          const cal = this.$refs.calendar;
          let spying = false;
          cal.addEventListener('scroll', () => {
            if (spying || autoScroll) return;
            spying = true;
            requestAnimationFrame(() => { spying = false; this.spyYear(); });
          }, { passive: true });

          this.filters = this.fromUrl();
          this.chartScope = this.filters.year ? 'year' : 'all';
          this.viewYear = this.filters.year || Number((periodRange(this.filters)?.from || this.today).slice(0, 4));
          this.ready = true;
          this.refresh();
          // A shared link with a map filter opens on that area.
          const box = parseBbox(this.filters.bbox);
          if (box) this.moveMap(() => map.fitBounds([[box[0], box[1]], [box[2], box[3]]]));

          // Deep: fires for any filter, including a single slider end.
          this.$watch('filters', () => this.refresh());
          this.$watch('viewYear', () => this.updateChart());
        },

        async load() {
          const response = await fetch(urls.data);
          if (response.status === 401) return toLogin();
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          const data = await response.json();
          places = data.places;
          labels = data.sports;
          this.competitions = data.competitions;
          // Only the sports practised: one left alone gets a plain card.
          sportGroups = data.sport_groups
            .map((group) => group.filter((sport) => sport in labels))
            .filter((group) => group.length > 1);
          all = data.sessions.map((row) => prepare(row, places, labels));
          const legs = data.sessions.flatMap(legRows).map((row) => prepare(row, places, labels));
          subRows = new Map();
          for (const leg of legs) {
            const sub = Object.freeze({ ...leg, sub: true, show: { ...leg.show, sport: labels[leg.sport] } });
            subRows.set(leg.session, [...(subRows.get(leg.session) || []), sub]);
          }
          rows = [...all, ...legs].sort((a, b) => b.ts - a.ts);
          this.today = data.today;
          mapboxToken = data.mapbox_token || '';
          const first = Math.min(...all.map((s) => s.year), Number(data.today.slice(0, 4)));
          this.years = Array.from({ length: Number(data.today.slice(0, 4)) - first + 1 }, (_, i) => first + i);
          series = sportSeries(rows, labels);
          dataVersion += 1;
        },

        /* The past week from Polar, then the week before and so on while the
         * server finds only new sessions there, then the whole dataset again,
         * keeping the filters. What is new is told from the session ids before
         * and after. */
        async syncPolar() {
          this.syncing = true;
          this.sync = { message: '', failed: false };
          const before = new Set(all.map((s) => s.id));
          try {
            let until = null;
            do {
              const response = await fetch(urls.sync, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ until }),
              });
              if (response.status === 401) return toLogin();
              const body = await response.json().catch(() => ({}));
              if (!response.ok) throw new Error(body.message || `HTTP ${response.status}`);
              until = body.next;
              if (until) this.sync.message = `Recherche des séances avant le ${parseDay(until).toLocaleDateString('fr-FR')}…`;
            } while (until);
            await this.load();
            const added = all.filter((s) => !before.has(s.id)).length;
            this.sync.message = added > 1 ? `${added} nouvelles séances`
              : added ? '1 nouvelle séance' : 'Aucune nouvelle séance';
            this.refresh();
          } catch (err) {
            this.sync = { message: `Échec de la synchro : ${err.message}`, failed: true };
          } finally {
            this.syncing = false;
          }
        },

        /* ---------- state ---------- */
        defaults() {
          const ranges = {};
          for (const name in RANGES) ranges[name] = { min: null, max: null };
          return {
            year: '', month: '', week: '', day: '', until: '', sports: [], competition: false, bbox: '', order: '',
            // The volume chart's x axis unit over one year, over all of them
            // and over a picked period, and what its bars measure.
            yearBy: 'week', allBy: 'month', periodBy: 'day', measure: 'duration',
            ...ranges,
          };
        },

        fromUrl() {
          const q = new URLSearchParams(location.search);
          const f = this.defaults();
          const year = Number(q.get('year'));
          if (/^\d{4}-\d{2}$/.test(q.get('month'))) f.month = q.get('month');
          else if (parseDay(q.get('week'))) f.week = q.get('week');
          else if (parseDay(q.get('day'))) f.day = q.get('day');
          else if (this.years.includes(year)) f.year = year;
          // No period at all opens on this year; "all" keeps every year.
          else if (q.get('year') !== 'all') f.year = this.currentYear();
          // Only a later month, week or day of the same kind stretches the range.
          const until = q.get('until') || '';
          const kind = PERIODS.find((k) => f[k]);
          const valid = kind === 'month' ? /^\d{4}-\d{2}$/.test(until) : parseDay(until);
          if (kind && kind !== 'year' && valid && until > f[kind]) f.until = until;
          f.sports = q.getAll('sport').filter((s) => s in labels);
          f.competition = q.get('competition') === '1';
          for (const name in RANGES) {
            // A positive number, or an open end. Zero was the old "no minimum".
            const read = (v) => (v !== null && Number(v) > 0 ? Number(v) : null);
            f[name].min = read(q.get(`${name}_min`));
            f[name].max = read(q.get(`${name}_max`));
          }
          if (parseBbox(q.get('bbox'))) f.bbox = q.get('bbox');
          if ((q.get('order') || '').replace(/^-/, '') in SORT_KEYS) f.order = q.get('order');
          if (q.get('year_by') === 'month') f.yearBy = 'month';
          if (q.get('all_by') === 'year') f.allBy = 'year';
          if (q.get('period_by') === 'week') f.periodBy = 'week';
          if (q.get('measure') === 'distance') f.measure = 'distance';
          return f;
        },

        /* Mirror the filters in the address bar so a view can be bookmarked.
         * Replaced rather than pushed: dragging the map would otherwise bury
         * the previous page under dozens of history entries. */
        toUrl() {
          const f = this.filters;
          const q = new URLSearchParams();
          // This year is the default, and no period at all has to be said.
          if (!PERIODS.some((k) => f[k])) q.set('year', 'all');
          else if (f.year && f.year !== this.currentYear()) q.set('year', f.year);
          if (f.month) q.set('month', f.month);
          if (f.week) q.set('week', f.week);
          if (f.day) q.set('day', f.day);
          if (f.until) q.set('until', f.until);
          f.sports.forEach((s) => q.append('sport', s));
          if (f.competition) q.set('competition', '1');
          for (const name in RANGES) {
            if (f[name].min != null) q.set(`${name}_min`, f[name].min);
            if (f[name].max != null) q.set(`${name}_max`, f[name].max);
          }
          if (f.bbox) q.set('bbox', f.bbox);
          if (f.order) q.set('order', f.order);
          if (f.yearBy !== 'week') q.set('year_by', f.yearBy);
          if (f.allBy !== 'month') q.set('all_by', f.allBy);
          if (f.periodBy !== 'day') q.set('period_by', f.periodBy);
          if (f.measure !== 'duration') q.set('measure', f.measure);
          history.replaceState(null, '', q.size ? `${location.pathname}?${q}` : location.pathname);
        },

        refresh() {
          const isCompetition = (s) => !!this.competitionOf(s);
          const c = compile(this.filters, isCompetition);
          const sessions = [], sportPool = [], calendarPool = [], sliderPool = [];
          let hiddenWithoutGps = 0, competitionCount = 0;
          // Each facet ignores its own filter: the cards every sport, the
          // calendar and the chart the picked period, the GPS notice the map
          // viewport, the competitions' count whether only they are shown.
          for (const s of rows) {
            const period = c.period(s), sport = c.sport(s), ranges = c.ranges(s), bbox = c.bbox(s);
            if (period && sport && ranges && bbox && isCompetition(s)) competitionCount++;
            if (!c.competition(s)) continue;
            if (period && sport && ranges && bbox) sessions.push(s);
            if (period && ranges && bbox) sportPool.push(s);
            if (sport && ranges && bbox) calendarPool.push(s);
            if (period && sport && bbox) sliderPool.push(s);
            if (c.hasBbox && period && sport && ranges && s.lat == null) hiddenWithoutGps++;
          }

          const points = mapPoints(sessions, places);
          calendarRows = calendarPool;
          this.bounds = sliderBounds(sliderPool);
          const sorted = sortRows(sessions, this.filters.order);
          this.results = {
            sessions: sorted,
            rows: sorted.flatMap((s) => [s, ...(subRows.get(s.id) || [])]), // the table's
            cards: sportCards(sportPool, this.filters.sports, labels, series, sportGroups),
            totals: totalsOf(sportPool.filter((s) => !s.parent)), // a triathlon counts once
            hiddenWithoutGps,
            competitionCount,
            points,
            chart: this.results.chart,
          };

          this.drawCalendar();
          this.updateChart();
          // While a route is on show, the dots wait for it to be closed.
          if (!this.route) {
            this.drawMarkers(points);
            // Only refit while the map is not itself a filter, so it never
            // fights the user for control of the viewport.
            if (!c.hasBbox) this.fitToPoints(points);
          }
          this.toUrl();
        },

        reset() {
          // The chart's units are a way of looking, not filters: they stay.
          const { yearBy, allBy, periodBy, measure } = this.filters;
          this.chartScope = 'year';
          this.viewYear = this.currentYear();
          revealSelection = true;
          this.filters = { ...this.defaults(), year: this.currentYear(), yearBy, allBy, periodBy, measure };
        },

        // The years always run up to today's.
        currentYear() {
          return this.years.at(-1);
        },

        /* ---------- volume chart ---------- */
        // The x axis toggle's two choices, which depend on the chart's scope.
        unitChoices() {
          if (this.chartPeriod) {
            return [{ field: 'periodBy', value: 'week', label: 'Semaines' }, { field: 'periodBy', value: 'day', label: 'Jours' }];
          }
          return this.chartScope === 'all'
            ? [{ field: 'allBy', value: 'year', label: 'Années' }, { field: 'allBy', value: 'month', label: 'Mois' }]
            : [{ field: 'yearBy', value: 'month', label: 'Mois' }, { field: 'yearBy', value: 'week', label: 'Semaines' }];
        },

        /* When the period filters change: a month, weeks or days picked
         * elsewhere than on the chart become the chart's span; a single day
         * does not (one bar), and a year or nothing gives the year or
         * all-years chart back. */
        scopeChart() {
          const f = this.filters;
          const key = PERIODS.map((k) => f[k]).concat(f.until).join('|');
          if (key === periodKey) return;
          periodKey = key;
          if (pickedOnChart && this.chartPeriod) return;
          const range = periodRange(f);
          this.chartPeriod = range && !f.year && (f.month || f.week || f.until)
            ? { ...range, label: this.periodLabel(), selection: { month: f.month, week: f.week, day: f.day, until: f.until } }
            : null;
        },

        updateChart() {
          const f = this.filters;
          this.scopeChart();
          pickedOnChart = false;
          const lower = (text) => text[0].toLowerCase() + text.slice(1);
          const [first, last] = [this.years[0], this.years.at(-1)];
          const scope = this.chartPeriod
            ? { ...this.chartPeriod, unit: f.periodBy, when: `· ${lower(this.chartPeriod.label)}`, period: true }
            : this.chartScope === 'all'
              ? { from: `${first}-01-01`, to: `${last}-12-31`, unit: f.allBy, when: first === last ? `en ${first}` : `de ${first} à ${last}` }
              : { from: `${this.viewYear}-01-01`, to: `${this.viewYear}-12-31`, unit: f.yearBy, when: `en ${this.viewYear}` };
          chart = volumeChart(calendarRows, scope, f, this.today, series);
          this.results.chart = { title: chart.title, series: chart.series };
          this.drawChart();
        },

        drawChart() {
          drawVolumeChart(this.$refs.chart, chart, (first, last, extend) => {
            // A year's bar drills down into that year, as its button does.
            if (chart.unit === 'year') return this.pickYear(Number(last.key));
            revealSelection = true;
            // Shift-click stretches from the start of a selection of the same kind.
            const anchor = extend ? this.filters[chart.unit] || last.key : first.key;
            if (this.chartPeriod) {
              pickedOnChart = true;
              // Picking the picked bars again goes back to the whole period.
              const f = this.filters;
              const [from, to] = anchor <= last.key ? [anchor, last.key] : [last.key, anchor];
              if (f[chart.unit] === from && (f.until || from) === to) {
                Object.assign(f, { year: '', ...this.chartPeriod.selection });
                return;
              }
            }
            this.pickRange(chart.unit, anchor, last.key);
          });
        },

        /* ---------- sliders ---------- */
        // Where a slider's handles sit: an open end at its extremity, a
        // value kept inside the current extent.
        handles(name) {
          const { lo, hi } = this.bounds[name];
          const { min, max } = this.filters[name];
          const clamp = (v) => Math.min(Math.max(v, lo), hi);
          return { min: min == null ? lo : clamp(min), max: max == null ? hi : clamp(max) };
        },

        // Moving a handle to its extremity leaves that end open again.
        slide(name, end, input) {
          const { lo, hi } = this.bounds[name];
          const handles = this.handles(name);
          let value = Number(input.value);
          // Keep the handles from crossing over each other.
          if (end === 'min') value = Math.min(value, handles.max);
          else value = Math.max(value, handles.min);
          input.value = value;
          this.filters[name][end] = value === (end === 'min' ? lo : hi) ? null : value;
        },

        // Whether the slider currently narrows anything down.
        sliderActive(name) {
          const { lo, hi } = this.bounds[name];
          const { min, max } = this.handles(name);
          return min > lo || max < hi;
        },

        sliderText(name) {
          const { min, max } = this.handles(name);
          const spec = RANGES[name];
          return `${formatSlider(min, spec.unit, spec.mode)} – ${formatSlider(max, spec.unit, spec.mode)}`;
        },

        sliderFill(name) {
          const { lo, hi } = this.bounds[name];
          const { min, max } = this.handles(name);
          const at = (v) => `${((v - lo) / (hi - lo)) * 100}%`;
          return { '--from': at(min), '--to': at(max) };
        },

        step: (name) => RANGES[name].step,

        /* ---------- sport cards ---------- */
        // A group's card picks all of its sports, or drops them once all are picked.
        toggleCard(card) {
          const others = this.filters.sports.filter((s) => !card.sports.includes(s));
          this.filters.sports = card.selected ? others : [...others, ...card.sports];
        },

        cardClass(card) {
          if (card.selected) return 'on';
          const picked = this.filters.sports;
          return picked.length && !card.sports.some((s) => picked.includes(s)) ? 'off' : '';
        },

        cardTitle(card) {
          const legs = card.fromLegs
            ? ` (dont ${card.fromLegs} étape${card.fromLegs > 1 ? 's' : ''} de triathlon)` : '';
          return `${card.selected ? 'Retirer' : 'Filtrer sur'} ${card.label.toLowerCase()}${legs}`;
        },

        /* ---------- table ---------- */
        sportColor: (sport) => series.get(sport)?.color,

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
          const { month, week, day, until, year } = this.filters;
          const short = (iso) => parseDay(iso).toLocaleDateString('fr-FR');
          if (day && until) return `Du ${short(day)} au ${short(until)}`;
          if (day) {
            const text = parseDay(day).toLocaleDateString('fr-FR', { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' });
            return text[0].toUpperCase() + text.slice(1);
          }
          if (month) {
            const [y, m] = month.split('-').map(Number);
            if (!until) return `${MONTHS[m - 1]} ${y}`;
            return `${MONTHS[m - 1]} – ${MONTHS[Number(until.slice(5, 7)) - 1].toLowerCase()} ${y}`;
          }
          if (week) {
            const range = periodRange(this.filters);
            return until ? `Du ${short(range.from)} au ${short(range.to)}` : `Semaine du ${short(week)}`;
          }
          return year ? `Année ${year}` : 'Toutes les années';
        },

        // "Toutes les années": no period, and the chart back over every year.
        clearPeriod() {
          this.chartScope = 'all';
          for (const kind of PERIODS) this.filters[kind] = '';
          this.filters.until = '';
        },

        /* ---------- years ---------- */
        // As many consecutive years as fit, kept around the one in view.
        visibleYears() {
          const n = Math.min(this.yearSlots, this.years.length);
          const at = Math.max(this.years.indexOf(this.viewYear), 0);
          const start = Math.min(Math.max(at - Math.floor(n / 2), 0), this.years.length - n);
          return this.years.slice(start, start + n);
        },

        /* Filter on a year and scroll to its first week; picking the filtered
         * year again drops the filter and leaves the calendar where it is. */
        pickYear(year) {
          if (this.filters.year === year) {
            this.chartScope = 'all';
            this.filters.year = '';
            return;
          }
          this.clearPeriod();
          this.chartScope = 'year';
          this.filters.year = year;
          this.viewYear = year;
          revealSelection = true;
        },

        /* Follow the calendar's scroll: the year in view becomes the active
         * button and the chart's year, and moves a year filter along. */
        spyYear() {
          const year = yearInView(this.$refs.calendar);
          if (year === null || year === this.viewYear) return;
          this.viewYear = year;
          if (this.filters.year) this.filters.year = year;
        },

        /* Scroll the calendar without the scroll moving the year: smooth
         * scrolls pass through other years on the way. */
        scrollCalendar(top, smooth) {
          const cal = this.$refs.calendar;
          top = Math.min(Math.max(top, 0), cal.scrollHeight - cal.clientHeight);
          if (Math.abs(top - cal.scrollTop) < 1) return;
          if (!smooth) {
            cal.scrollTop = top;
            return;
          }
          autoScroll = true;
          const done = () => {
            if (!autoScroll) return;
            autoScroll = false;
            this.spyYear();
          };
          cal.addEventListener('scrollend', done, { once: true });
          setTimeout(done, 1500); // in case scrollend never comes
          cal.scrollTo({ top, behavior: 'smooth' });
        },

        pickPeriod(kind, value) {
          this.pickRange(kind, value, value);
        },

        /* Months, weeks or days from `a` to `b`, in either order. Picking
         * exactly the current selection again clears it. */
        pickRange(kind, a, b) {
          const [from, to] = a <= b ? [a, b] : [b, a];
          const f = this.filters;
          const same = f[kind] === from && (f.until || from) === to;
          for (const other of PERIODS) if (other !== kind) f[other] = '';
          f[kind] = same ? '' : from;
          f.until = same || from === to ? '' : to;
        },

        // Month names and week numbers are buttons, so the keyboard reaches
        // them; day cells are for the mouse. Shift-click stretches from the
        // start of a selection of the same kind, as on the chart.
        calendarClick(e) {
          const cell = calendarCell(e.target);
          if (!cell) return;
          if (cell.kind === 'year') return this.pickYear(cell.value);
          const anchor = e.shiftKey && this.filters[cell.kind] || cell.value;
          this.pickRange(cell.kind, anchor, cell.value);
        },

        /* Dragging across week numbers or days selects the weeks or days in
         * between. The calendar only repaints while dragging; the filters
         * change on release. A single-cell press is left to the click, and a
         * drag's own click lands on a common ancestor, which picks nothing. */
        calendarDrag(e) {
          if (e.button !== 0) return;
          const start = calendarCell(e.target);
          if (!start || start.kind === 'month' || start.kind === 'year') return;
          e.preventDefault(); // no text selection while dragging or shift-clicking
          if (e.shiftKey) return;
          const cal = this.$refs.calendar;
          let end = start.value;
          const move = (ev) => {
            const cell = calendarCell(ev.target, start.kind);
            if (cell?.kind !== start.kind || cell.value === end) return;
            end = cell.value;
            const [from, to] = start.value <= end ? [start.value, end] : [end, start.value];
            paintSelection(cal, { [start.kind]: from, until: to });
          };
          cal.addEventListener('mouseover', move);
          // On the window, so a drag released outside the calendar still ends.
          window.addEventListener('mouseup', () => {
            cal.removeEventListener('mouseover', move);
            if (end !== start.value) this.pickRange(start.kind, start.value, end);
          }, { once: true });
        },

        /* The calendar only depends on the sport, competition, range and map filters
         * (and the data): the picked period just repaints it. Rebuilding on every
         * change would also reset it mid-scroll while the year follows along. */
        drawCalendar() {
          const cal = this.$refs.calendar;
          const f = this.filters;
          const key = JSON.stringify([dataVersion, f.sports, f.bbox,
            f.competition && Object.keys(this.competitions), // flagging changes what it keeps
            ...Object.keys(RANGES).map((n) => f[n])]);
          const first = calendarKey === null;
          if (key !== calendarKey) {
            calendarKey = key;
            const days = {};
            // Rows arrive newest first; icons and tooltips read oldest first.
            for (let i = calendarRows.length - 1; i >= 0; i--) {
              const s = calendarRows[i];
              (days[s.date] ??= []).push({ sport: s.sport, label: s.label, color: series.get(s.sport).color });
            }
            const scroll = cal.scrollTop;
            buildCalendar(cal, { first: this.years[0], today: this.today, days, icons });
            cal.scrollTop = scroll;
          }
          paintSelection(cal, f);
          if (first) {
            // Open on the picked period, or on this week when nothing or only
            // this year is picked. Never above this year's start, early in
            // January, or the year in view would move the filter to last year.
            const selected = selectionTop(cal, false);
            const thisYear = !periodRange(f) || Number(f.year) === Number(this.today.slice(0, 4));
            const top = thisYear ? Math.max(todayTop(cal) ?? 0, f.year ? selected : 0) : selected;
            this.scrollCalendar(top ?? cal.scrollHeight, false);
          } else if (revealSelection) {
            // Picked on the chart or a year button: animate to it if hidden.
            const top = selectionTop(cal, true);
            if (top !== null) this.scrollCalendar(top, true);
          }
          revealSelection = false;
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
              .on('click', () => focusPlaces(p.ids))
              .addTo(markers);
          });
        },

        resetMap() {
          this.closeRoute();
          this.filters.bbox = '';
        },

        /* ---------- competitions ---------- */
        // A triathlon's leg goes by its session.
        competitionOf(s) {
          return this.competitions[s.session ?? s.id];
        },

        menuOpen() {
          return this.$refs.rowMenu.matches(':popover-open');
        },

        closeMenu() {
          if (this.menuOpen()) this.$refs.rowMenu.hidePopover();
        },

        // Pressing the button already closes its menu, as any press outside
        // it does: remember it was open, so the click does not reopen it.
        menuPressed(s) {
          this.menuWasOpen = this.menuOpen() && this.menuRow.id === s.id;
        },

        toggleMenu(s, button) {
          const wasOpen = this.menuWasOpen || (this.menuOpen() && this.menuRow.id === s.id);
          this.menuWasOpen = false;
          this.closeMenu();
          if (wasOpen) return;
          this.menuRow = s;
          const menu = this.$refs.rowMenu;
          menu.showPopover();
          this.$nextTick(() => { // once it shows this row's choice, for its size
            const at = button.getBoundingClientRect();
            const below = at.bottom + 4 + menu.offsetHeight <= window.innerHeight;
            menu.style.top = `${below ? at.bottom + 4 : at.top - 4 - menu.offsetHeight}px`;
            menu.style.left = `${Math.max(8, at.right - menu.offsetWidth)}px`;
          });
        },

        async flagCompetition(s) {
          this.closeMenu();
          const id = s.session ?? s.id;
          try {
            this.competitions[id] = await competitionApi(id, 'POST');
            this.refresh();
          } catch (err) {
            alert(`La séance n'a pas pu être marquée comme compétition (${err.message}).`);
          }
        },

        async unflagCompetition(s) {
          this.closeMenu();
          const id = s.session ?? s.id;
          const { name, url, ranking, file } = this.competitions[id];
          if ((name || url || ranking || file)
              && !confirm('Les informations de compétition de cette séance et son fichier de résultats seront supprimés. Continuer ?')) return;
          try {
            await competitionApi(id, 'DELETE');
            delete this.competitions[id];
            this.refresh();
          } catch (err) {
            alert(`La compétition n'a pas pu être retirée (${err.message}).`);
          }
        },

        openDetails(s) {
          const saved = this.competitionOf(s);
          const { name, url, ranking } = saved;
          const editing = { name: !name, url: !url, ranking: !ranking };
          const title = `${s.label} · ${s.show.date}${s.city ? ` · ${s.city}` : ''}`;
          this.details = {
            id: s.session ?? s.id, title, name, url, ranking, editing, saved, busy: '', error: '',
            urlFrom: saved.competition, urlTyped: false, search: { open: false, typed: false, active: -1 },
          };
          this.$nextTick(() => this.$refs.details.showModal());
        },

        editField(field) {
          this.details.editing[field] = true;
          this.$nextTick(() => document.getElementById(`competition-${field}`).select()); // focuses it too
        },

        // Picking a competition changes the texts without any input showing.
        canSave() {
          const d = this.details;
          return COMPETITION_FIELDS.some((f) => d.editing[f] || d[f] !== d.saved[f]);
        },

        // Every competition once, by name, whatever the number of sessions.
        knownCompetitions() {
          const named = Object.values(this.competitions).filter((c) => c.competition);
          return [...new Map(named.map((c) => [c.competition, c])).values()]
            .sort((a, b) => a.name.localeCompare(b.name, 'fr'));
        },

        // All of them until something is typed: the name being changed would hide the others.
        competitionMatches() {
          const { name, search } = this.details;
          const words = search.typed ? plain(name).split(/\s+/) : [];
          return this.knownCompetitions().filter((c) => words.every((word) => plain(c.name).includes(word)));
        },

        isNewName() {
          const { name } = this.details;
          return Boolean(name.trim()) && !this.knownCompetitions().some((c) => sameName(c.name, name));
        },

        openSearch(typed) {
          const { search } = this.details;
          if (search.open && !typed) return;
          Object.assign(search, { open: true, typed, active: -1 });
        },

        searchKey(event) {
          const { search } = this.details;
          const matches = this.competitionMatches();
          if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            event.preventDefault();
            if (!search.open) this.openSearch(false);
            else if (matches.length) {
              const step = event.key === 'ArrowDown' ? 1 : -1;
              search.active = search.active < 0 && step < 0 ? matches.length - 1
                : (search.active + step + matches.length) % matches.length;
            }
            this.$nextTick(() => document.getElementById(`competition-option-${search.active}`)
              ?.scrollIntoView({ block: 'nearest' }));
          } else if (event.key === 'Enter' && search.open && matches[search.active]) {
            event.preventDefault(); // or it would save
            this.pickCompetition(matches[search.active]);
          } else if (event.key === 'Escape' && search.open) {
            event.preventDefault(); // or it would close the popup
            search.open = false;
          }
        },

        pickCompetition(c) {
          const d = this.details;
          const popup = this.$refs.details; // the option picked, which $refs starts from, goes
          d.search.open = false;
          d.name = c.name;
          d.editing.name = false;
          this.takeUrl(c);
          this.$nextTick(() => popup.querySelector('.field-pen')?.focus());
        },

        // The website goes with the competition; one just typed only fills a gap.
        takeUrl(c) {
          const d = this.details;
          if (d.urlFrom === c.competition || (d.urlTyped && !c.url)) return;
          Object.assign(d, { url: c.url, urlFrom: c.competition, urlTyped: false });
          d.editing.url = !c.url;
        },

        /* Once the name is typed: an existing one is that competition, as if
         * picked. A new one replaces the name of a competition only this
         * session has, whose website stays; otherwise it is another one. */
        settleName() {
          const d = this.details;
          if (!d) return; // the popup closed with the input focused
          d.search.open = false;
          const known = this.knownCompetitions().find((c) => sameName(c.name, d.name));
          if (known) return this.takeUrl(known);
          const uses = Object.values(this.competitions).filter((c) => c.competition === d.urlFrom).length;
          if (!d.name.trim() || !d.urlFrom || d.urlTyped || (d.urlFrom === d.saved.competition && uses === 1)) return;
          Object.assign(d, { url: '', urlFrom: null });
          d.editing.url = true;
        },

        /* Run one of the popup's requests, `busy` saying what it is. True when
         * it went through; the texts being typed are left alone. */
        async changeDetails(busy, method, path, options) {
          const details = this.details; // the popup may be closed meanwhile
          details.busy = busy;
          details.error = '';
          try {
            const saved = await competitionApi(details.id, method, path, options);
            details.saved = this.competitions[details.id] = saved;
            // The name and website are common to every session of the competition.
            for (const other of Object.values(this.competitions)) {
              if (saved.competition && other.competition === saved.competition) {
                Object.assign(other, { name: saved.name, url: saved.url });
              }
            }
            return true;
          } catch (err) {
            details.error = err.message;
            return false;
          } finally {
            details.busy = '';
          }
        },

        async saveDetails() {
          this.settleName(); // Enter saves without leaving the input
          const details = this.details;
          const { name, url, ranking } = details;
          const saved = await this.changeDetails('Enregistrement…', 'PUT', '', {
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name, url, ranking }),
          });
          if (saved && this.details === details) this.$refs.details.close();
        },

        fileUrl() {
          return `/api/sessions/${this.details.id}/competition/file?v=${this.details.saved.file.version}`;
        },

        async uploadFile(input) {
          const [file] = input.files;
          input.value = ''; // so picking the same file again counts as a change
          if (!file) return;
          if (file.size > MAX_RESULTS_BYTES) {
            this.details.error = 'Le fichier dépasse 10 Mo.';
            return;
          }
          const body = new FormData();
          body.append('file', file);
          await this.changeDetails('Envoi du fichier…', 'POST', '/file', { body });
        },

        async deleteFile() {
          if (!confirm('Supprimer le fichier de résultats ?')) return;
          await this.changeDetails('Suppression…', 'DELETE', '/file');
        },

        /* ---------- one session's route ---------- */
        rowClick(event, s) {
          if (s.lat == null || event.target.closest('a, button')) return;
          if (this.route && this.route.id === s.id) return this.closeRoute();
          this.showRoute(s);
        },

        async showRoute(s) {
          if (!this.route) {
            viewBeforeRoute = { center: map.getCenter(), zoom: map.getZoom() };
            markers.clearLayers();
          }
          routeLayer.clearLayers();
          const title = `${s.label} · ${s.show.date}${s.show.city ? ` · ${s.show.city}` : ''}`;
          this.route = { id: s.id, title, note: 'Chargement du parcours…' };
          let lines = routeCache.get(s.id);
          if (!lines) {
            try {
              const response = await fetch(s.parent
                ? `/api/sessions/${s.session}/route.json?leg=${s.leg}` : `/api/sessions/${s.id}/route.json`);
              if (response.status === 401) return toLogin();
              const body = await response.json().catch(() => ({}));
              if (!response.ok) throw new Error(body.message || `HTTP ${response.status}`);
              lines = body.segments;
              routeCache.set(s.id, lines);
            } catch (err) {
              if (this.route && this.route.id === s.id) this.route.note = `Parcours indisponible (${err.message})`;
              return;
            }
          }
          if (!this.route || this.route.id !== s.id) return; // closed or replaced meanwhile
          this.route.note = lines.length ? '' : 'Pas de trace GPS pour cette séance';
          this.drawRoute(lines, s);
        },

        drawRoute(lines, s) {
          if (!lines.length) {
            // No track: at least the start point the dots came from.
            L.circleMarker([s.lat, s.lon], { radius: 7, color: '#2f6fed', weight: 2, fillOpacity: 0.35 })
              .addTo(routeLayer);
            this.moveMap(() => map.setView([s.lat, s.lon], Math.max(map.getZoom(), 13), { animate: false }));
            return;
          }
          lines.forEach((line) => {
            // A white casing under the line keeps it readable on any background.
            L.polyline(line, { color: '#fff', weight: 7, opacity: 0.9 }).addTo(routeLayer);
            L.polyline(line, { color: '#2f6fed', weight: 4 }).addTo(routeLayer);
          });
          new RouteArrows(lines).addTo(routeLayer);
          const first = lines[0][0];
          const lastLine = lines[lines.length - 1];
          const last = lastLine[lastLine.length - 1];
          L.circleMarker(last, { radius: 6, color: '#fff', weight: 2, fillColor: '#d92d20', fillOpacity: 1 })
            .bindTooltip('Arrivée').addTo(routeLayer);
          L.circleMarker(first, { radius: 6, color: '#fff', weight: 2, fillColor: '#12b76a', fillOpacity: 1 })
            .bindTooltip('Départ').addTo(routeLayer);
          this.moveMap(() => map.fitBounds(routeLayer.getBounds().pad(0.1), { animate: false }));
        },

        closeRoute() {
          if (!this.route) return;
          this.route = null;
          routeLayer.clearLayers();
          this.drawMarkers(this.results.points);
          if (viewBeforeRoute) {
            const { center, zoom } = viewBeforeRoute;
            this.moveMap(() => map.setView(center, zoom, { animate: false }));
            viewBeforeRoute = null;
          }
        },
      };
    });
  });
})();
