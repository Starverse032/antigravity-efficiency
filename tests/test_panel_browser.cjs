// Optional browser smoke: node --test tests/test_panel_browser.cjs
// Runs a local in-memory MCP fixture. Does not open the live host or any website.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
let playwright;
try { playwright = require('playwright'); } catch (_) {}
const program = process.env.CHROMIUM_EXECUTABLE || '/usr/bin/chromium';
const canRun = Boolean(playwright && fs.existsSync(program));
const shell = fs.readFileSync(path.join(__dirname, '../assets/panel.html'), 'utf8');
const stub = [
  'const a = { run_id: "fixture-a", run_dir: "/fixture/runs/a", thread_id: "fixture-thread-a",',
  '  display_title: "修正侧栏切换", workdir: "/fixture/repos/sea-mail", lane: "ui/sidebar",',
  '  sandbox: "read-only", status: "ok", writer_lock: "unlocked", conversation_id: "fixture-conversation" };',
  'const b = { ...a, run_id: "fixture-b", run_dir: "/fixture/runs/b", thread_id: "fixture-thread-b",',
  '  display_title: "整理接力记录", status: "queued" };',
  'const received = []; window.received = received;',
  'window.__MCP_EXT_APPS__ = { App: class {',
  '  async connect() { this.ontoolinput({arguments:{conversation_id:"fixture-conversation", workdir:"/fixture/repos/sea-mail"}}); }',
  '  getHostCapabilities() { return {serverTools:{}}; }',
  '  getHostContext() { return {theme:"dark"}; }',
  '  async callServerTool(call) {',
  '    received.push(call); const { name, arguments: args } = call;',
  '    if (name !== "codex_panel_data") return { isError: true };',
  '    if (args.action === "snapshot") return { structuredContent: { scope:args.scope,',
  '      active_conversation_id:"fixture-conversation", active_conversation_source:"explicit",',
  '      generated_at:1796270000, counts:{current_subagents:2, all_subagents:2},',
  '      runs:[a,b], review:{schema_version:1,binding:"bound",runs:[]} } };',
  '    const run = args.thread_id === b.thread_id ? b : a;',
  '    return { structuredContent: {run, turns:[{ id:run.run_id, status:run.status,',
  '      user_prompt:"只改侧栏切换，不碰权限策略。", prompt_timestamp:1796270000,',
  '      assistant_reply:"已锁定发送目标，正在回归切换。", reply_timestamp:1796270010,',
  '      steps:[{kind:"command",name:"运行本地测试",summary:"node --test tests/test_panel_selection.cjs", exit_code:0}],',
  '      changed_files:[{path:"assets/panel.html",uri:"file:///fixture/repos/sea-mail/assets/panel.html"}],',
  '      verification:{status:"passed", checks:[{index:1,status:"passed",exit_code:0},{index:2,status:"not_run"}]} }],',
  '      resume_command:"codex exec resume "+run.thread_id }};',
  '  }',
  '}, applyDocumentTheme(theme){document.documentElement.dataset.theme=theme;} };',
].join('\n');

const html = shell.replace('<!--__EXT_APPS_SDK__-->', '<script>' + stub + '</script>');
test('graphite workbench fits wide and narrow viewports and exposes only real actions', {skip: !canRun}, async () => {
  const browser = await playwright.chromium.launch({ executablePath: program, headless: true, args: ['--no-sandbox', '--no-zygote', '--single-process', '--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--disable-dev-shm-usage'] });
  const directory = process.env.PANEL_SCREENSHOTS;
  try {
    const page = await browser.newPage({ colorScheme:'dark' });
    const errors = [];
    page.on('pageerror', (error) => errors.push(String(error)));
    for (const width of [320, 390, 480, 760, 1200]) {
      await page.goto('about:blank');
      await page.setViewportSize({width,height:760});
      await page.setContent(html);
      const row = page.getByRole('button', {name:/修正侧栏切换/});
      await row.waitFor();
      assert.equal(await page.locator('.project-list').getByText('sea-mail').count(), 1);
      if (width < 760) assert.equal(await page.locator('.main-pane').isVisible(), false);
      else assert.equal(await page.locator('.main-pane').isVisible(), true);
      await row.click();
      await page.getByText('已锁定发送目标，正在回归切换。').waitFor();
      assert.equal(await page.getByRole('heading', {name:'修正侧栏切换'}).isVisible(), true);
      if (width < 760) assert.equal(await page.locator('.sidebar').isVisible(), false);
      else assert.equal(await page.locator('.sidebar').isVisible(), true);
      assert.equal(await page.getByText('变更 · 1 个文件').isVisible(), true);
      assert.equal(await page.getByText(/验收.*1 通过.*1 未运行/).isVisible(), true);
      assert.equal(await page.getByRole('button', {name:'新建任务',exact:true}).count(), 0);
      assert.equal(await page.getByRole('button', {name:'发送到主对话',exact:true}).count(), 0);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
      assert.match(await page.locator('.main-pane').evaluate((e) => getComputedStyle(e).backgroundColor), /^rgb\(23, 23, 23\)$/);
      if (directory && [390, 1200].includes(width)) await page.screenshot({path:path.join(directory,'ag-'+width+'.png')});
      await page.getByText('变更 · 1 个文件').click();
      assert.equal(await page.getByText('assets/panel.html', {exact:true}).isVisible(), true);
      await page.locator('#composerInput').fill('IME fixture');
      await page.locator('#composerInput').dispatchEvent('keydown',{key:'Enter',isComposing:true,bubbles:true});
      assert.equal(await page.evaluate(() => window.received.filter((r) => r.name === 'codex_panel_send').length), 0);
      if (width < 760) {
        await page.getByRole('button', {name:'返回子任务列表'}).click();
        await row.waitFor();
        assert.equal(await page.locator('.main-pane').isVisible(), false);
      }
      assert.deepEqual(errors, []);
    }
  } finally { await browser.close(); }
});
