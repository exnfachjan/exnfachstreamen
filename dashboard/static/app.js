// exnfachstreamen control room
// Copyright (c) 2026 exnfachjan. Apache-2.0 with the Commons Clause, see LICENSE.
//
// One page, hash routes: #/<view>. Everything user-supplied (scene names,
// Twitch labels, overlay names) goes into the DOM as textContent, never as
// HTML.

const $ = id => document.getElementById(id);
const VIEWS = ['control', 'outputs', 'brb', 'alerts', 'account', 'about', 'more'];

const S = {
  me: null,          // /api/me
  view: 'control',
  status: null,      // last /api/status
  samples: [],       // {t, kbps, brb} for the uplink trace
  keyShown: false,
  conn: null,
  playerFilled: false,
};

// ------------------------------------------------------------------ util ---

let toastTimer;
function toast(msg, err = false) {
  const t = $('toast');
  t.textContent = msg;
  t.className = 'show' + (err ? ' err' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = err ? 'err' : ''; }, 3200);
}

async function api(method, url, body, isForm) {
  const opts = { method, headers: {} };
  if (body !== undefined) {
    if (isForm) opts.body = body;
    else { opts.body = JSON.stringify(body); opts.headers['Content-Type'] = 'application/json'; }
  }
  const r = await fetch(url, opts);
  if (r.status === 401) { location.href = '/login'; throw new Error('signed out'); }
  let data = {};
  try { data = await r.json(); } catch { /* empty body */ }
  if (!r.ok) throw new Error(data.detail || r.statusText);
  return data;
}
const tapi = (method, path, body, isForm) => api(method, `/api${path}`, body, isForm);
const fail = e => toast(e.message, true);

function el(tag, attrs = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === 'class') n.className = v;
    else if (k === 'text') n.textContent = v;
    else if (k.startsWith('on')) n.addEventListener(k.slice(2), v);
    else if (v !== false && v != null) n.setAttribute(k, v === true ? '' : v);
  }
  for (const k of kids) if (k != null) n.append(k);
  return n;
}

function hms(ms) {
  const t = Math.max(0, Math.floor((ms || 0) / 1000));
  const h = Math.floor(t / 3600), m = Math.floor(t / 60) % 60, s = t % 60;
  const p = n => String(n).padStart(2, '0');
  return h ? `${h}:${p(m)}:${p(s)}` : `${m}:${p(s)}`;
}

async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(text); return true; }
  } catch { /* fall back */ }
  const ta = el('textarea', { readonly: true, style: 'position:fixed;opacity:0' });
  ta.value = text; document.body.append(ta); ta.select();
  let ok = false; try { ok = document.execCommand('copy'); } catch { /* ignore */ }
  ta.remove(); return ok;
}

document.addEventListener('click', async ev => {
  const c = ev.target.closest('code.copy');
  if (!c || !c.dataset.copy) return;
  if (await copyText(c.dataset.copy)) {
    c.classList.add('done'); setTimeout(() => c.classList.remove('done'), 900); toast('Copied');
  } else toast('Could not copy, select the text by hand', true);
});

// ---------------------------------------------------------------- routing ---

const href = view => `#/${view}`;

function route() {
  const view = location.hash.split('/')[1];
  S.view = VIEWS.includes(view) ? view : 'control';
  if (location.hash !== href(S.view)) history.replaceState(null, '', href(S.view));
  render();
}

function render() {
  document.querySelectorAll('[data-section]').forEach(s => { s.hidden = s.dataset.section !== S.view; });
  document.querySelectorAll('[data-view]').forEach(a => {
    a.href = href(a.dataset.view);
    if (a.dataset.view === S.view) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
  });
  // "More" tab stays lit for the views it holds.
  const more = document.querySelector('.tabbar [data-view=more]');
  if (['alerts', 'account', 'about'].includes(S.view)) more.setAttribute('aria-current', 'page');

  ({ control: loadControl, outputs: loadOutputs, brb: loadBrb, alerts: loadAlerts,
     account: loadAccount, about: loadAbout, more: renderMore }[S.view] || (() => {}))();
}

// ---------------------------------------------------------- control room ---

function setLamp(n, cls) { n.className = n.className.replace(/\b(live|brb)\b/g, '').trim() + (cls ? ' ' + cls : ''); }

async function loadControl() { await pollStatus(); pollLog(); }

// ------------------------------------------------------------- live log ---

const LOG_MAX = 600;
const clock = ts => new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });

async function pollLog() {
  if (S.view !== 'control' || S.logBusy) return;
  S.logBusy = true;
  try {
    const r = await tapi('GET', `/log?since=${S.logSeq || 0}`);
    const body = $('log-body');
    if (r.seq < (S.logSeq || 0)) { body.replaceChildren(); S.logSeq = 0; }   // dashboard restarted
    S.logSeq = r.seq;
    const stick = body.scrollHeight - body.scrollTop - body.clientHeight < 32;
    body.querySelector('.empty')?.remove();
    body.append(...r.lines.map(l => el('div', { class: `log-line ${l.level} ${l.src === 'panel' ? 'panel' : ''}` },
      el('span', { class: 't', text: clock(l.ts) }),
      el('span', { class: 's', text: l.src, title: l.src }),
      el('span', { class: 'x', text: l.text }))));
    while (body.childElementCount > LOG_MAX) body.firstElementChild.remove();
    if (!body.childElementCount) body.append(el('div', { class: 'empty', text: 'Nothing yet. Lines appear here as they happen' }));
    if (stick || r.lines.length === body.childElementCount) body.scrollTop = body.scrollHeight;

    // ffmpeg's running status, only while it is fresh (stream on).
    const now = Date.now() / 1000;
    $('log-stats').replaceChildren(...Object.entries(r.stats).filter(([, v]) => now - v.ts < 10).map(([src, v]) => {
      const m = /speed (\d+(?:\.\d+)?)x/.exec(v.text), slow = m && parseFloat(m[1]) < 0.95;
      return el('div', { class: 'st' + (slow ? ' bad' : ''), title: slow ? 'Below 1.0x: this hop runs slower than real time and viewers buffer' : '' },
        el('span', { class: 's', text: src }), el('span', { class: 'v', text: v.text }));
    }));
  } catch { /* the next poll tries again */ } finally { S.logBusy = false; }
}
$('log-copy').onclick = () => {
  // Plain text, one line per entry; secrets are already redacted server-side.
  const stats = [...$('log-stats').children].map(n => `# ${n.textContent}`);
  const lines = [...$('log-body').querySelectorAll('.log-line')].map(n =>
    [...n.children].map(c => c.textContent).join('  '));
  if (!lines.length) return toast('Nothing to copy yet', true);
  copyText([...stats, ...lines].join('\n')).then(ok => ok
    ? toast(`${lines.length} lines copied`) : toast('Could not copy, select the text by hand', true));
};
$('log-clear').onclick = () => $('log-body').replaceChildren(el('div', { class: 'empty', text: 'Cleared. New lines appear here' }));

async function pollStatus() {
  let s;
  try { s = await tapi('GET', '/status'); } catch { return; }
  S.status = s;
  const o = s.obs, sc = s.scenes, ing = s.ingest;
  const onBrb = !!(sc && sc.current === 'BRB');

  // Three states, not two: OBS happily pushing to Twitch while viewers watch
  // the BRB screen must not look like a healthy stream.
  let state = 'off', word = 'Off air', clock = 'Not streaming';
  if (!o) { word = 'OBS not reachable'; clock = 'Starting up, or the container is down'; }
  else if (o.streaming) {
    const degraded = onBrb || !ing.online;
    state = degraded ? 'brb' : 'live';
    word = degraded ? 'On air · BRB' : 'On air';
    clock = `${hms(o.duration_ms)} on air` + (degraded ? (ing.online ? ' · on BRB' : ' · camera offline') : '');
  }
  const w = $('onair-word'); w.textContent = word; w.className = 'word ' + state;
  $('onair-clock').textContent = clock;
  for (const id of ['onair-tally', 'brand-tally', 'top-tally']) setLamp($(id), state === 'off' ? '' : state);
  $('start').hidden = !!(o && o.streaming); $('stop').hidden = !(o && o.streaming);
  $('start').disabled = $('stop').disabled = !o;

  const mv = (id, text, cls = '') => { const n = $(id); n.textContent = text; n.className = 'v ' + cls; };
  mv('m-ingest', ing.online ? 'Sending' : 'Offline', ing.online ? 'ok' : 'dim');
  mv('m-bitrate', ing.online ? `${(ing.bitrate_kbps / 1000).toFixed(1)} Mb/s` : '–', ing.online ? '' : 'dim');
  mv('m-links', ing.online ? String(ing.peers || 1) : '–', ing.online ? '' : 'dim');
  mv('m-rtt', ing.online && ing.rtt_ms != null ? `${Math.round(ing.rtt_ms)} ms` : '–', ing.online ? '' : 'dim');
  mv('m-dropped', o && o.total_frames ? `${o.dropped_frames}` : '–',
     o && o.total_frames && o.dropped_frames / o.total_frames > 0.01 ? 'bad' : (o && o.total_frames ? '' : 'dim'));

  const mute = $('mute');
  mute.disabled = ing.muted == null;
  mute.textContent = ing.muted ? 'Unmute camera audio' : 'Mute camera audio';

  const now = Date.now();
  S.samples.push({ t: now, kbps: ing.online ? ing.bitrate_kbps : 0, brb: onBrb });
  while (S.samples.length && now - S.samples[0].t > 125000) S.samples.shift();
  drawTrace();

  renderScenes(s);
  renderFailover(s.failover_enabled);
  renderLiveScenes(s.live_scenes || []);
}

function drawTrace() {
  const c = $('trace');
  if (!c || c.offsetParent === null) return;
  const ctx = c.getContext('2d'), dpr = devicePixelRatio || 1;
  const W = c.clientWidth, H = c.clientHeight;
  c.width = W * dpr; c.height = H * dpr; ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, W, H);
  const span = 120000, now = Date.now(), padL = 48, padB = 20, padT = 8;
  const pw = W - padL, ph = H - padB - padT;
  const pts = S.samples.filter(p => now - p.t <= span);
  const peak = Math.max(2000, ...pts.map(p => p.kbps));
  const step = peak > 12000 ? 5000 : peak > 6000 ? 2000 : 1000;
  const top = Math.ceil(peak * 1.1 / step) * step;
  const x = t => padL + pw - (now - t) / span * pw;
  const y = k => padT + ph - (k / top) * ph;

  // BRB stretches, hatched: the stream was on air but showing the BRB screen.
  ctx.fillStyle = hatch(ctx);
  for (let i = 0; i < pts.length; i++) {
    if (!pts[i].brb) continue;
    const x0 = Math.max(padL, x(pts[i].t));
    const x1 = i + 1 < pts.length ? x(pts[i + 1].t) : padL + pw;
    ctx.fillRect(x0, padT, Math.max(1, x1 - x0), ph);
  }

  // Grid and labels, muted mono.
  ctx.font = '11px ui-monospace, Consolas, monospace';
  ctx.textBaseline = 'middle'; ctx.textAlign = 'right';
  for (let k = 0; k <= top; k += step) {
    const yy = Math.round(y(k)) + .5;
    ctx.strokeStyle = 'rgba(238,240,245,.06)'; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(padL, yy); ctx.lineTo(W, yy); ctx.stroke();
    ctx.fillStyle = '#7a8296'; ctx.fillText(`${k / 1000}`, padL - 12, yy);
  }
  ctx.textAlign = 'left'; ctx.fillText('Mb/s', 0, padT + 4);
  ctx.textBaseline = 'alphabetic';
  for (const [s, label] of [[120, '2 min'], [60, '1 min'], [0, 'now']]) {
    ctx.textAlign = s === 0 ? 'right' : s === 120 ? 'left' : 'center';
    ctx.fillText(label, padL + pw - s / 120 * pw, H - 4);
  }

  if (pts.length < 2) return;
  // The trace: smooth line, a faint fill under it.
  const path = new Path2D();
  pts.forEach((p, i) => {
    const px = x(p.t), py = y(p.kbps);
    if (!i) { path.moveTo(px, py); return; }
    const q = pts[i - 1], qx = x(q.t), qy = y(q.kbps), mx = (qx + px) / 2;
    path.bezierCurveTo(mx, qy, mx, py, px, py);
  });
  const fill = new Path2D(path);
  fill.lineTo(x(pts[pts.length - 1].t), padT + ph); fill.lineTo(x(pts[0].t), padT + ph); fill.closePath();
  const g = ctx.createLinearGradient(0, padT, 0, padT + ph);
  g.addColorStop(0, 'rgba(124,183,255,.20)'); g.addColorStop(1, 'rgba(124,183,255,0)');
  ctx.fillStyle = g; ctx.fill(fill);
  ctx.strokeStyle = '#7cb7ff'; ctx.lineWidth = 2; ctx.lineJoin = 'round'; ctx.stroke(path);
  const last = pts[pts.length - 1];
  ctx.fillStyle = '#7cb7ff'; ctx.beginPath(); ctx.arc(x(last.t), y(last.kbps), 3, 0, Math.PI * 2); ctx.fill();
}
addEventListener('resize', drawTrace);

let hatchPattern;
function hatch(ctx) {
  if (hatchPattern) return hatchPattern;
  const t = document.createElement('canvas'); t.width = t.height = 6;
  const c = t.getContext('2d');
  c.fillStyle = 'rgba(232,179,57,.06)'; c.fillRect(0, 0, 6, 6);
  c.strokeStyle = 'rgba(232,179,57,.35)'; c.lineWidth = 1;
  c.beginPath(); c.moveTo(0, 6); c.lineTo(6, 0); c.moveTo(-1, 1); c.lineTo(1, -1); c.moveTo(5, 7); c.lineTo(7, 5); c.stroke();
  hatchPattern = ctx.createPattern(t, 'repeat');
  return hatchPattern;
}

function renderScenes(s) {
  const box = $('scenes');
  if (!s.scenes) { box.replaceChildren(el('div', { class: 'empty', text: 'Waiting for OBS' })); return; }
  const live = s.live_scenes || [];
  // Alerts is a container nested into every scene, not something to cut to.
  box.replaceChildren(...s.scenes.all.filter(n => n !== 'Alerts').map(name => {
    const on = name === s.scenes.current, isLive = live.includes(name);
    return el('button', {
      class: 'scene' + (on ? ' on' : ''),
      title: isLive ? 'Live scene: Auto-BRB leaves it when the camera drops and comes back'
        : name === 'BRB' ? 'The BRB screen' : 'Manual scene: Auto-BRB stays out of the way while it is on',
      onclick: () => tapi('POST', '/scene', { name }).then(pollStatus).catch(fail),
    }, isLive ? el('span', { class: 'tally live' }) : null, name);
  }));
}

function renderFailover(on) {
  const b = $('failover');
  b.setAttribute('aria-checked', String(on));
  $('failover-warn').hidden = on;
}
$('failover').onclick = () => {
  const next = $('failover').getAttribute('aria-checked') !== 'true';
  if (!next && !confirm('Pause Auto-BRB?\n\nScenes stay where you put them, which is what you want while '
      + 'building a layout. While paused there is no failsafe: if the camera drops during a live '
      + 'stream, viewers see a frozen picture.')) return;
  tapi('POST', '/failover', { enabled: next })
    .then(r => { renderFailover(r.failover_enabled);
                 toast(r.failover_enabled ? 'Auto-BRB is on' : 'Auto-BRB paused, turn it back on before going live'); })
    .catch(fail);
};

function renderLiveScenes(live) {
  $('live-scenes').replaceChildren(...live.map(name => el('div', { class: 'row' },
    el('span', { class: 'tally live' }), el('span', { class: 'grow', text: name }),
    name === 'LIVE' ? el('span', { class: 'role-pill', text: 'fallback' })
      : el('button', { class: 'btn-sm btn-quiet', text: 'Remove',
          title: 'Stops counting as a live scene. The scene stays in OBS.',
          onclick: () => {
            if (!confirm(`Stop using "${name}" as a live scene?\n\nThe scene and its layout stay in OBS.`)) return;
            tapi('DELETE', `/live-scenes/${encodeURIComponent(name)}`)
              .then(() => { toast(`${name} is no longer a live scene`); pollStatus(); }).catch(fail);
          } }))));
}

$('live-scene-add').onclick = () => {
  const name = $('live-scene-name').value.trim();
  if (!name) return toast('Name the scene first', true);
  tapi('POST', '/live-scenes', { name })
    .then(() => { $('live-scene-name').value = ''; toast(`${name} added, arrange it in OBS`); pollStatus(); })
    .catch(fail);
};
$('start').onclick = () => {
  // The server waits until OBS really streams (up to 8 s) or reports why not.
  const b = $('start'), label = b.lastChild.textContent;
  b.disabled = true; b.lastChild.textContent = 'Starting…';
  tapi('POST', '/stream/start').then(() => toast('Stream started')).catch(fail)
    .finally(() => { b.disabled = false; b.lastChild.textContent = label; pollStatus(); pollLog(); });
};
$('stop').onclick = () => {
  if (confirm('Stop the stream?')) tapi('POST', '/stream/stop').then(() => { toast('Stream stopped'); pollStatus(); }).catch(fail);
};
$('fix').onclick = () => tapi('POST', '/ingest/fix').then(() => toast('Camera source restarted')).catch(fail);
$('mute').onclick = () => tapi('POST', '/ingest/mute')
  .then(r => { toast(r.muted ? 'Camera audio muted' : 'Camera audio on'); pollStatus(); }).catch(fail);

// --------------------------------------------------------------- outputs ---

async function loadOutputs() {
  try {
    if (!S.conn) S.conn = await tapi('GET', '/connection');
    renderConn();
  } catch (e) { fail(e); }
  loadChannels();
}

function renderConn() {
  const c = S.conn, mask = u => u.split(c.key).join('•'.repeat(12));
  for (const k of ['srtla', 'srt', 'rtmp']) {
    const n = $('url-' + k);
    n.textContent = S.keyShown ? c[k] : mask(c[k]);
    n.dataset.copy = c[k]; n.title = 'Click to copy';
  }
  $('url-rtmp-server').textContent = c.rtmp_server;
  $('show-key').textContent = S.keyShown ? 'Hide key' : 'Show key';
}
$('show-key').onclick = () => { S.keyShown = !S.keyShown; if (S.conn) renderConn(); };

async function loadChannels() {
  try {
    const r = await tapi('GET', '/twitch');
    const box = $('channels');
    if (!r.channels.length) { box.replaceChildren(el('div', { class: 'empty', text: 'No Twitch channel yet' })); return; }
    box.replaceChildren(...r.channels.map(ch => el('div', { class: 'row' },
      el('span', { class: 'grow', text: ch.name }),
      el('span', { class: 'role-pill', text: `key …${ch.key_tail}` }),
      el('button', { class: 'btn-sm btn-quiet', text: 'Remove', onclick: () => {
        if (!confirm(`Remove ${ch.name}? The stream stops going there right away.`)) return;
        tapi('DELETE', `/twitch/${ch.id}`).then(() => { toast(`${ch.name} removed`); loadChannels(); }).catch(fail);
      } }))));
  } catch (e) { fail(e); }
}
$('channel-add').onclick = () => {
  const name = $('channel-name').value.trim(), key = $('channel-key').value.trim();
  if (!name || !key) return toast('Label and stream key are both needed', true);
  tapi('POST', '/twitch', { name, key })
    .then(() => { $('channel-name').value = ''; $('channel-key').value = ''; toast(`${name} added`); loadChannels(); })
    .catch(fail);
};

// ---------------------------------------------------------------- alerts ---

function hostOf(url) { try { return new URL(url).host; } catch { return url.slice(0, 40); } }
const overlayDone = (r, msg) => { toast(r.applied === false ? r.warning : msg, r.applied === false); loadAlerts(); };

async function loadAlerts() {
  try {
    const r = await tapi('GET', '/overlays');
    if (r.canvas) $('overlay-sub').textContent =
      `Each one is stretched to the full canvas (${r.canvas[0]}×${r.canvas[1]}) and sits on top of every scene except Testbild`;
    const box = $('overlays');
    if (!r.overlays.length) { box.replaceChildren(el('div', { class: 'empty', text: 'No overlay yet' })); return; }
    box.replaceChildren(...r.overlays.map(o => el('div', { class: 'row' },
      el('button', { class: 'switch', role: 'switch', 'aria-checked': String(o.enabled),
                     'aria-label': `${o.name} on or off`, title: o.enabled ? 'Shown' : 'Hidden',
                     onclick: () => tapi('PATCH', `/overlays/${o.id}`, { enabled: !o.enabled })
                       .then(x => overlayDone(x, `${o.name} ${o.enabled ? 'hidden' : 'shown'}`)).catch(fail) }),
      el('span', { class: 'grow' }, o.name, ' ', el('span', { class: 'role-pill', text: hostOf(o.url) })),
      el('button', { class: 'btn-sm btn-quiet', text: 'Reload', title: 'Reload the page in OBS, e.g. after changing the overlay at its provider',
                     onclick: () => tapi('POST', `/overlays/${o.id}/refresh`).then(() => toast(`${o.name} reloaded`)).catch(fail) }),
      el('button', { class: 'btn-sm btn-quiet', text: 'Remove', onclick: () => {
        if (!confirm(`Remove ${o.name}? It disappears from the stream right away.`)) return;
        tapi('DELETE', `/overlays/${o.id}`).then(x => overlayDone(x, `${o.name} removed`)).catch(fail);
      } }))));
  } catch (e) { fail(e); }
}
$('overlay-add').onclick = () => {
  const name = $('overlay-name').value.trim(), url = $('overlay-url').value.trim();
  if (!name || !url) return toast('Name and URL are both needed', true);
  if (!/^https?:\/\//i.test(url)) return toast('The URL has to start with https://', true);
  tapi('POST', '/overlays', { name, url })
    .then(x => { $('overlay-name').value = ''; $('overlay-url').value = ''; overlayDone(x, `${name} added`); })
    .catch(fail);
};

// ------------------------------------------------------------------- BRB ---

async function loadBrb() {
  try {
    const p = await tapi('GET', '/brb-player');
    if (!S.playerFilled) {
      const set = (id, v) => { $(id).value = v; };
      set('p-mode', p.mode); set('p-channel', p.clips_channel); set('p-pick', p.clips_pick);
      set('p-range', p.clips_range); set('p-maxlen', String(p.clips_max_len)); set('p-lenmode', p.clips_len_mode);
      set('p-exclude', (p.clips_exclude || []).join(', ')); set('p-creators', (p.clips_creators || []).join(', '));
      $('p-info').checked = p.overlay_info; $('p-timer').checked = p.overlay_timer;
      $('p-shuffle').checked = p.shuffle; set('p-volume', p.volume);
      S.playerFilled = true;
    }
    clipsRows();
    renderPlayerState(p);
  } catch (e) { fail(e); }
  const s = S.status || await tapi('GET', '/status').catch(() => null);
  $('brb-current').textContent = s && s.brb_file ? `Current file: ${s.brb_file}` : 'No BRB media yet';
}

function clipsRows() {
  const on = $('p-mode').value === 'clips';
  document.querySelectorAll('[data-clips]').forEach(n => { n.hidden = !on; });
}
$('p-mode').onchange = clipsRows;

function renderPlayerState(p) {
  const c = p.clips || {};
  let t = '';
  if (p.mode === 'clips') {
    t = c.busy ? `Loading clips (${c.progress || '…'})`
      : `${c.count || 0} clips ready` + (c.candidates != null ? ` of ${c.candidates} matching` : '')
        + (c.updated ? `, updated ${c.updated}` : '');
    if (c.error) t += `. ${c.error}`;
    if (p.last_event) t += `. Last: ${p.last_event}`;
  }
  $('p-state').textContent = t;
}

$('p-save').onclick = () => tapi('POST', '/brb-player', {
  mode: $('p-mode').value, clips_channel: $('p-channel').value, clips_range: $('p-range').value,
  clips_pick: $('p-pick').value, clips_max_len: +$('p-maxlen').value, clips_len_mode: $('p-lenmode').value,
  clips_exclude: $('p-exclude').value, clips_creators: $('p-creators').value,
  overlay_info: $('p-info').checked, overlay_timer: $('p-timer').checked,
  shuffle: $('p-shuffle').checked, volume: +$('p-volume').value,
}).then(p => { toast('Clip settings saved'); renderPlayerState(p); }).catch(fail);
$('p-refresh').onclick = () => tapi('POST', '/brb-player/refresh').then(() => toast('Reloading clips')).catch(fail);

$('brb-upload').onclick = () => {
  const f = $('brb-file').files[0];
  if (!f) return toast('Choose a file first', true);
  const fd = new FormData(); fd.append('file', f);
  $('brb-upload').disabled = true;
  tapi('POST', '/brb', fd, true)
    .then(r => { toast(`BRB media is now ${r.file}`); $('brb-current').textContent = `Current file: ${r.file}`; })
    .catch(fail).finally(() => { $('brb-upload').disabled = false; });
};

// --------------------------------------------------------------- account ---

function loadAccount() {
  $('account-sub').textContent = `Signed in as ${S.me.user}`;
}

// ---------------------------------------------------------------- about ---

let ossLoaded = false;
async function loadAbout() {
  if (ossLoaded) return;
  try {
    const d = await api('GET', '/api/open-source');
    $('lic-title').textContent = d.project.name;
    $('lic-text').replaceChildren(...d.project.license_text.map(p => el('p', { text: p, style: 'margin:8px 0 0' })));
    $('oss').replaceChildren(...d.components.map(c => el('tr', {},
      el('td', {}, el('a', { href: c.url, target: '_blank', rel: 'noopener noreferrer', text: c.name })),
      el('td', { class: 'text-2', text: c.use }),
      el('td', { class: 'lic', text: c.license }))));
    ossLoaded = true;
  } catch (e) { fail(e); }
}

// ------------------------------------------------------------------ more ---

function renderMore() {
  let sec = document.querySelector('[data-section=more]');
  if (!sec) {
    sec = $('more-tpl').content.firstElementChild.cloneNode(true);
    document.querySelector('.main').append(sec);
  }
  sec.hidden = false;
  const links = [['alerts', 'i-alerts', 'Alerts'], ['account', 'i-user', 'Account'],
                 ['about', 'i-book', 'License & open source']];
  const icon = id => { const s = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    s.setAttribute('class', 'i'); const u = document.createElementNS('http://www.w3.org/2000/svg', 'use');
    u.setAttribute('href', '#' + id); s.append(u); return s; };
  const nav = sec.querySelector('#more-nav');
  nav.replaceChildren(...links.map(([v, ic, label]) => el('a', { href: href(v) }, icon(ic), label)));
  nav.append(el('a', { href: $('remote-obs').href, target: '_blank', rel: 'noopener' }, icon('i-monitor'), 'Remote OBS'));
}

// ------------------------------------------------------------------ boot ---

function logout() { api('POST', '/api/logout').finally(() => { location.href = '/login'; }); }
$('logout').onclick = logout; $('logout-2').onclick = logout;

async function reloadMe() {
  S.me = await api('GET', '/api/me');
  $('who').textContent = S.me.user;
  route();
}

addEventListener('hashchange', route);

reloadMe().then(() => {
  // Every view: the tally lamps in the sidebar/top bar and the uplink history
  // stay current wherever you are.
  setInterval(() => { if (!document.hidden) { pollStatus(); pollLog(); } }, 2000);
  setInterval(() => { if (S.view === 'brb' && !document.hidden) loadBrb(); }, 5000);
}).catch(() => {});
