/* ============================================================
   codehl — a text editor whose text is coloured by what it is.

   A plain <textarea> sits on top of a <pre> that draws the same
   text, coloured. The textarea's own text is transparent and its
   caret is not, so typing, selecting, undo, the keyboard and the
   screen reader are all the browser's -- this only paints.

   The old note in tab-files.js said a highlighting overlay drifts
   on wrap and is a maintenance trap. It drifts on WRAP: both
   layers here are `white-space:pre` with the same font, padding,
   line height and tab size, so a line is the same width in both
   and nothing wraps. The two scroll together.

   One rule from the rest of the app, kept here too: never leave a
   placeholder on screen waiting for a frame. On every keystroke
   the coloured layer is first given the new text PLAIN, at once,
   and coloured a moment later on a timer (not rAF, which does not
   fire in a background tab). So the worst a stalled page shows is
   correct text without colour -- never stale text under the caret.

   Colouring is a per-line pass of one regular expression per
   language: comments, strings, keys, section headers, numbers and
   the true/false/null family. It is not a parser and does not try
   to be; it is what makes "where does this value end" readable.
   Past HL_MAX the file is shown uncoloured -- a 2 MB config is
   a data file, and colouring it would cost every keystroke.
   ============================================================ */

import { h } from './core.js';

const HL_MAX = 300 * 1024;

const esc = (t) => t.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

const STR = String.raw`"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'`;
const NUM = String.raw`(?<![\w.-])-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?[dDfFLlbBsS]?(?![\w.])`;

/* Each language: named groups, tried in order at every position. The group
   name is the class the token gets (hl-c comment, hl-s string, hl-k key,
   hl-h section header, hl-n number, hl-b boolean/null, hl-p punctuation,
   hl-t tag, hl-a attribute, hl-w keyword). */
const LANGS = {
  yaml: String.raw`(?<c>(?:^|(?<=\s))#.*$)|(?<s>${STR})|(?<k>^\s*(?:-\s+)?[^\s#'"\[\]{},:-][^:#\n]*?(?=:(?:\s|$)))|(?<p>^\s*-(?=\s|$)|[{}\[\],])|(?<b>(?<![\w-])(?:true|false|yes|no|on|off|null|~)(?![\w-]))|(?<n>${NUM})`,
  toml: String.raw`(?<c>#.*$)|(?<h>^\s*\[\[?[^\]\n]*\]\]?)|(?<s>${STR})|(?<k>^\s*[\w."'-]+(?=\s*=))|(?<b>\b(?:true|false)\b)|(?<n>${NUM})|(?<p>[\[\]{},=])`,
  properties: String.raw`(?<c>^\s*[#!;].*$)|(?<h>^\s*\[[^\]\n]*\])|(?<k>^\s*[^=:\s#!;\[][^=:\n]*?(?=\s*[=:]))|(?<b>\b(?:true|false)\b)|(?<n>${NUM})`,
  json: String.raw`(?<c>\/\/.*$)|(?<k>"(?:[^"\\\n]|\\.)*"(?=\s*:))|(?<s>${STR})|(?<b>\b(?:true|false|null)\b)|(?<n>${NUM})|(?<p>[{}\[\],:])`,
  snbt: String.raw`(?<k>(?:"(?:[^"\\\n]|\\.)*"|[\w.+-]+)(?=\s*:))|(?<s>${STR})|(?<b>\b(?:true|false)\b)|(?<n>${NUM})|(?<p>[{}\[\],:;])`,
  hocon: String.raw`(?<c>(?:#|\/\/).*$)|(?<s>${STR})|(?<k>^\s*[\w."-]+(?=\s*[:={]))|(?<b>\b(?:true|false|null|on|off|yes|no)\b)|(?<n>${NUM})|(?<p>[{}\[\],:=])`,
  javascript: String.raw`(?<c>\/\/.*$)|(?<s>${STR}|\x60(?:[^\x60\\]|\\.)*\x60)|(?<w>\b(?:const|let|var|function|return|if|else|for|while|of|in|new|import|from|export|async|await|class|this)\b)|(?<b>\b(?:true|false|null|undefined)\b)|(?<n>${NUM})`,
  xml: String.raw`(?<c><!--.*?-->)|(?<t><\/?[\w:.-]+|\/?>)|(?<a>\b[\w:.-]+(?==))|(?<s>${STR})`,
  markdown: String.raw`(?<h>^\s*#{1,6}\s.*$)|(?<p>^\s*[-*+]\s)|(?<s>\x60[^\x60\n]*\x60)`,
};
LANGS.ini = LANGS.properties;
const COMPILED = {};

function rx(lang) {
  if (!LANGS[lang]) return null;
  if (!COMPILED[lang]) COMPILED[lang] = new RegExp(LANGS[lang], 'gm');
  return COMPILED[lang];
}

/* The whole text as coloured HTML. Every character of the input is
   escaped before it is wrapped; the only markup is the spans below. */
export function highlight(text, lang) {
  const re = rx(lang);
  if (!re || text.length > HL_MAX) return esc(text);
  let out = '';
  for (const line of text.split('\n')) {
    re.lastIndex = 0;
    let at = 0;
    let m;
    let guard = 0;
    while ((m = re.exec(line)) !== null) {
      if (m[0] === '') { re.lastIndex += 1; continue; }
      if (++guard > 400) break;          // a pathological line: colour no further
      const kind = Object.keys(m.groups).find((g) => m.groups[g] !== undefined);
      out += esc(line.slice(at, m.index))
        + `<span class="hl-${kind}">${esc(m[0])}</span>`;
      at = m.index + m[0].length;
    }
    out += `${esc(line.slice(at))}\n`;
  }
  return out;
}

/* The editor. `node` goes in the page; `area` is the real textarea. */
export function codeEditor({ value = '', language = 'text', label = 'Contents',
  oninput, onsave, onscroll } = {}) {
  const gutter = h('pre.gut', { 'aria-hidden': 'true' });
  const paintLayer = h('pre.ed-hl', { 'aria-hidden': 'true' });
  const area = h('textarea', {
    spellcheck: false, wrap: 'off', 'aria-label': label,
    autocapitalize: 'off', autocomplete: 'off',
  });
  area.value = value;
  const coloured = !!rx(language) && value.length <= HL_MAX;
  const node = h(`div.editor${coloured ? '.coloured' : ''}`, gutter,
    h('div.ed-stack', paintLayer, area));

  let timer = 0;
  let lines = -1;
  function drawGutter() {
    const n = area.value.split('\n').length;
    if (n === lines) return;
    lines = n;
    gutter.textContent = Array.from({ length: n }, (_, i) => i + 1).join('\n');
  }
  function sync() {
    paintLayer.scrollTop = area.scrollTop;
    paintLayer.scrollLeft = area.scrollLeft;
    gutter.scrollTop = area.scrollTop;
  }
  function paint(now) {
    clearTimeout(timer);
    if (!coloured) return;
    // The text first, plain and at once; the colour after.
    paintLayer.textContent = `${area.value}\n `;
    const run = () => {
      paintLayer.innerHTML = `${highlight(area.value, language)} `;
      sync();
    };
    if (now) run();
    else timer = setTimeout(run, area.value.length > 60000 ? 220 : 40);
  }

  area.addEventListener('input', () => { drawGutter(); paint(false); sync(); oninput?.(); });
  area.addEventListener('scroll', () => { sync(); onscroll?.(); });
  area.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === 's') { e.preventDefault(); onsave?.(); }
    if (e.key === 'Tab' && !e.ctrlKey && !e.metaKey && !e.altKey) {
      e.preventDefault();
      const at = area.selectionStart;
      area.setRangeText('  ', at, area.selectionEnd, 'end');
      area.dispatchEvent(new Event('input'));
    }
  });

  drawGutter();
  paint(true);
  return {
    node,
    area,
    set(text) {
      area.value = text;
      drawGutter();
      paint(true);
      sync();
    },
  };
}
