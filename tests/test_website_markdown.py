"""Tests for Markdown rendering on the Jarvis website (web/app.js + web/style.css)."""
import json
import pathlib
import shutil
import subprocess

from core import appserver


def _run_js(cases_js: str) -> dict:
    node = shutil.which("node")
    assert node, "node is needed to test web/app.js"
    app_js = pathlib.Path(appserver.__file__).resolve().parent.parent / "web" / "app.js"
    script = f"""
const fs = require('fs');
const vm = require('vm');

function escHtml(s) {{
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}}
function escAttr(s) {{
  return escHtml(s).replace(/"/g, '&quot;');
}}

class TextNode {{
  constructor(text) {{ this.text = String(text); }}
  toHtml() {{ return escHtml(this.text); }}
}}

class El {{
  constructor(tag) {{
    this.tagName = tag;
    this.attrs = {{}};
    this.style = {{}};
    this.dataset = {{}};
    this.className = '';
    this.classList = {{ add() {{}}, remove() {{}}, toggle() {{}}, contains() {{ return false; }} }};
    this.children = [];
    this.listeners = {{}};
  }}
  setAttribute(k, v) {{ this.attrs[k] = String(v); }}
  getAttribute(k) {{ return this.attrs[k]; }}
  addEventListener(ev, fn) {{ (this.listeners[ev] ||= []).push(fn); }}
  set textContent(v) {{ this.children = v ? [new TextNode(v)] : []; }}
  get textContent() {{ return this.children.map(c => c instanceof TextNode ? c.text : c.textContent).join(''); }}
  append(...kids) {{
    for (const k of kids) {{
      if (k == null) continue;
      if (typeof k === 'string') this.children.push(new TextNode(k));
      else if (k.tagName === '#fragment') this.children.push(...k.children);
      else this.children.push(k);
    }}
  }}
  replaceChildren(...kids) {{ this.children = []; this.append(...kids); }}
  toHtml() {{
    const kids = this.children.map(c => c.toHtml()).join('');
    if (this.tagName === '#fragment') return kids;
    const attrs = {{ ...this.attrs }};
    if (this.className) attrs.class = this.className;
    for (const [k, v] of Object.entries(this.dataset)) attrs['data-' + k] = v;
    const attrStr = Object.entries(attrs)
      .map(([k, v]) => v === '' ? ` ${{k}}` : ` ${{k}}="${{escAttr(v)}}"`)
      .join('');
    if (['br', 'hr', 'input', 'img'].includes(this.tagName)) return `<${{this.tagName}}${{attrStr}}>`;
    return `<${{this.tagName}}${{attrStr}}>${{kids}}</${{this.tagName}}>`;
  }}
}}

const elements = new Map([['root', new El('div')], ['toasts', new El('div')]]);
const toasts = [];
const copied = [];
const ctx = {{
  console, Math, Date, Number, String, Array, Set, Map, JSON, RegExp, Object, Error,
  encodeURIComponent, decodeURIComponent,
  setTimeout: () => 1, clearTimeout() {{}}, setInterval: () => 1, clearInterval() {{}},
  localStorage: {{ getItem: () => null, setItem() {{}}, removeItem() {{}} }},
  navigator: {{
    userAgent: 'Chrome',
    mediaDevices: null,
    clipboard: {{ writeText: async t => {{ copied.push(t); }} }},
  }},
  location: {{ hash: '#/' }},
  window: {{ isSecureContext: true, addEventListener() {{}} }},
  document: {{
    hidden: false, title: 'Jarvis',
    createElement: tag => new El(tag),
    createElementNS: (_, tag) => new El(tag),
    createDocumentFragment: () => new El('#fragment'),
    getElementById: id => elements.get(id) || null,
    querySelector: () => null,
    addEventListener() {{}},
  }},
  fetch: async () => ({{ ok: true, status: 200, headers: {{ get: () => null }}, json: async () => ({{}}) }}),
}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(app_js))}, 'utf8'), ctx);

function renderHtml(md) {{
  const wrap = new El('div');
  wrap.append(ctx.rich(md));
  return wrap.toHtml();
}}

{cases_js}
"""
    res = subprocess.run([node, "-e", script], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def test_markdown_links_and_file_links():
    out = _run_js(r"""
const msg = `The plan is recorded, sir.

- **Core memory:** Saved the **Bot Factory** architecture and two-phase plan under \`bot-factory-plan\`.
- **Project board:** Queued ticket \`094cc723\` on **Bot Factory** for a worker to write the full plan into \`PLAN.md\` and link it from [README.md](file:///home/namangan/dev/side_project/projects/bot_factory/README.md) without starting implementation yet.

Let me know when you would like to break **Phase 1 — Step 1** into build tickets.`;

const frag = ctx.rich(msg);
const wrap = new El('div');
wrap.append(frag);
// Simulate clicking the file reference
const fileSpan = wrap.children[1].children[1].children.find(c => c instanceof El && c.className === 'md-file');
if (fileSpan && fileSpan.listeners.click) fileSpan.listeners.click[0]();

console.log(JSON.stringify({
  screenshotHtml: wrap.toHtml(),
  copied,
  httpsLink: renderHtml('See [Docs](https://example.com/a_(b) "Title") and <https://jarvis.uz>.'),
  formattedLabel: renderHtml('[**README.md**](https://example.com) and [\`code\`](file:///tmp/a%20b.txt)'),
  unsafe: renderHtml('[bad](javascript:alert(1)) and [data](data:text/html,hi)'),
  bareVsFiles: renderHtml('Visit taxi-plan.sanjarbek17.uz not README.md, appserver.py, or me@gmail.com.'),
}));
""")
    html = out["screenshotHtml"]
    assert "file:///" not in html
    assert "](file:" not in html
    assert 'class="md-file"' in html
    assert 'title="/home/namangan/dev/side_project/projects/bot_factory/README.md"' in html
    assert ">README.md</span>" in html
    assert "<ul><li><strong>Core memory:</strong>" in html
    assert "<code>bot-factory-plan</code>" in html
    assert out["copied"] == ["/home/namangan/dev/side_project/projects/bot_factory/README.md"]

    assert (
        '<a href="https://example.com/a_(b)" target="_blank" rel="noopener noreferrer" title="Title">Docs</a>'
        in out["httpsLink"]
    )
    assert '<a href="https://jarvis.uz" target="_blank" rel="noopener noreferrer">https://jarvis.uz</a>' in out["httpsLink"]
    assert '<a href="https://example.com" target="_blank" rel="noopener noreferrer"><strong>README.md</strong></a>' in out["formattedLabel"]
    assert 'title="/tmp/a b.txt" class="md-file"><code>code</code></span>' in out["formattedLabel"]
    assert "javascript:" not in out["unsafe"]
    assert "data:text/html" not in out["unsafe"]
    assert "<a " not in out["unsafe"]
    assert '<a href="https://taxi-plan.sanjarbek17.uz"' in out["bareVsFiles"]
    assert "README.md" in out["bareVsFiles"] and "appserver.py" in out["bareVsFiles"]
    assert out["bareVsFiles"].count("<a ") == 1


def test_markdown_blocks_and_inline_features():
    out = _run_js(r"""
console.log(JSON.stringify({
  headings: renderHtml('# H1\n## **H2** `x`\n### H3\n#hashtag stays text'),
  emphasis: renderHtml('**bold** __bold2__ *italic* _italic2_ ***both*** ~~gone~~ bot_factory_plan \\*lit\\*'),
  code: renderHtml('Use ``a ` b`` and `*raw*`\n\n```python\nprint("**hi**")\n```'),
  lists: renderHtml('- one\n  - nested\n    - deep\n- [ ] todo\n- [x] done\n\n3. third\n4. fourth'),
  quote: renderHtml('> **Note:** line 1\n> line 2'),
  table: renderHtml('| Name | Score |\n| :--- | ---: |\n| **Alice** | `10` |\n| a\\|b | 20 |'),
  hr: renderHtml('above\n\n---\n\nbelow'),
  xss: renderHtml('<script>alert(1)</script> <img src=x onerror=alert(1)>'),
  snippet: ctx.plainSnippet('## Title\nSee [README.md](file:///a/b/README.md) and **bold** `code`'),
}));
""")
    assert out["headings"] == "<div><h1>H1</h1><h2><strong>H2</strong> <code>x</code></h2><h3>H3</h3><p>#hashtag stays text</p></div>"
    assert out["emphasis"] == (
        "<div><p><strong>bold</strong> <strong>bold2</strong> <em>italic</em> <em>italic2</em> "
        "<strong><em>both</em></strong> <del>gone</del> bot_factory_plan *lit*</p></div>"
    )
    assert '<code>a ` b</code>' in out["code"]
    assert '<code>*raw*</code>' in out["code"]
    assert '<pre data-lang="python"><code>print("**hi**")</code></pre>' in out["code"]
    assert "<ul><li>one<ul><li>nested<ul><li>deep</li></ul></li></ul></li>" in out["lists"]
    assert '<li class="md-task"><input type="checkbox" disabled><span class="md-task-body">todo</span></li>' in out["lists"]
    assert '<li class="md-task"><input type="checkbox" disabled checked><span class="md-task-body">done</span></li>' in out["lists"]
    assert '<ol start="3"><li>third</li><li>fourth</li></ol>' in out["lists"]
    assert out["quote"] == "<div><blockquote><p><strong>Note:</strong> line 1<br>line 2</p></blockquote></div>"
    assert '<div class="md-table-wrap"><table><thead><tr><th style="text-align:left">Name</th><th style="text-align:right">Score</th></tr></thead>' in out["table"]
    assert '<td style="text-align:left"><strong>Alice</strong></td>' in out["table"]
    assert '<td style="text-align:right"><code>10</code></td>' in out["table"]
    assert '<td style="text-align:left">a|b</td>' in out["table"]
    assert out["hr"] == "<div><p>above</p><hr><p>below</p></div>"
    assert "<script>" not in out["xss"] and "&lt;script&gt;alert(1)&lt;/script&gt;" in out["xss"]
    assert "<img" not in out["xss"] and "&lt;img" in out["xss"]
    assert out["snippet"] == "Title See README.md and bold code"


def test_ticket_refs_open_the_ticket():
    out = _run_js(r"""
const html = renderHtml('Done 4dfd84c0 and `a1b2c3d4`, see ticket-4dfd84c0, abcdefab, 12345678a, src/4dfd84c0/x, https://x.com/4dfd84c0 and [4dfd84c0](https://e.com).');
const calls = [];
ctx.fetch = async path => {
  calls.push(path);
  if (path.endsWith('deadbee1')) return { ok: false, status: 404, headers: { get: () => null }, clone() { return this; }, json: async () => ({ error: 'no such ticket' }) };
  return { ok: true, status: 200, headers: { get: () => null }, json: async () => ({ ticket: { ref: 'a1b2c3d4', project: 'Taxi' } }) };
};
ctx.location.hash = '#/c/Jarvis/chat1';
const wrap = new El('div'); wrap.append(ctx.rich('Other project `a1b2c3d4` and deadbee1'));
const find = n => n.children.flatMap(c => c instanceof El ? [c, ...find(c)] : []);
const links = find(wrap).filter(e => e.className === 'ticket-ref');
const ev = { preventDefault() {} };
links[0].listeners.click[0](ev);
await new Promise(r => setImmediate(r)); await new Promise(r => setImmediate(r));
const hash = ctx.location.hash;
links[1].listeners.click[0](ev);
await new Promise(r => setImmediate(r)); await new Promise(r => setImmediate(r));
console.log(JSON.stringify({ html, calls, hash, after: ctx.location.hash, toasts: elements.get('toasts').toHtml() }));
""".replace("const html", "(async () => { const html", 1).replace("}));\n", "}));\n})();\n"))
    html = out["html"]
    assert html.count('class="ticket-ref"') == 2  # plain and in code; not in word/path/link/branch
    assert '<code><a href="#" title="Open the ticket" class="ticket-ref">a1b2c3d4</a></code>' in html
    assert "ticket-4dfd84c0" in html and "abcdefab" in html and "12345678a" in html
    assert out["calls"][0] == "/api/tickets/a1b2c3d4"
    assert out["hash"] == "#/b/Taxi/a1b2c3d4"  # the ticket's own project (opens in its board), not the chat's
    assert out["after"] == "#/b/Taxi/a1b2c3d4"  # unknown ref opens nothing
    assert "deadbee1 isn&#39;t a ticket" in out["toasts"] or "deadbee1 isn't a ticket" in out["toasts"]


def test_style_css_has_markdown_rules():
    css = (pathlib.Path(appserver.__file__).resolve().parent.parent / "web" / "style.css").read_text()
    for selector in (".md ", ".md-file", ".md-table-wrap", ".md-task", ".bubble.me"):
        assert selector in css
