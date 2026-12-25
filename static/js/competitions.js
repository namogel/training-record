/* Competitions: each one with every time it was done.
 *
 * Reads the explorer's data, which has every session and the details of those
 * flagged as competitions. Only the names and websites are edited here,
 * for every participation at once; the rest is in the explorer's popup.
 */
(function () {
  'use strict';

  const pad = (n) => String(n).padStart(2, '0');
  const collator = new Intl.Collator('fr');
  const dayFormat = new Intl.DateTimeFormat('fr', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' });
  const plain = (text) => text.normalize('NFD').replace(/\p{M}/gu, '').toLowerCase().trim();
  const sameName = (a, b) => a.trim().toLowerCase() === b.trim().toLowerCase();
  const plural = (n, word) => `${n} ${word}${n > 1 ? 's' : ''}`;

  function hms(seconds) {
    seconds = Math.floor(seconds);
    const h = Math.floor(seconds / 3600), m = Math.floor(seconds % 3600 / 60), s = seconds % 60;
    return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
  }
  function pace(kmh) {
    const seconds = Math.round(3600 / kmh);
    return `${Math.floor(seconds / 60)}:${pad(seconds % 60)}`;
  }

  // The explorer's sport colours: same palette, given out by number of sessions.
  const PALETTE = ['#2a78d6', '#eb6834', '#1baf7a', '#eda100', '#e87ba4', '#008300', '#4a3aa7', '#e34948'];
  const OTHER_COLOR = '#a3a29b';
  function sportColors(sessions, labels) {
    const counts = new Map();
    for (const s of sessions) counts.set(s.sport, (counts.get(s.sport) || 0) + 1);
    const ranked = [...counts]
      .sort((a, b) => b[1] - a[1] || collator.compare(labels[a[0]] || '', labels[b[0]] || ''));
    const coloured = ranked.length <= PALETTE.length ? ranked.length : PALETTE.length - 1;
    return new Map(ranked.map(([sport], i) => [sport, i < coloured ? PALETTE[i] : OTHER_COLOR]));
  }

  /* A flagged session with its competition's details, formatted for its row. */
  function participation(s, details, data, colors) {
    const place = data.places[s.place];
    const label = (sport) => data.sports[sport] || sport;
    return {
      ...s,
      ...details, // competition, name, url, ranking, file
      label: label(s.sport),
      color: colors.get(s.sport),
      fileUrl: details.file && `/api/sessions/${s.id}/competition/file?v=${details.file.version}`,
      show: {
        date: dayFormat.format(new Date(s.date)),
        duration: hms(s.duration),
        distance: s.distance ? (s.distance / 1000).toFixed(2) : '—',
        speed: !s.speed ? '—' : s.pace ? pace(s.speed) : s.speed.toFixed(1),
        ascent: s.ascent ? s.ascent.toFixed(0) : '—',
        place: place ? [place.city, place.departement].filter(Boolean).join(', ') : '',
        legs: s.legs.map((leg) => `${label(leg.sport)} ${hms(leg.duration)}`).join('\n'),
      },
    };
  }

  async function put(url, values) {
    const response = await fetch(url, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(values),
    });
    if (response.status === 401) toLogin();
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(body.message || `HTTP ${response.status}`);
    return body.competition;
  }

  function toLogin() {
    location.href = `/login?${new URLSearchParams({ next: location.pathname })}`;
  }

  const ORDERS = {
    date: (a, b) => b.participations[0].ts - a.participations[0].ts,
    // Those without a name last.
    name: (a, b) => !a.name - !b.name || collator.compare(a.name, b.name) || ORDERS.date(a, b),
    count: (a, b) => b.participations.length - a.participations.length || ORDERS.date(a, b),
  };

  window.competitions = (urls) => ({
    ready: false,
    error: '',
    all: [], // every participation, newest first
    sportChips: [],
    search: '',
    sports: [],
    order: 'date',
    // The competition being changed: { key: its group's, name, url, busy, error }.
    edit: null,

    async init() {
      try {
        const response = await fetch(urls.data);
        if (response.status === 401) return toLogin();
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const data = await response.json();
        const colors = sportColors(data.sessions, data.sports);
        this.all = data.sessions
          .filter((s) => data.competitions[s.id])
          .map((s) => participation(s, data.competitions[s.id], data, colors));
        const counts = Map.groupBy(this.all, (p) => p.sport);
        this.sportChips = [...counts]
          .map(([code, rows]) => ({ code, label: rows[0].label, count: rows.length }))
          .sort((a, b) => b.count - a.count || collator.compare(a.label, b.label));
        this.ready = true;
      } catch (error) {
        console.error(error);
        this.error = 'Impossible de charger les compétitions. Rechargez la page pour réessayer.';
      }
    },

    toggleSport(code) {
      this.sports = this.sports.includes(code) ? this.sports.filter((s) => s !== code) : [...this.sports, code];
    },

    /* The participations the filters keep, by competition. One without a name
     * yet stands alone: nothing tells which others are the same. */
    groups() {
      const words = plain(this.search).split(/\s+/);
      const kept = this.all.filter((p) => (!this.sports.length || this.sports.includes(p.sport))
        && words.every((word) => plain(`${p.name} ${p.show.place}`).includes(word)));
      return [...Map.groupBy(kept, (p) => p.competition ?? `session-${p.id}`)]
        .map(([key, participations]) => ({
          key, participations, name: participations[0].name, url: participations[0].url,
        }))
        .sort(ORDERS[this.order]);
    },

    /* ---------- changing a name and website ---------- */
    startEdit(group) {
      this.edit = { key: group.key, name: group.name, url: group.url, busy: false, error: '' };
      this.$nextTick(() => document.getElementById('comp-name-input').select()); // focuses it too
    },

    // The other competition that already has the name typed.
    joined() {
      return this.edit && this.all.find((p) => p.competition && p.competition !== this.edit.key
        && sameName(p.name, this.edit.name));
    },

    async saveEdit() {
      const { edit } = this;
      const name = edit.name.trim(), url = edit.url.trim();
      if (!name || edit.busy) return;
      const rows = this.all.filter((p) => (p.competition ?? `session-${p.id}`) === edit.key);
      if (name === rows[0].name && url === rows[0].url) {
        this.edit = null;
        return;
      }
      edit.busy = true;
      edit.error = '';
      try {
        // Without a competition yet, it is the session's details that get one.
        const saved = rows[0].competition
          ? await put(`/api/competitions/${rows[0].competition}`, { name, url })
          : await put(`/api/sessions/${rows[0].id}/competition`,
            { name, url: url || this.joined()?.url || '', ranking: rows[0].ranking });
        const common = { competition: saved.competition, name: saved.name, url: saved.url };
        for (const p of this.all) {
          if (rows.includes(p) || p.competition === common.competition) Object.assign(p, common);
        }
        if (this.edit === edit) this.edit = null;
      } catch (error) {
        edit.error = error.message;
      } finally {
        edit.busy = false;
      }
    },

    countText() {
      const groups = this.groups();
      const participations = groups.reduce((n, g) => n + g.participations.length, 0);
      return `${plural(groups.length, 'compétition')} · ${plural(participations, 'participation')}`;
    },
  });
})();
