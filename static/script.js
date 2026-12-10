'use strict';

const $ = (id) => document.getElementById(id);
const ACTIVE = ['queued', 'extracting', 'transcribing', 'summarizing'];
const MAX_BYTES = Number(document.body.dataset.maxMb) * 1024 * 1024;
const HEADERS = { 'X-Requested-With': 'fetch' };

let file = null;        // the chosen File
let mediaUrl = null;    // object URL for playback
let upload = null;      // XMLHttpRequest while uploading
let job = null;         // latest server snapshot
let timer = null;       // next poll
let run = 0;            // bumps on reset so late responses are ignored
let drawn = '';         // what the results area currently shows
let notesShown = false; // switch to the Notes tab only once

/* ---------- small helpers ---------- */

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

// Storage can be blocked; the app works without it.
const store = {
  get(area, key) { try { return window[area].getItem(key); } catch { return null; } },
  set(area, key, value) {
    try { value === null ? window[area].removeItem(key) : window[area].setItem(key, value); } catch { /* ignore */ }
  },
};

function clock(seconds) {
  const s = Math.floor(seconds);
  const h = Math.floor(s / 3600);
  const m = Math.floor(s / 60) % 60;
  const two = (n) => String(n).padStart(2, '0');
  return h ? `${h}:${two(m)}:${two(s % 60)}` : `${m}:${two(s % 60)}`;
}

function size(bytes) {
  return bytes < 1024 * 1024 ? `${Math.max(1, Math.round(bytes / 1024))} KB` : `${(bytes / 1048576).toFixed(1)} MB`;
}

/* ---------- theme ---------- */

const systemDark = window.matchMedia('(prefers-color-scheme: dark)');
const isDark = () => (document.documentElement.dataset.theme || (systemDark.matches ? 'dark' : 'light')) === 'dark';
const labelTheme = () => { $('themeToggle').textContent = isDark() ? 'Light mode' : 'Dark mode'; };

$('themeToggle').addEventListener('click', () => {
  const theme = isDark() ? 'light' : 'dark';
  document.documentElement.dataset.theme = theme;
  store.set('localStorage', 'theme', theme);
  labelTheme();
});
systemDark.addEventListener('change', labelTheme);
labelTheme();

/* ---------- choosing a file ---------- */

function showFormError(message) {
  $('formError').textContent = message || '';
  $('formError').hidden = !message;
}

function choose(next) {
  showFormError('');
  const allowed = $('fileInput').accept.split(',');
  let problem = '';
  if (next) {
    const dot = next.name.lastIndexOf('.');
    if (dot < 0 || !allowed.includes(next.name.slice(dot).toLowerCase())) problem = 'That file type isn’t supported. Choose a video or audio file.';
    else if (next.size === 0) problem = 'That file is empty.';
    else if (next.size > MAX_BYTES) problem = `That file is ${size(next.size)}. The limit is ${document.body.dataset.maxMb} MB.`;
  }
  file = problem ? null : next;
  $('fileInput').value = '';
  $('drop').classList.toggle('has-file', !!file);
  $('dropTitle').textContent = file ? file.name : 'Choose a file or drop it here';
  $('dropHint').textContent = file ? `${size(file.size)}. Click to choose a different file.` : `Video or audio, up to ${document.body.dataset.maxMb} MB`;
  $('startButton').disabled = !file;
  showFormError(problem);
}

$('fileInput').addEventListener('change', (event) => {
  if (event.target.files.length) choose(event.target.files[0]);
});

// Accept drops anywhere, and never let the browser navigate away to the file.
const hasFiles = (event) => event.dataTransfer && [...event.dataTransfer.types].includes('Files');
for (const type of ['dragenter', 'dragover']) {
  window.addEventListener(type, (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    if (!$('startView').hidden) $('drop').classList.add('over');
  });
}
window.addEventListener('dragleave', (event) => {
  if (!event.relatedTarget) $('drop').classList.remove('over');
});
window.addEventListener('drop', (event) => {
  if (!hasFiles(event)) return;
  event.preventDefault();
  $('drop').classList.remove('over');
  if (!$('startView').hidden && event.dataTransfer.files.length) choose(event.dataTransfer.files[0]);
});

const savedLanguage = store.get('localStorage', 'language');
if ([...$('language').options].some((o) => o.value === savedLanguage)) $('language').value = savedLanguage;

/* ---------- upload ---------- */

$('form').addEventListener('submit', (event) => {
  event.preventDefault();
  if (!file || upload) return;
  showFormError('');
  store.set('localStorage', 'language', $('language').value);

  const body = new FormData();
  body.append('language', $('language').value);
  body.append('file', file);

  openJobView(file.name, size(file.size));
  attachPlayer(file);
  showStatus('Uploading…', 0);

  const current = run;
  const request = new XMLHttpRequest();
  upload = request;
  request.open('POST', '/api/jobs');
  request.setRequestHeader('X-Requested-With', 'fetch');
  request.upload.onprogress = (e) => {
    if (current === run && e.lengthComputable) {
      const percent = Math.round((e.loaded / e.total) * 100);
      showStatus(`Uploading… ${percent}%`, percent);
    }
  };
  request.upload.onload = () => { request.sent = true; };
  request.onload = () => {
    if (current !== run) return;
    upload = null;
    let data = {};
    try { data = JSON.parse(request.responseText); } catch { /* not JSON */ }
    if (request.status === 202 && data.id) {
      store.set('sessionStorage', 'job', data.id);
      showStatus('Waiting to start…');
      poll(data.id, current);
    } else {
      backToStart(data.error || `The upload failed (error ${request.status}).`);
    }
  };
  request.onerror = () => {
    if (current !== run) return;
    upload = null;
    backToStart('The upload was interrupted. Check that the app is still running.');
  };
  request.send(body);
});

function attachPlayer(source) {
  const player = $('player');
  mediaUrl = URL.createObjectURL(source);
  player.src = mediaUrl;
}

$('player').addEventListener('loadedmetadata', () => {
  const player = $('player');
  player.classList.toggle('audio-only', player.videoWidth === 0);
  player.hidden = false;
  drawn = '';
  if (job) render();
});
// Some containers (AVI, many MKVs) can't be played by browsers.
$('player').addEventListener('error', () => {
  $('player').hidden = true;
  drawn = '';
  if (job) render();
});

/* ---------- views ---------- */

function openJobView(name, meta) {
  $('startView').hidden = true;
  $('jobView').hidden = false;
  $('title').textContent = name;
  $('meta').textContent = meta;
  for (const id of ['wave', 'failure', 'gapNotice', 'results', 'againButton']) $(id).hidden = true;
  $('wave').replaceChildren();
  window.scrollTo(0, 0);
  $('title').focus();
}

function showStatus(text, percent) {
  $('status').hidden = false;
  // Only rewrite on change so screen readers aren't spammed.
  if ($('statusText').textContent !== text) $('statusText').textContent = text;
  if (percent === undefined) $('progress').removeAttribute('value');
  else $('progress').value = percent;
}

function reset() {
  run += 1;
  clearTimeout(timer);
  if (upload) upload.abort();
  upload = null;
  job = null;
  drawn = '';
  notesShown = false;
  const player = $('player');
  player.pause();
  player.removeAttribute('src');
  player.load();
  player.hidden = true;
  if (mediaUrl) URL.revokeObjectURL(mediaUrl);
  mediaUrl = null;
  store.set('sessionStorage', 'job', null);
  $('jobView').hidden = true;
  $('startView').hidden = false;
}

function backToStart(message) {
  const kept = file;
  reset();
  choose(kept);
  showFormError(message);
}

function discard() {
  if (job) fetch(`/api/jobs/${job.id}`, { method: 'DELETE', headers: HEADERS }).catch(() => {});
  else {
    const id = store.get('sessionStorage', 'job');
    if (id) fetch(`/api/jobs/${id}`, { method: 'DELETE', headers: HEADERS }).catch(() => {});
  }
}

$('cancelButton').addEventListener('click', () => {
  // Once every byte is sent the server may already be creating the job, so
  // let the request finish and delete whatever it created.
  if (upload && upload.sent) {
    const request = upload;
    request.onload = () => {
      try {
        const { id } = JSON.parse(request.responseText);
        if (id) fetch(`/api/jobs/${id}`, { method: 'DELETE', headers: HEADERS }).catch(() => {});
      } catch { /* nothing was created */ }
    };
    request.onerror = null;
    upload = null;
  }
  discard();
  backToStart('');
});
$('againButton').addEventListener('click', () => { discard(); reset(); choose(null); $('fileInput').focus(); });

/* ---------- progress ---------- */

async function poll(id, current) {
  clearTimeout(timer);
  let data;
  try {
    const response = await fetch(`/api/jobs/${id}`);
    if (current !== run) return;
    if (response.status === 404) {
      backToStart('That recording is no longer available. The app may have restarted.');
      return;
    }
    if (!response.ok) throw new Error(response.statusText);
    data = await response.json();
  } catch {
    if (current !== run) return;
    showStatus('Lost contact with the app. Retrying…');
    timer = setTimeout(poll, 3000, id, current);
    return;
  }
  if (current !== run) return;
  job = data;
  render();
  if (ACTIVE.includes(job.status)) timer = setTimeout(poll, 1000, id, current);
}

function render() {
  const active = ACTIVE.includes(job.status);
  $('title').textContent = job.summary?.title || job.filename;
  const facts = [];
  if (job.summary?.title) facts.push(job.filename);
  if (job.duration) facts.push(`${clock(job.duration)} long`);
  $('meta').textContent = facts.join(', ');

  renderWave();

  if (job.status === 'queued') showStatus('Waiting for another recording to finish…');
  if (job.status === 'extracting') showStatus('Reading the audio…');
  if (job.status === 'transcribing') {
    const part = Math.min(job.done_chunks + 1, job.total_chunks);
    showStatus(`Transcribing part ${part} of ${job.total_chunks}…`, Math.round((job.done_chunks / job.total_chunks) * 100));
  }
  if (job.status === 'summarizing') showStatus('Writing your notes…');
  $('status').hidden = !active;
  $('againButton').hidden = active;
  document.querySelector('.actions').hidden = active; // no half-finished exports

  const failed = job.status === 'failed' || job.status === 'cancelled';
  $('failure').hidden = !failed;
  if (failed) $('failureText').textContent = job.error || 'This recording was cancelled.';

  const gaps = job.segments.filter((s) => s.failed);
  $('gapNotice').hidden = active || !gaps.length;
  if (gaps.length) {
    const ranges = gaps.map((s) => `${clock(s.start)} to ${clock(s.end)}`).join(', ');
    $('gapNotice').textContent = `Some audio couldn’t be transcribed (${ranges}). The notes don’t cover it.`;
  }

  renderResults();
}

/* ---------- waveform and playback ---------- */

function renderWave() {
  const wave = $('wave');
  if (!job.waveform.length) return;
  wave.hidden = false;
  if (!wave.children.length) {
    for (const level of job.waveform) {
      const bar = el('span');
      bar.style.setProperty('--level', level);
      wave.append(bar);
    }
    wave.setAttribute('aria-hidden', 'true'); // the player and timestamps are the accessible controls
  }
  paintWave();
}

function paintWave() {
  if (!job || !job.duration) return;
  const bars = $('wave').children;
  const player = $('player');
  const playable = !player.hidden;
  $('wave').classList.toggle('seekable', playable);
  const done = job.status === 'transcribing'
    ? (job.done_chunks / job.total_chunks)
    : (['summarizing', 'done'].includes(job.status) ? 1 : 0);
  // Chunks are nearly equal in length; use real times where we have them.
  const reached = job.status === 'transcribing' && job.segments.length
    ? Math.max(done, job.segments[job.segments.length - 1].end / job.duration)
    : done;
  for (let i = 0; i < bars.length; i += 1) {
    const middle = ((i + 0.5) / bars.length) * job.duration;
    const gap = job.segments.some((s) => s.failed && middle >= s.start && middle < s.end);
    bars[i].className = gap ? 'failed'
      : playable && middle <= player.currentTime ? 'played'
        : middle <= reached * job.duration ? 'done' : '';
  }
}

function seek(seconds) {
  const player = $('player');
  player.currentTime = seconds;
  player.play().catch(() => {});
}

$('wave').addEventListener('click', (event) => {
  if ($('player').hidden || !job?.duration) return;
  const box = $('wave').getBoundingClientRect();
  seek(Math.min(1, Math.max(0, (event.clientX - box.left) / box.width)) * job.duration);
});

$('player').addEventListener('timeupdate', () => {
  paintWave();
  const now = $('player').currentTime;
  for (const row of $('transcript').children) {
    row.classList.toggle('current', now > 0 && now >= Number(row.dataset.start) && now < Number(row.dataset.end));
  }
});

/* ---------- results ---------- */

function renderResults() {
  if (!job.segments.length) { $('results').hidden = true; return; }
  const hasNotes = !!(job.summary || job.summary_error);
  const first = $('results').hidden;
  $('results').hidden = false;
  $('notesTab').disabled = !hasNotes;

  // Rebuild only when something changed, so selection and focus survive.
  const key = [job.id, job.status, job.segments.length, hasNotes, !$('player').hidden].join('|');
  if (key === drawn) return;
  drawn = key;

  renderTranscript();
  renderNotes();

  if (hasNotes && !notesShown) selectTab('notes');
  else if (!hasNotes && (first || job.status === 'summarizing')) selectTab('transcript');
  notesShown = hasNotes;
}

function renderTranscript() {
  const playable = !$('player').hidden;
  $('transcript').replaceChildren(...job.segments.map((segment) => {
    const row = el('li');
    row.dataset.start = segment.start;
    row.dataset.end = segment.end;
    const time = el(playable ? 'button' : 'span', clock(segment.start), 'time');
    if (playable) {
      time.type = 'button';
      time.setAttribute('aria-label', `Play from ${clock(segment.start)}`);
      time.addEventListener('click', () => seek(segment.start));
    }
    const text = segment.failed
      ? el('p', 'This part couldn’t be transcribed.', 'gap')
      : el('p', segment.text);
    text.dir = 'auto';
    row.append(time, text);
    return row;
  }));
}

function renderNotes() {
  const panel = $('notesPanel');
  panel.replaceChildren();
  panel.dir = 'auto';

  if (job.summary_error) {
    const box = el('div', undefined, 'notice');
    const retry = el('button', 'Try the summary again', 'secondary');
    retry.type = 'button';
    retry.addEventListener('click', retrySummary);
    box.append(el('p', `${job.summary_error} Your transcript is safe.`), retry);
    panel.append(box);
    return;
  }
  const notes = job.summary;
  if (!notes) return;

  const section = (heading, node) => panel.append(el('h2', heading), node);
  const list = (items) => {
    const ul = el('ul');
    ul.append(...items.map((item) => el('li', item)));
    return ul;
  };

  if (notes.overview) panel.append(el('p', notes.overview, 'overview'));
  if (notes.key_takeaways.length) section('Key takeaways', list(notes.key_takeaways));
  if (notes.important_points.length) {
    const dl = el('dl');
    for (const point of notes.important_points) {
      if (point.topic) dl.append(el('dt', point.topic));
      dl.append(el('dd', point.details));
    }
    section('Important points', dl);
  }
  if (notes.actionable_advice.length) section('What to do next', list(notes.actionable_advice));
  if (notes.final_summary) section('Summary', el('p', notes.final_summary));
}

async function retrySummary(event) {
  const button = event.currentTarget;
  button.disabled = true;
  const current = run;
  try {
    const response = await fetch(`/api/jobs/${job.id}/summary`, { method: 'POST', headers: HEADERS });
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      throw new Error(data.error);
    }
  } catch (error) {
    button.disabled = false;
    button.textContent = error.message || 'Couldn’t retry. Click to try again';
    return;
  }
  if (current === run) poll(job.id, current);
}

/* ---------- tabs ---------- */

const TABS = ['notes', 'transcript'];

function selectTab(name) {
  for (const tab of TABS) {
    const selected = tab === name;
    $(`${tab}Tab`).setAttribute('aria-selected', String(selected));
    $(`${tab}Tab`).tabIndex = selected ? 0 : -1;
    $(`${tab}Panel`).hidden = !selected;
  }
}

for (const name of TABS) {
  $(`${name}Tab`).addEventListener('click', () => selectTab(name));
  $(`${name}Tab`).addEventListener('keydown', (event) => {
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    const other = $(`${name === 'notes' ? 'transcript' : 'notes'}Tab`);
    if (!other.disabled) { other.click(); other.focus(); }
  });
}

/* ---------- copy and download ---------- */

function asMarkdown() {
  const lines = [`# ${job.summary?.title || job.filename}`, ''];
  const notes = job.summary;
  if (notes) {
    if (notes.overview) lines.push(notes.overview, '');
    const section = (heading, items) => {
      if (items.length) lines.push(`## ${heading}`, '', ...items, '');
    };
    section('Key takeaways', notes.key_takeaways.map((t) => `- ${t}`));
    section('Important points', notes.important_points.map((p) => (p.topic ? `- **${p.topic}**: ${p.details}` : `- ${p.details}`)));
    section('What to do next', notes.actionable_advice.map((t) => `- ${t}`));
    section('Summary', notes.final_summary ? [notes.final_summary] : []);
  }
  lines.push('## Transcript', '');
  for (const s of job.segments) lines.push(`[${clock(s.start)}] ${s.failed ? '(not transcribed)' : s.text}`, '');
  return lines.join('\n');
}

function flash(button, text) {
  const original = button.dataset.label || button.textContent;
  button.dataset.label = original;
  button.textContent = text;
  clearTimeout(Number(button.dataset.timer));
  button.dataset.timer = setTimeout(() => { button.textContent = original; }, 1800);
}

$('copyButton').addEventListener('click', async () => {
  const text = asMarkdown();
  try {
    await navigator.clipboard.writeText(text);
    flash($('copyButton'), 'Copied');
  } catch {
    // The clipboard API needs https or localhost.
    const area = el('textarea', text, 'visually-hidden');
    document.body.append(area);
    area.select();
    const ok = document.execCommand('copy');
    area.remove();
    flash($('copyButton'), ok ? 'Copied' : 'Couldn’t copy');
  }
});

$('downloadButton').addEventListener('click', () => {
  const link = el('a');
  link.href = URL.createObjectURL(new Blob([asMarkdown()], { type: 'text/markdown' }));
  link.download = `${job.filename.replace(/\.[^.]+$/, '')} notes.md`;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  flash($('downloadButton'), 'Downloaded');
});

/* ---------- leaving and returning ---------- */

window.addEventListener('beforeunload', (event) => {
  if (upload) event.preventDefault();
});

// After a reload, pick up where we left off (playback needs the file again).
const resumeId = store.get('sessionStorage', 'job');
if (resumeId) {
  openJobView('Your recording', '');
  showStatus('Loading…');
  poll(resumeId, run);
}
