// Only this worker owns the native port. No page messages or persistent grants.
let current;
function end(g) {
  if (!g || current !== g) return;
  current = null;
  g.port.disconnect();
  chrome.action.setTitle({tabId:g.tab,title:'授权当前网页'}).catch(() => {});
  chrome.action.setBadgeText({tabId:g.tab, text:''}).catch(() => {});
}
chrome.tabs.onRemoved.addListener(id => { if (current?.tab === id) end(current); });
chrome.tabs.onUpdated.addListener((id, change, tab) => {
  if (current?.tab !== id) return;
  // After a cross-origin navigation Chrome can omit the URL when activeTab is lost.
  if (change.url || change.status === 'complete') {
    try { if (new URL(change.url || tab.url).origin === current.origin) return; } catch {}
    end(current);
  }
});
chrome.action.onClicked.addListener(tab => {
  const toggle = current?.tab === tab.id;
  end(current);
  if (toggle || tab.incognito || !/^https?:\/\//i.test(tab.url || '')) return;
  const port = chrome.runtime.connectNative('xyz.hnm.tab');
  const g = current = {tab:tab.id, origin:new URL(tab.url).origin, port, nonce:crypto.randomUUID()};
  port.onDisconnect.addListener(() => {
    const err = chrome.runtime.lastError;
    if (current === g) {
      current = null;
      chrome.action.setBadgeText({tabId:g.tab,text:'OFF'}).catch(() => {});
      chrome.action.setTitle({tabId:g.tab,title:err?.message || '网页控制已停止；检查连接器后可再次授权'}).catch(() => {});
    }
  });
  port.onMessage.addListener(async m => {
    if (current !== g) return;
    if (m.ready) {
      chrome.action.setBadgeText({tabId:g.tab,text:'ON'}).catch(() => {});
      chrome.action.setTitle({tabId:g.tab,title:'当前网页已授权，点击撤销'}).catch(() => {});
      return;
    }
    try {
      const [frame] = await chrome.scripting.executeScript({target:{tabId:g.tab},injectImmediately:true,func:pageAction,args:[g.origin,g.nonce,m.action,m.params,Date.now()+3000]});
      if (current === g) port.postMessage({id:m.id,...frame.result});
    } catch {
      if (current === g) port.postMessage({id:m.id,error:'页面不可访问，请在目标网页重新授权'});
    }
  });
  port.postMessage({origin:g.origin});
});

// Executed in an isolated world, in the top frame only. References never enter the DOM.
function pageAction(origin, grant, action, p, deadline) {
  if (Date.now() > deadline || !document.body) return {error:'页面尚未就绪或请求已超时，请重新读取网页'};
  if (location.origin !== origin || document.visibilityState !== 'visible') return {error:'请将已授权网页置于前台'};
  const allowed = 'a[href],button,input,textarea,select,[role="button"]';
  const editable = e => e instanceof HTMLTextAreaElement || (e instanceof HTMLInputElement && ['text','search'].includes(e.type));
  const visible = e => e.isConnected && e.getClientRects().length && getComputedStyle(e).visibility === 'visible' && !e.closest('[hidden],[inert],[aria-hidden="true"]');
  const safe = e => visible(e) && !e.disabled && !(e instanceof HTMLInputElement && !['text','search','submit','button'].includes(e.type)) && !e.closest('[contenteditable=true],label') && !/password|one-time-code|cc-|current-password|new-password/i.test(e.autocomplete || '');
  // Return a human-readable reference for the local approval dialog. Bind it to
  // the actual node and its target so relabeling/replacing it invalidates approval.
  const label = e => (e.getAttribute('aria-label') || e.innerText || e.placeholder || e.name || e.type || e.localName).replace(/\s+/g,' ').trim().slice(0,64);
  const target = e => [label(e), e.type, e.closest('a[href]')?.href, e.form?.action, e.formAction].join('\n');
  const manual = e => e.form?.querySelector('input[type=password]') || /支付|付款|购买|密码|验证码|pay now|checkout|password|one.time.code/i.test([e.autocomplete,e.name,label(e)].join(' '));
  if (action === 'browser.snapshot') {
    const refs = new Map(), prefix = crypto.randomUUID();
    globalThis.hnmTabRefs = {grant,refs};
    const elements = [];
    for (const e of document.querySelectorAll(allowed)) {
      if (!safe(e) || manual(e)) continue;
      const selector = `${prefix}:${elements.length} ${label(e)}`;
      refs.set(selector,{e,target:target(e)});
      elements.push({selector,tag:e.localName,text:label(e)});
      if (elements.length === 64) break;
    }
    let text = '';
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let i=0,node; i<10000 && text.length<4600 && (node=walker.nextNode()); i++) {
      const p=node.parentElement;
      if (!p || p.closest('script,style,noscript,input,textarea,select,[contenteditable],template') || !visible(p)) continue;
      const value=node.textContent.slice(0,4600).trim(); if(value) text += value+' ';
    }
    return {result:{title:document.title.slice(0,160), origin, text:text.slice(0,4600), elements}};
  }
  if (action === 'browser.open') {
    const url = new URL(p.url);
    if (!/^https?:$/.test(url.protocol) || url.origin !== origin || url.username || url.password) return {error:'只能在已授权站点内导航'};
    location.assign(url.href); return {result:{opened:true}};
  }
  const state = globalThis.hnmTabRefs, ref = state?.grant === grant && state.refs.get(p.selector), e=ref?.e;
  if (!e || !safe(e) || manual(e) || ref.target !== target(e)) return {error:'目标已变化，请重新读取网页'};
  if (action === 'browser.click') {
    const a = e.closest('a[href]');
    if (a && (!/^https?:$/.test(a.protocol) || a.origin !== origin || a.username || a.password)) return {error:'外部链接请在本机打开并重新授权'};
    e.click(); return {result:{clicked:true}};
  }
  if (action === 'browser.type' && editable(e) && !e.readOnly && typeof p.text === 'string' && p.text.length <= 8192) {
    const proto = e instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto,'value').set.call(e,p.text);
    e.dispatchEvent(new Event('input',{bubbles:true})); e.dispatchEvent(new Event('change',{bubbles:true}));
    return {result:{typed:true}};
  }
  return {error:'不支持该网页操作或输入框'};
}
