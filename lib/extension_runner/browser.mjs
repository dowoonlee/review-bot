// Launch full Chromium directly, without Playwright's focus emulation.
import assert from 'node:assert/strict';
import { spawn, execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdtempSync, readFileSync, readdirSync, rmSync, existsSync } from 'node:fs';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { once } from 'node:events';

const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
async function wait(fn, label) {
  for (let i = 0; i < 100; i++) {
    try { const value = await fn(); if (value) return value; } catch {}
    await delay(100);
  }
  throw new Error(`harness: ${label} unavailable`);
}

class CDP {
  constructor(socket) {
    this.socket = socket;
    this.pending = new Map();
    this.id = 0;
    socket.addEventListener('message', event => {
      const message = JSON.parse(event.data);
      const pending = this.pending.get(message.id);
      if (!pending) return;
      this.pending.delete(message.id);
      clearTimeout(pending.timer);
      if (message.error) pending.reject(new Error(JSON.stringify(message.error)));
      else pending.resolve(message.result);
    });
  }
  async send(method, params = {}, sessionId) {
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => { this.pending.delete(id); reject(new Error(`harness: CDP timeout ${method}`)); }, 120000);
      this.pending.set(id, {resolve, reject, timer});
      this.socket.send(JSON.stringify({id, method, params, sessionId}));
    });
  }
  async evaluate(sessionId, expression) {
    const result = await this.send('Runtime.evaluate', {expression, awaitPromise: true, returnByValue: true}, sessionId);
    if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text);
    return result.result.value;
  }
}

const temporary = mkdtempSync(join(tmpdir(), 'review-extension-'));
let chrome, socket, server;
try {
  const [input, mode, scenario] = process.argv.slice(2);
  let extension = resolve(input);
  if (input.endsWith('.zip')) {
    extension = join(temporary, 'extension');
    // Python zipfile extracts within the disposable directory (no host mounts).
    execFileSync('python', ['-m', 'zipfile', '-e', resolve(input), extension]);
  }
  const manifest = JSON.parse(readFileSync(join(extension, 'manifest.json'), 'utf8'));
  assert.ok(manifest.key, 'harness: extension manifest key required');
  const id = createHash('sha256').update(Buffer.from(manifest.key, 'base64')).digest('hex').slice(0, 32).replace(/./g, c => String.fromCharCode(97 + parseInt(c, 16)));
  const profile = join(temporary, 'profile');
  const binaries = readdirSync('/ms-playwright').filter(p => /^chromium-\d+$/.test(p)).flatMap(p => ['chrome-linux/chrome', 'chrome-linux64/chrome'].map(b => join('/ms-playwright', p, b))).filter(existsSync);
  assert.ok(binaries.length, 'harness: Chromium executable unavailable');
  console.log(execFileSync(binaries.at(-1), ['--version'], {encoding: 'utf8'}).trim());
  chrome = spawn(binaries.at(-1), ['--no-sandbox', '--disable-dev-shm-usage', '--no-first-run', '--no-default-browser-check', '--disable-background-networking', '--no-proxy-server', `--user-data-dir=${profile}`, '--remote-debugging-port=0', `--disable-extensions-except=${extension}`, `--load-extension=${extension}`, '--window-size=1000,800', 'about:blank'], {stdio: ['ignore', 'ignore', 'ignore']});
  const portFile = await wait(() => readFileSync(join(profile, 'DevToolsActivePort'), 'utf8'), 'DevTools endpoint');
  const [port, endpoint] = portFile.trim().split('\n');
  socket = new WebSocket(`ws://127.0.0.1:${port}${endpoint}`);
  await once(socket, 'open');
  const cdp = new CDP(socket);
  const page = manifest.side_panel?.default_path || manifest.options_ui?.page || manifest.action?.default_popup;
  assert.ok(page, 'harness: no extension page available');
  const target = await cdp.send('Target.createTarget', {url: `chrome-extension://${id}/${page}`, background: true});
  const {sessionId} = await cdp.send('Target.attachToTarget', {targetId: target.targetId, flatten: true});
  const evaluate = expression => cdp.evaluate(sessionId, expression);
  const loaded = await wait(() => evaluate('globalThis.chrome?.runtime?.getManifest?.()?.version'), 'extension page');
  assert.equal(loaded, manifest.version);
  console.log(`extension ${id} ${loaded} loaded`);
  if (mode === 'scenario') {
    const { default: run } = await import(pathToFileURL(resolve(scenario)).href);
    assert.equal(typeof run, 'function', 'harness: scenario default export must be a function');
    await run({ cdp, evaluate, sessionId, extensionId: id, manifest, assert, wait });
    console.log('extension scenario completed');
  } else if (mode === 'mouse') {
    server = createServer((_req, res) => {
      res.setHeader('Content-Type', 'text/html');
      res.end(`<style>body{margin:0}button{width:400px;height:250px}</style><button id="target">test</button><script>window.events=[];for(const type of ['mousemove','mousedown','mouseup','click','contextmenu'])document.addEventListener(type,e=>{events.push({type,button:e.button});if(type==='contextmenu')e.preventDefault()});</script>`);
    });
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    const url = `http://127.0.0.1:${server.address().port}/`;
    const results = await evaluate(`(async()=>{
      const { executeCdpCommand, releaseBrowserTarget } = await import(chrome.runtime.getURL('src/cdpExecutor.mjs'));
      const front = await chrome.tabs.create({url:${JSON.stringify(url)},active:true});
      const results=[];
      for(const command of [
        {method:'C2.clickAt',params:{x:100,y:100}},
        {method:'C2.clickRef',params:{text:'test'}},
        {method:'C2.clickAt',params:{x:100,y:100,button:'right'}},
        {method:'C2.hover',params:{x:100,y:100}},
        {method:'C2.drag',params:{from:{x:100,y:100},to:{x:180,y:160},steps:3}},
        {method:'Input.dispatchMouseEvent',params:{type:'mousePressed',x:100,y:100,button:'left',clickCount:1}}]){
        const tab=await chrome.tabs.create({url:${JSON.stringify(url)},active:false});
        const inspect=async()=> (await chrome.scripting.executeScript({target:{tabId:tab.id},world:'MAIN',func:()=>({visibility:document.visibilityState,events:window.events})}))[0].result;
        let before;
        for(let i=0;i<100;i++){try{before=await inspect();if(before.events)break}catch{}await new Promise(r=>setTimeout(r,50));}
        if(!before?.events||before.visibility!=='hidden')throw Error('harness: target is not a loaded background tab '+JSON.stringify(before));
        await chrome.storage.local.set({sharedTabIds:[tab.id]});
        const start=performance.now();
        let error;try{await executeCdpCommand(chrome,{...command,tabId:tab.id,retain:true});if(command.method==='Input.dispatchMouseEvent')await executeCdpCommand(chrome,{...command,params:{...command.params,type:'mouseReleased'},tabId:tab.id,retain:true});}catch(e){error=String(e);}
        const after=await inspect();
        const active=(await chrome.tabs.query({active:true,windowId:front.windowId}))[0]?.id;
        results.push({method:command.method,button:command.params.button,events:after.events,ms:Math.round(performance.now()-start),frontPreserved:active===front.id,error});
        await releaseBrowserTarget(chrome,tab.id);await chrome.tabs.remove(tab.id);
      }return results;
    })()`);
    console.log(JSON.stringify(results));
    const expected = [['mousedown','mouseup','click'],['mousedown','mouseup','click'],['mousedown','contextmenu','mouseup'],['mousemove'],['mousedown','mousemove','mouseup'],['mousedown','mouseup','click']];
    assert.equal(results.length, expected.length);
    for (const [i, row] of results.entries()) {
      assert.ok(!row.error && row.frontPreserved, `extension command failed or switched active tab: ${JSON.stringify(row)}`);
      let cursor = 0;
      for (const type of expected[i]) {
        const index = row.events.findIndex((e, j) => j >= cursor && e.type === type);
        assert.ok(index >= 0, `${row.method} ${row.button || ''}: missing or out-of-order ${type}`);
        cursor = index + 1;
      }
    }
  }
} finally {
  socket?.close();
  server?.close();
  if (chrome) { chrome.kill('SIGTERM'); await Promise.race([once(chrome, 'exit'), delay(3000)]); if (chrome.exitCode === null) chrome.kill('SIGKILL'); }
  rmSync(temporary, {recursive:true,force:true,maxRetries:3,retryDelay:100});
}
