// CHROME_BIN='/path/to/chrome' node --test tests/test_share_recipient.cjs
const assert = require('node:assert/strict');
const { execFile } = require('node:child_process');
const { mkdtemp, readFile, rm } = require('node:fs/promises');
const http = require('node:http');
const path = require('node:path');
const { test } = require('node:test');
const { promisify } = require('node:util');

const root = path.resolve(__dirname, '..');
const chrome = process.env.CHROME_BIN;
const idFor = key => key.padEnd(22, '_');
const messages = [
  { role: 'assistant', text: '**回复**\n\n| 项目 | 数值 |\n|---|---|\n| 充能 | 30% |\n\n<img src="/unexpected" onerror="window.bad = true">\n\n[外链](/unexpected) ![图](/unexpected)' },
  { role: 'user', text: '<b>第二条</b>' },
  { role: 'assistant', text: '', display: { 类型: '共享队伍', 关卡: { 名称: '冠位研钻战' }, 推荐编队: [{ 编队: [{ 位置: '前排 1', 从者: '水梣' }], 回合: [{ 回合: 1, 操作: ['水梣：技能1'] }] }, { 来源: 'Chaldea' }] } },
  { role: 'assistant', text: '', display: { 类型: '从者', 项目: [{ 名称: '术呆', 技能: [{ 名称: '希望的领导力', 效果: [{ 效果: '充能', 数值: '30%' }] }], 头像: '/unexpected' }] } },
  { role: 'assistant', text: '', display: { 类型: '从者列表', 总数: 20, 项目: Array.from({ length: 7 }, (_, i) => ({ 名称: `候选 ${i + 1}` })) } },
  { role: 'assistant', text: '', display: { 类型: '从者对比', 项目: [{ 名称: '村正' }, { 名称: '伊吹童子' }] } },
  { role: 'assistant', text: '旧分享纯文字', display: { 类型: '新版结果', 隐藏字段: '不展示' } },
];
const harness = `<!doctype html><p id="result">RUNNING</p>
<iframe id="view" width="375" height="750"></iframe>
<script>
(async () => {
  const view = document.getElementById('view');
  const check = (ok, label) => { if (!ok) throw Error(label); };
  const open = async url => {
    await new Promise(resolve => { view.onload = resolve; view.src = url; });
    const doc = view.contentDocument;
    const headline = () => doc.querySelector('#share-state-title').textContent;
    for (let i = 0; i < 100 && headline() === '正在打开分享…' && !doc.querySelector('#share-state').hidden; i++) {
      await new Promise(resolve => setTimeout(resolve, 20));
    }
    return doc;
  };
  try {
    const doc = await open('/share/${idFor('live')}');
    const content = doc.querySelector('#share-transcript');
    check(!content.hidden && content.children.length === 7, 'message count');
    check(content.firstElementChild.querySelector('strong').textContent === '回复', 'markdown strong');
    check(content.querySelector('td:last-child').textContent === '30%', 'markdown table');
    check(content.children[1].textContent === '<b>第二条</b>', 'user is literal and second');
    check(content.textContent.includes('<img src=') && !content.querySelector('img, script, a, form, input, button'), 'inert content');
    check(content.children[2].querySelectorAll('details')[0].open && !content.children[2].querySelectorAll('details')[1].open, 'team disclosures');
    check(content.children[2].textContent.includes('水梣：技能1'), 'team operations');
    check(content.children[3].textContent.includes('希望的领导力'), 'servant skill');
    check(content.children[4].querySelector('details').textContent.includes('候选 7'), 'list overflow');
    check(content.querySelector('.share-compare').children.length === 2, 'comparison');
    check(content.lastElementChild.textContent === '旧分享纯文字', 'unknown type uses text');
    check(!doc.querySelector('#share-copy').hidden && !doc.querySelector('form'), 'read-only controls');
    check(doc.querySelector('meta[name=robots]').content.includes('noindex'), 'noindex');
    check(doc.documentElement.scrollWidth <= view.clientWidth, 'no mobile horizontal overflow');
    const badURL = await open('/share.html?id=%2Fnot-valid');
    check(badURL.querySelector('#share-state-title').textContent === '无法打开分享', 'invalid id');
    const gone = await open('/share/${idFor('gone')}');
    check(gone.querySelector('#share-state-title').textContent === '分享链接已失效', 'revoked');
    const broken = await open('/share.html?id=${idFor('malformed')}');
    check(broken.querySelector('#share-state-title').textContent === '无法读取分享内容', 'invalid snapshot');
    const unavailable = await open('/share/${idFor('down')}');
    check(!unavailable.querySelector('#share-retry').hidden, 'retry for service failure');
    document.getElementById('result').textContent = 'PASS';
  } catch (error) {
    document.getElementById('result').textContent = 'FAIL: ' + error.message;
  }
})();
</script>`;

test('share recipient renders only the snapshot; loading uses anonymous GET', { skip: !chrome }, async () => {
  const requests = [];
  const profile = await mkdtemp(path.join(root, '.share-chrome-'));
  const server = http.createServer(async (req, res) => {
    const route = new URL(req.url, 'http://localhost').pathname;
    requests.push({ route, method: req.method, cookie: req.headers.cookie, referer: req.headers.referer });
    if (route === '/harness') {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Set-Cookie': 'probe=present; Path=/' }).end(harness);
    } else if (route.startsWith('/api/shares/')) {
      const id = route.split('/').pop();
      res.writeHead(id === idFor('gone') ? 404 : id === idFor('down') ? 503 : 200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ messages: id === idFor('malformed') ? [{ role: 'admin', text: 'ignore' }] : messages }));
    } else {
      const file = route.startsWith('/share/') ? '/share.html' : route;
      const contentTypes = { '.html': 'text/html; charset=utf-8', '.css': 'text/css', '.js': 'text/javascript', '.svg': 'image/svg+xml' };
      try {
        const data = await readFile(path.join(root, 'demo', file));
        res.writeHead(200, { 'Content-Type': contentTypes[path.extname(file)] }).end(data);
      } catch {
        res.writeHead(404).end();
      }
    }
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  try {
    const { stdout } = await promisify(execFile)(chrome, [
      '--headless', '--disable-gpu', '--no-first-run', '--disable-background-networking', `--user-data-dir=${profile}`,
      '--dump-dom', '--virtual-time-budget=8000', `http://127.0.0.1:${server.address().port}/harness`,
    ], { timeout: 30000 });
    assert.match(stdout, /<p id="result">PASS<\/p>/);
    assert.ok(!requests.some(req => req.route === '/unexpected'));
    assert.deepEqual(requests.filter(req => req.route.startsWith('/api/')), ['live', 'gone', 'malformed', 'down'].map(id => ({
      route: `/api/shares/${idFor(id)}`, method: 'GET', cookie: undefined, referer: undefined,
    })));
  } finally {
    await new Promise(resolve => server.close(resolve));
    await rm(profile, { recursive: true, force: true });
  }
});
