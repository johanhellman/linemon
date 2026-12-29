// Test helper (tests/test_linemon.py, PageScript): runs the page's own script in a minimal fake DOM against a
// given /api/status document and prints what it put in the banners and the health card.
// Usage: node page_harness.js <script.js> <status.json>
const fs = require('fs');
const [,, scriptPath, statusPath] = process.argv;
const status = JSON.parse(fs.readFileSync(statusPath, 'utf8'));
function el(tag) {
  const e = { tag, children: [], style: {}, className: '', hidden: false, _text: '', dataset: {},
    classList: { add() {}, remove() {} },
    appendChild(c) { this.children.push(c); return c; },
    prepend(c) { this.children.unshift(c); },
    addEventListener() {},
    replaceChildren(...c) { this.children = c.flatMap(x => x && x.children && x.tag === 'frag' ? x.children : [x]); },
    querySelector(sel) { this._q = this._q || {}; return this._q[sel] || (this._q[sel] = el('x')); },
    get firstChild() { return this.children[0]; },
    get lastChild() { return this.children[this.children.length - 1]; },
    set textContent(v) { this._text = String(v); }, get textContent() { return this._text; },
    set innerHTML(v) { this._html = v; }, get innerHTML() { return this._html || ''; },
    getContext() { return new Proxy({}, { get: () => () => ({ width: 0 }), set: () => true }); },
    getBoundingClientRect() { return { width: 100, height: 100 }; }, width: 100, height: 100,
  };
  return e;
}
const byId = {};
global.document = {
  getElementById: id => byId[id] || (byId[id] = el('div')),
  createElement: tag => el(tag),
  createDocumentFragment: () => el('frag'),
  documentElement: {},
};
global.window = global; global.getComputedStyle = () => ({ getPropertyValue: () => '#888' });
global.fetch = async () => ({ json: async () => status });
global.addEventListener = () => {}; global.setInterval = () => {}; global.devicePixelRatio = 1;
const code = fs.readFileSync(scriptPath, 'utf8').replace(/\nrefresh\(\);.*$/m, '');
eval(code + '\n;global.__refresh = refresh;');
global.__refresh().then(() => {
  const g = id => byId[id] || el('div');
  console.log(JSON.stringify({
    banner: [g('banner').className, g('banner').textContent],
    healthBanner: [g('health-banner').hidden, g('health-banner').className, g('health-banner').textContent],
    card: g('health-card').hidden, pill: [g('health-pill').textContent, g('health-pill').className],
    meta: g('health-meta').textContent, rows: (g('health-signals').children || []).length,
    targets: (g('targets').children || []).map(t => [t.className, Object.values(t._q || {}).map(c => c.textContent + c.children.map(a => a.href || '').join('')).join('|')]),
    button: [g('speed-run-row').hidden, g('speed-run').disabled, g('speed-run').textContent],
    quality: [g('quality-card').hidden, (g('quality-head').children || []).map(th => th.textContent),
      (g('quality').children || []).map(tr => tr.children.map(td => td.textContent).join('|')), g('quality-meta').textContent],
    speed: [g('speed-card').hidden, g('speed-latest').textContent,
      (g('speedtests').children || []).map(tr => tr.children.map(td => td.textContent + (td.children.length ? '[' + td.children[0].href + ']' : '')).join('|'))],
  }));
}).catch(e => { console.log('ERROR ' + e.stack); process.exit(1); });
