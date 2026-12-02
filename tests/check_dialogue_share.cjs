// Run against the local development server: node tests/check_dialogue_share.cjs
const {spawn} = require('node:child_process');
const {mkdtempSync,rmSync} = require('node:fs');
const {tmpdir} = require('node:os');
const {join} = require('node:path');
const assert = require('node:assert/strict');
const profile=mkdtempSync(join(tmpdir(),'laplace-dialogue-'));
const chrome=spawn(process.env.CHROME_BIN || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',['--headless','--no-first-run','--remote-debugging-port=18449','--user-data-dir='+profile,'about:blank'],{stdio:'ignore'});
const wait=ms=>new Promise(r=>setTimeout(r,ms));
const base=process.env.LAPLACE_TEST_URL || 'http://127.0.0.1:8000';
(async()=>{
try{
 let tabs;
 for(let i=0;i<50;i++){try{tabs=await(await fetch('http://127.0.0.1:18449/json/list')).json();break;}catch{await wait(100);}}
 const socket=new WebSocket(tabs[0].webSocketDebuggerUrl);
 await new Promise((ok,fail)=>{socket.onopen=ok;socket.onerror=fail;});
 const pending=new Map();let next=0;
 let fixtureError;
 socket.onmessage=({data})=>{
  const m=JSON.parse(data);
  if(m.method==='Fetch.requestPaused'){
   // Supply a tiny PNG without relying on CDN reachability. Chrome still enforces page CSP.
   call('Fetch.fulfillRequest',{requestId:m.params.requestId,responseCode:200,
    responseHeaders:[{name:'Content-Type',value:'image/png'}],
    body:'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aJZkAAAAASUVORK5CYII='}).catch(error=>{fixtureError=error;});
   return;
  }
  pending.get(m.id)?.(m);pending.delete(m.id);
 };
 const call=async(method,params={})=>{const id=++next;const p=new Promise(r=>pending.set(id,r));socket.send(JSON.stringify({id,method,params}));const r=await p;if(r.error)throw Error(JSON.stringify(r.error));return r.result;};
 const js=async(expression)=>{const p=await call('Runtime.evaluate',{expression,awaitPromise:true,returnByValue:true});if(p.exceptionDetails)throw Error(JSON.stringify(p.exceptionDetails));return p.result.value;};
 const click=id=>js(`document.getElementById(${JSON.stringify(id)}).click()`);
 const until=async(expr)=>{for(let i=0;i<50;i++){if(await js(expr))return;await wait(100);}throw Error('Not ready: '+expr);};
 const messages=[{role:'user',text:'保留这道问题'},{role:'assistant',html:'<p>保留卡片</p>',text:'保留卡片',display:{类型:'礼装',项目:[{名称:'万华镜',头像:'https://static.atlasacademy.io/JP/Faces/f_94003400.png',基础:{满级ATK:2000},礼装效果:[{名称:'初始NP',效果:[{效果:'充能',数值:'80%'}]}]}]}},{role:'user',text:'不分享这个追问'}];
 await call('Page.navigate',{url:base});
 await until('typeof restoreSession === "function"');
 assert(await js('document.getElementById("share-tail").hidden'));
 await js(`localStorage.setItem('laplace_chat_history',JSON.stringify([{id:'sample',timestamp:Date.now(),messages:${JSON.stringify(messages)}}]));restoreSession('sample');`);
 assert(await js(`(() => {
  const tail=document.getElementById('share-tail');
  const chat=document.getElementById('chat-messages');
  const button=document.getElementById('share-btn');
  const {width,height}=button.getBoundingClientRect();
  return !tail.hidden && !document.querySelector('.header-actions #share-btn') && width>=44 && height>=44
    && tail.getBoundingClientRect().top>=chat.getBoundingClientRect().bottom;
 })()`));
 await js('isProcessing=true;updateShareEntry()');
 assert(await js('document.getElementById("share-tail").hidden'));
 await js('isProcessing=false;updateShareEntry()');
 await click('share-btn');
 assert(await js('document.getElementById("share-next").disabled && !document.querySelector(".share-picker input:checked")'));
 await js('document.querySelectorAll(".share-picker input")[0].click();document.querySelectorAll(".share-picker input")[1].click()');
 for(const width of [1280,390,320]){
  await call('Emulation.setDeviceMetricsOverride',{width,height:844,deviceScaleFactor:1,mobile:false});
  assert(await js('document.documentElement.scrollWidth<=innerWidth && document.getElementById("share-select-bar").scrollWidth<=innerWidth'),`horizontal overflow: ${width}`);
  assert(await js(`[...document.querySelectorAll('.share-picker')].every(picker => {
   const rect=picker.getBoundingClientRect();
   const content=picker.parentElement.querySelector('.message-content').getBoundingClientRect();
   const first=document.querySelector('.share-picker').getBoundingClientRect();
   return rect.left===first.left && rect.right<=content.left && rect.width>=44 && rect.height>=44;
  })`),`selection boxes should align in the same left column: ${width}`);
 }
 await click('share-next');
 const preview=await js('document.getElementById("share-preview-messages").innerText');
 assert(preview.includes('万华镜')&&preview.includes('80%')&&!preview.includes('不分享这个追问'));
 await click('share-back');
 assert.equal(await js('document.querySelectorAll(".share-picker input:checked").length'),2);
 await click('share-next');await click('share-confirm');await click('share-create');
 await until('!document.getElementById("share-manage-panel").hidden');
 const url=await js('document.getElementById("share-link").value');
 const id=new URL(url).pathname.split('/').pop();
 const raw=await(await fetch(`${base}/api/shares/${id}`)).json();
 assert.equal(raw.messages[1].display.项目[0].头像,'https://static.atlasacademy.io/JP/Faces/f_94003400.png');
 assert.equal(raw.messages.length,2);assert(!JSON.stringify(raw).includes('不分享这个追问'));assert(!raw.revoke_key);
 await call('Fetch.enable',{patterns:[{urlPattern:'https://static.atlasacademy.io/JP/Faces/f_94003400.png'}]});
 await call('Page.navigate',{url});
 await until('document.body?.innerText.includes("万华镜") && document.body.innerText.includes("80%")');
 assert(!(await js('document.body.innerText.includes("不分享这个追问")')));
 assert.equal(await js('document.querySelector(".share-card-value")?.textContent'),'80%');
 await js('document.querySelector(".share-face")?.scrollIntoView()');
 await until('document.querySelector(".share-face")?.naturalWidth > 0');
 assert.ifError(fixtureError);
 await call('Page.navigate',{url:base});
 await until('document.readyState === "complete" && typeof restoreSession === "function"');
 await js('restoreSession("sample")');
 await click('share-btn');
 assert(await js('!document.getElementById("share-select-bar").hidden && !document.getElementById("share-dialog").open'));
 await click('share-cancel');await click('history-btn');await click('share-history-manage');
 await click('share-revoke');await click('share-confirm-revoke');
 for(let i=0;i<20;i++){if((await fetch(`${base}/api/shares/${id}`)).status===404){socket.close();console.log('Sender, preview, recipient, selective snapshot, revoke, 320/390/1280 widths: PASS');return;}await wait(100);}
 throw Error('Revocation did not take effect');
}finally{chrome.kill();await wait(350);rmSync(profile,{recursive:true,force:true,maxRetries:4});}
})().catch(e=>{console.error(e);process.exitCode=1;});
