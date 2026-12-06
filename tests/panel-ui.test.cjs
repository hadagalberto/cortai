const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

function pageScript(name) {
  const file = fs.readFileSync(path.join(__dirname, '..', 'cortai', name), 'utf8');
  return file.split('<script>')[1].split('</script>')[0];
}

function settingsPage(globals = {}) {
  const script = pageScript('pages.py').replace(/\bload\(\);\s*$/, '');
  const context = vm.createContext({ window: { addEventListener() {} }, ...globals });
  vm.runInContext(script, context, { timeout: 1000 });
  return context;
}

test('settings renders configured labels and values as text', { timeout: 4000 }, () => {
  const page = settingsPage();
  const renderInPage = code => vm.runInContext(code, page, { timeout: 1000 });
  page.sample = '"<&>';
  renderInPage('S = {entries:[sample], branding:{art:{image:sample, opacity:sample}}};');

  // HTML character references preserve literal text in a double-quoted attribute
  // and in element text. https://html.spec.whatwg.org/multipage/syntax.html#syntax-attributes
  assert.equal(renderInPage('options([sample])'), '<option>&quot;&lt;&amp;&gt;</option>');
  assert.match(renderInPage('control({p:"entries", t:"list"})'), /value="&quot;&lt;&amp;&gt;"/);
  assert.match(renderInPage('templateHtml()'), /id="artname">&quot;&lt;&amp;&gt;<\/div>/);
});

test('settings keeps the latest preview and releases the previous object URL', { timeout: 4000 }, async () => {
  const image = { src: 'blob:old' };
  const elements = {
    preview: image, ph: { style: {} }, hook: { value: 'fixture' },
    layout: { value: 'game' }, assign: { value: '' },
  };
  const pending = [];
  const released = [];
  const page = settingsPage({
    document: { getElementById: id => elements[id] },
    // The preview needs a formatted date, independent of the runner's clock and ICU.
    Date: class {
      toLocaleDateString() { return '06/12/2026'; }
    },
    fetch: () => new Promise(resolve => pending.push(resolve)),
    URL: {
      createObjectURL: value => 'blob:' + value,
      revokeObjectURL: value => released.push(value),
    },
  });
  const [first, second] = vm.runInContext('S = {}; [refreshPreview(), refreshPreview()]', page, { timeout: 1000 });
  assert.equal(pending.length, 2);
  pending[1]({ ok: true, blob: async () => 'new' });
  await second;
  pending[0]({ ok: true, blob: async () => 'stale' });
  await first;
  // A delayed response cannot replace the preview for a later edit.
  assert.equal(image.src, 'blob:new');
  assert.deepEqual(released, ['blob:old']);
});

test('home reports a stop failure and refreshes the stream list', { timeout: 4000 }, async () => {
  const alerts = [];
  const requests = [];
  const responses = [
    { ok: false, json: async () => ({ error: 'live nao cadastrada' }) },
    { ok: true },
  ];
  const page = vm.createContext({
    document: { getElementById: () => ({ addEventListener() {} }) },
    confirm: () => true,
    alert: message => alerts.push(message),
    fetch: async (url, options) => {
      requests.push([url, options.method]);
      return responses.shift();
    },
  });
  const script = pageScript('pages_home.py').replace(/tick\(\);setInterval\(tick,3000\);\s*$/, '');
  vm.runInContext(script, page, { timeout: 1000 });
  vm.runInContext('tick = () => { refreshes += 1; }; var refreshes = 0;', page, { timeout: 1000 });

  // A stale stream can return 404. Show its reason and refresh state, then allow a successful stop.
  await vm.runInContext('stopStream("demo")', page, { timeout: 1000 });
  await vm.runInContext('stopStream("demo")', page, { timeout: 1000 });
  assert.deepEqual(alerts, ['live nao cadastrada']);
  assert.deepEqual(requests, [
    ['/api/streams/demo/stop', 'POST'],
    ['/api/streams/demo/stop', 'POST'],
  ]);
  assert.equal(page.refreshes, 2);
});
