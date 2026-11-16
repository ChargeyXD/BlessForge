/* ============================================================
   Configs — the list and the editor, side by side.

   The list is grouped the way a person looks for a setting: the
   server's own files first (server.properties, and Paper's
   bukkit.yml and friends), then one group per plugin, then one
   per mod, then scripts. Each group folds shut. Plugins were not
   in it at all until 2026-11 -- the list only walked mod folders,
   so a Paper server showed server.properties and nothing else
   (app/configs.py).

   The editor colours what it shows (codehl.js): keys, strings,
   numbers, true/false, comments and section headers, per format.

   Opening a file does not repaint the list. It used to, and the
   list is its own scroll box, so every file opened threw it back
   to the top. The open row and the dirty dots change in place.

   Unsaved work survives switching files. A buffer is held per
   path and the row is marked, because losing an edit to a
   mis-click is the one failure this screen must not have.
   ============================================================ */

import {
  h, hl, mount, icon, api, toast, toastError, pill, bytes, spinner, debounce, frag,
  confirmDialog, copyText, segmented,
} from '../core.js';
import { codeEditor } from '../codehl.js';

const KINDS = [
  ['server', 'Server', 'server'],
  ['plugin', 'Plugins', 'puzzle'],
  ['mod', 'Mods', 'box'],
  ['script', 'Scripts', 'fileText'],
];

export async function render(ctx) {
  const node = h('div');
  const listHost = h('div.cfg-list');
  const editorHost = h('div.cfg-editor');
  const barHost = h('div');
  mount(node, barHost, h('div.cfg', listHost, editorHost));

  let data = null;
  let query = '';
  let kind = '';
  let current = null;              // { path, name, content, language, original }
  const buffers = new Map();       // path -> unsaved text
  const shut = new Set();          // owner groups folded shut, this visit
  let editor = null;

  async function load(quiet) {
    if (!quiet) mount(listHost, spinner('Reading the config folders'));
    try {
      data = await api.get(`/api/instances/${ctx.id}/configs`);
    } catch (e) {
      mount(listHost, h('div.note.bad', e.message));
      return;
    }
    paintBar();
    paintList();
    if (!current) mount(editorHost, emptySlot());
  }

  const rows = () => {
    const q = query.trim().toLowerCase();
    return (data?.files || []).filter((f) => {
      if (kind && f.kind !== kind) return false;
      if (!q) return true;
      return f.path.toLowerCase().includes(q) || f.owner.toLowerCase().includes(q);
    });
  };

  function paintBar() {
    const counts = data.kinds || {};
    const present = KINDS.filter(([k]) => counts[k]);
    mount(barHost, h('div.listbar.cfg-bar',
      h('input.inp.grow', {
        type: 'search', 'data-keep': 'config-filter', value: query,
        placeholder: `Search ${data.count} config files…`,
        'aria-label': 'Search config files',
        oninput: debounce((e) => { query = e.target.value; paintList(); }, 160),
      }),
      present.length > 1 ? segmented([
        { value: '', label: `All ${data.count}` },
        ...present.map(([k, label]) => ({ value: k, label: `${label} ${counts[k]}` })),
      ], kind, (v) => { kind = v; paintList(); }, 'Which configs') : null,
      h('div.grow'),
      h('span.pill.warn.cfg-unsaved', { hidden: !buffers.size },
        `${buffers.size} unsaved`),
      h('button.btn.sm.ghost', { onclick: () => ctx.go('files') },
        icon('folder', 13), h('span', 'Whole directory')),
      h('button.btn.icon.sm.ghost', {
        'aria-label': 'Reload the file list', onclick: () => load(),
      }, icon('refresh', 14))));
  }

  function markUnsaved() {
    const pillEl = barHost.querySelector('.cfg-unsaved');
    if (!pillEl) return;
    pillEl.hidden = !buffers.size;
    pillEl.textContent = `${buffers.size} unsaved`;
  }

  function paintList() {
    if (!data.count) {
      mount(listHost, h('div', { style: { padding: '18px' } },
        h('div.note', h('b', 'No config files yet'),
          'Mods and plugins write their settings the first time the server starts. '
          + 'Start it once and they will appear here.')));
      return;
    }
    const list = rows();
    const searching = !!query.trim();
    const blocks = [];
    for (const [k, label, ico] of KINDS) {
      const mine = list.filter((f) => f.kind === k);
      if (!mine.length) continue;
      const owners = new Map();
      for (const f of mine) {
        if (!owners.has(f.owner)) owners.set(f.owner, []);
        owners.get(f.owner).push(f);
      }
      blocks.push(h('div.cfg-kind', icon(ico, 12), h('span', label),
        h('span.n', String(mine.length))));
      for (const [owner, files] of owners) {
        // The server's own files, and an owner with one file, need no fold.
        if (k === 'server' || files.length === 1) {
          blocks.push(...files.map((f) => fileRow(f, files.length === 1 && k !== 'server')));
          continue;
        }
        const key = `${k}:${owner}`;
        const group = h('details.cfg-group', { open: searching || !shut.has(key) },
          h('summary', icon('chevronDown', 12), h('span.og-name', owner),
            h('span.n', String(files.length))),
          ...files.map((f) => fileRow(f, false)));
        group.addEventListener('toggle', () => {
          if (searching) return;
          if (group.open) shut.delete(key); else shut.add(key);
        });
        blocks.push(group);
      }
    }
    mount(listHost,
      h('div.cfg-count', `${list.length} file${list.length === 1 ? '' : 's'}`
        + (data.truncated?.length ? ' · some folders listed in part' : '')),
      h('div.rows', ...(blocks.length ? blocks
        : [h('div', { style: { padding: '18px' } }, h('p.muted', 'Nothing matches that.'))])),
      data.truncated?.length
        ? h('div.cfg-trunc', { title: data.truncated.join('\n') },
          `${data.truncated.length} folder${data.truncated.length > 1 ? 's hold' : ' holds'} `
          + 'more files than a config folder does, so only the first part is listed. '
          + 'The rest are in Files.')
        : null);
  }

  function fileRow(f, showOwner) {
    const isOpen = current?.path === f.path;
    const isDirty = buffers.has(f.path);
    return h(`button.cfgrow${isDirty ? '.dirty' : ''}`, {
      type: 'button', dataset: { path: f.path },
      'aria-current': isOpen ? 'true' : null,
      title: f.path,
      onclick: () => open(f),
    },
    icon('fileText', 15),
    h('span.nm', f.kind === 'server' ? f.name : f.path.split('/').slice(
      f.kind === 'plugin' ? 2 : 1).join('/') || f.name,
    h('span.own', [showOwner ? f.owner : null, f.language,
      f.bytes ? bytes(f.bytes) : f.size].filter(Boolean).join(' · '))));
  }

  /* The open row and the dirty dots, set in place: never a list repaint. */
  function markRows() {
    for (const row of listHost.querySelectorAll('.cfgrow')) {
      const p = row.dataset.path;
      if (current?.path === p) row.setAttribute('aria-current', 'true');
      else row.removeAttribute('aria-current');
      row.classList.toggle('dirty', buffers.has(p));
    }
    markUnsaved();
  }

  function emptySlot() {
    return frag(
      h('header', icon('fileText', 14), h('span.nm', 'No file open')),
      h('div.empty-slot',
        h('div', { style: { position: 'relative', display: 'inline-block' } },
          h('div.fox-halo'),
          h('img.fox.mascot', { src: '/assets/mascot/idle.gif', alt: '',
            style: { width: '110px' } })),
        h('p', { style: { marginTop: '12px' } },
          'Pick a file on the left. It opens here, coloured by what each part is, and '
          + 'stays here while you look at another one.')));
  }

  async function open(f) {
    stash();
    current = { ...f, content: null };
    markRows();
    mount(editorHost,
      h('header', icon('fileText', 14), h('span.nm', f.path)),
      spinner('Opening'));

    if (buffers.has(f.path)) {
      showEditor({ ...f, content: buffers.get(f.path) }, true);
      return;
    }
    try {
      const doc = await api.get(
        `/api/instances/${ctx.id}/configs/read?path=${encodeURIComponent(f.path)}`);
      if (current?.path !== f.path) return;    // they moved on while it loaded
      showEditor({ ...f, ...doc }, false);
    } catch (e) {
      mount(editorHost,
        h('header', icon('fileText', 14), h('span.nm', f.path)),
        h('div', { style: { padding: '18px' } }, h('div.note.bad', e.message)));
    }
  }

  /* Keep the current text if it differs from what was loaded, so switching
     files is never destructive. */
  function stash() {
    if (!current || !editor) return;
    const text = editor.area.value;
    if (text !== current.original) buffers.set(current.path, text);
    else buffers.delete(current.path);
  }

  function showEditor(doc, fromBuffer) {
    current = { ...doc, original: fromBuffer ? current?.original ?? doc.content
      : doc.content };
    const status = h('span.mono.muted', { style: { fontSize: '10.5px' } });
    editor = codeEditor({
      value: doc.content, language: doc.language || 'text',
      label: `Contents of ${doc.name}`,
      oninput: () => { stash(); updateStatus(); markRows(); },
      onsave: save,
    });

    mount(editorHost,
      h('header',
        icon('fileText', 14),
        h('span.nm', doc.path),
        doc.path === 'server.properties' ? pill('needed to start', 'warn') : null,
        h('button.btn.icon.xs.ghost', {
          'aria-label': 'Copy the path', onclick: () => copyText(doc.path, 'Path'),
        }, icon('copy', 11)),
        h('button.btn.xs.primary', { id: 'cfgsave', onclick: save },
          hl(), icon('save', 12), h('span', 'Save'))),
      editor.node,
      h('div.cfg-foot',
        status,
        h('div', { style: { flex: 1 } }),
        h('span.mono.muted', { style: { fontSize: '10px' } }, 'Ctrl+S saves'),
        h('button.btn.xs.ghost', { onclick: revert }, h('span', 'Revert'))));
    updateStatus();

    function updateStatus() {
      const text = editor.area.value;
      const changed = text !== current.original;
      status.textContent = `${text.split('\n').length} lines · `
        + `${bytes(new Blob([text]).size)} · ${doc.language || 'text'}`
        + (changed ? ' · unsaved' : '');
      status.style.color = changed ? 'var(--gold-ink)' : 'var(--faint)';
    }
    function revert() {
      editor.set(current.original);
      buffers.delete(current.path);
      updateStatus();
      markRows();
    }
  }

  async function save() {
    if (!current || !editor) return;
    const btn = editorHost.querySelector('#cfgsave');
    const text = editor.area.value;
    if (text === current.original) {
      toast('Nothing changed.', 'ok', { timeout: 1600 });
      return;
    }
    if (current.path === 'server.properties') {
      const ok = await confirmDialog({
        title: 'Save server.properties?',
        message: 'The server reads this file to start. A syntax error here '
          + 'means the next start fails, and it will not say why.',
        confirmLabel: 'Save anyway', danger: true,
      });
      if (!ok) return;
    }
    btn?.classList.add('busy');
    try {
      const res = await api.post(`/api/instances/${ctx.id}/files/write`, {
        path: current.path, content: text, allow_world: true,
      });
      current.original = text;
      buffers.delete(current.path);
      toast(`Saved ${current.name}`
        + (res.snapshot ? ' — the previous version is in Undo.' : ''), 'ok');
      markRows();
      editorHost.querySelector('.cfg-foot .mono.muted').textContent =
        editorHost.querySelector('.cfg-foot .mono.muted').textContent.replace(' · unsaved', '');
    } catch (e) {
      toastError(e, 'Could not save');
    } finally {
      btn?.classList.remove('busy');
    }
  }

  /* Leaving the tab with unsaved buffers is worth one question. */
  const guard = (e) => {
    if (!buffers.size) return;
    e.preventDefault();
    e.returnValue = '';
  };
  window.addEventListener('beforeunload', guard);

  await load();
  return {
    node,
    dispose() { window.removeEventListener('beforeunload', guard); },
  };
}
