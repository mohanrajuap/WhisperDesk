"""LAN phone/browser web server + SSE real-time push + embedded Phone UI."""

import json
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import config
from config import log
from llm import check_connections
from state import STATE

# Wired by main.py before starting the server.
CONTROLLER = None
MAIN_WINDOW = None
MIN_WINDOW = None
WEB_SERVER = None


PHONE_HTML = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Voice Answer</title>
<style>
  :root{
    color-scheme: dark;
    --bg:#090c12; --surface:#111622; --surface2:#182030;
    --border:rgba(255,255,255,.07); --border2:rgba(255,255,255,.13);
    --text:#eef2ff; --muted:#8c98b3; --faint:#59647d;
    --accent:#8b5cf6; --accent2:#6366f1; --green:#10b981;
    --red:#ef4444; --amber:#f59e0b; --sky:#38bdf8;
  }
  *{ box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
  body{
    margin:0;
    font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;
    color:var(--text);
    background:
      radial-gradient(1000px 440px at 100% -10%, rgba(124,58,237,.18), transparent 60%),
      radial-gradient(760px 420px at -10% 0%, rgba(56,189,248,.11), transparent 55%),
      var(--bg);
    background-attachment:fixed;
  }
  .wrap{ max-width:640px; margin:0 auto; padding:0 14px 48px; }
  header{
    position:sticky; top:0; z-index:5;
    display:flex; align-items:center; gap:10px;
    padding:14px 4px 12px; margin-bottom:6px;
    background:linear-gradient(var(--bg) 60%, rgba(9,12,18,.55) 90%, transparent);
    backdrop-filter:blur(10px); -webkit-backdrop-filter:blur(10px);
  }
  .brand{ display:flex; align-items:center; gap:10px; font-weight:800; font-size:16.5px; letter-spacing:.2px; }
  .brand .logo{
    width:28px; height:28px; border-radius:9px;
    background:linear-gradient(135deg,var(--accent2),var(--accent));
    display:flex; align-items:center; justify-content:center;
    box-shadow:0 6px 18px rgba(124,58,237,.45);
  }
  .badge{
    margin-left:auto; font-size:11.5px; font-weight:700; letter-spacing:.03em;
    padding:6px 12px 6px 10px; border-radius:999px;
    display:inline-flex; align-items:center; gap:7px;
    background:rgba(16,185,129,.14); color:#6ee7b7; border:1px solid rgba(16,185,129,.3);
  }
  .badge::before{
    content:''; width:7px; height:7px; border-radius:50%;
    background:currentColor; box-shadow:0 0 9px currentColor;
  }
  .badge.voice,.badge.muted{ background:rgba(239,68,68,.16); color:#fca5a5; border-color:rgba(239,68,68,.35); }
  .badge.text{ background:rgba(56,189,248,.16); color:#7dd3fc; border-color:rgba(56,189,248,.34); }
  .badge.processing{ background:rgba(245,158,11,.16); color:#fcd34d; border-color:rgba(245,158,11,.35); }

  .wave{ display:flex; align-items:center; gap:3px; height:24px; margin-left:10px; opacity:0; transition:opacity .2s ease; }
  .wave.on{ opacity:1; }
  .wave span{
    width:3.5px; height:6px; border-radius:2px;
    background:linear-gradient(180deg,var(--accent),var(--accent2));
    box-shadow:0 0 8px rgba(139,92,246,.55);
    animation:eq .85s ease-in-out infinite; animation-play-state:paused;
  }
  .wave.on span{ animation-play-state:running; }
  .wave span:nth-child(1){ animation-duration:.7s; }
  .wave span:nth-child(2){ animation-duration:.95s; animation-delay:.18s; }
  .wave span:nth-child(3){ animation-duration:.8s; animation-delay:.06s; }
  .wave span:nth-child(4){ animation-duration:1.05s; animation-delay:.26s; }
  .wave span:nth-child(5){ animation-duration:.76s; animation-delay:.12s; }
  @keyframes eq{ 0%,100%{ height:6px; } 50%{ height:22px; } }

  .scan{
    margin-left:10px; width:28px; height:20px; border-radius:5px; flex:none;
    border:1px solid var(--border2); position:relative; overflow:hidden;
    opacity:0; transition:opacity .2s ease;
  }
  .scan.on{ opacity:1; }
  .scan::after{
    content:''; position:absolute; left:0; right:0; top:-3px; height:3px;
    box-shadow:0 0 8px var(--accent);
    background:linear-gradient(90deg,transparent,var(--accent),transparent);
    animation:scanmove 1s ease-in-out infinite;
  }
  @keyframes scanmove{ 0%{ top:-3px; } 50%{ top:18px; } 100%{ top:-3px; } }

  .panel{
    background:var(--surface); border:1px solid var(--border); border-radius:16px;
    padding:9px; display:flex; flex-direction:column; gap:7px;
    box-shadow:0 12px 36px rgba(0,0,0,.4);
  }
  .row{ display:flex; gap:7px; }
  select,.btn{ height:36px; border-radius:10px; font-size:12.5px; font-weight:600; font-family:inherit; }
  select{
    flex:1; min-width:0; padding:0 32px 0 12px; color:var(--text);
    border:1px solid var(--border2); -webkit-appearance:none; appearance:none;
    background:var(--surface2) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='8'%3E%3Cpath d='M1 1l5 5 5-5' stroke='%238c98b3' stroke-width='1.7' fill='none' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E") no-repeat right 11px center;
  }
  .btn{
    flex:1; border:1px solid transparent; color:#fff; cursor:pointer;
    display:flex; align-items:center; justify-content:center;
    transition:transform .06s ease, filter .15s ease;
  }
  .btn:active{ transform:scale(.97); filter:brightness(1.12); }
  #reaskbtn{ background:linear-gradient(135deg,var(--accent2),var(--accent)); box-shadow:0 6px 18px rgba(124,58,237,.32); }
  #shotbtn{ background:linear-gradient(135deg,#0284c7,#10b981); }
  #autobtn{ background:linear-gradient(135deg,#0f766e,#10b981); }
  #autobtn.on{ background:linear-gradient(135deg,#0284c7,#38bdf8); color:#041016; }
  #navbtn{ background:var(--surface2); color:var(--text); border-color:var(--border2); }
  #navbtn.on{ background:linear-gradient(135deg,#6d28d9,#8b5cf6); color:#fff; border-color:transparent; }
  #livebtn{ background:linear-gradient(135deg,#2563eb,#38bdf8); }
  #livebtn.on{ background:linear-gradient(135deg,#dc2626,#ef4444); }
  #checkbtn,#mutebtn,#minbtn{ background:var(--surface2); color:var(--text); border-color:var(--border2); }
  #mutebtn.muted{ background:linear-gradient(135deg,#dc2626,#ef4444); color:#fff; border-color:transparent; }
  #killbtn{ background:rgba(239,68,68,.18); color:#fca5a5; border-color:rgba(239,68,68,.35); }

  .qline{ margin:12px 6px 0; font-size:13px; line-height:1.45; color:var(--muted); white-space:pre-wrap; word-wrap:break-word; }

  .answer-card{
    margin-top:10px; background:var(--surface); border:1px solid var(--border);
    border-radius:18px; overflow:hidden; box-shadow:0 14px 40px rgba(0,0,0,.44);
  }
  .answer-card .head{
    display:flex; align-items:center; padding:11px 15px;
    border-bottom:1px solid var(--border);
    background:linear-gradient(90deg, rgba(139,92,246,.16), transparent 72%);
  }
  .lbl{ font-size:10.5px; letter-spacing:.16em; text-transform:uppercase; color:var(--muted); font-weight:800; }
  .head .acts{ margin-left:auto; display:flex; gap:6px; }
  .act{
    font-size:12px; font-weight:700; color:#c4b5fd;
    background:rgba(139,92,246,.15); border:1px solid rgba(139,92,246,.32);
    padding:5px 12px; border-radius:8px; cursor:pointer;
  }
  .act.sm{ padding:5px 9px; }
  #answer{ padding:15px 16px 18px; font-size:19px; line-height:1.58; white-space:pre-wrap; word-wrap:break-word; min-height:60px; }
  .meta{ padding:0 16px 12px; font-size:12px; color:var(--muted); }
  .meta:empty{ display:none; }
  .codeblk{ position:relative; margin:10px 0; }
  .codeblk pre{
    margin:0; padding:13px 14px; background:#090c13;
    border:1px solid var(--border2); border-radius:10px;
    overflow-x:auto; font-size:13.5px; line-height:1.5; color:#93c5fd;
    white-space:pre; font-family:Consolas,'SF Mono',Menlo,monospace;
  }
  .codeblk .copycode{
    position:absolute; top:7px; right:7px; font-size:11px; font-weight:700;
    color:#c4b5fd; cursor:pointer; background:rgba(139,92,246,.2);
    border:1px solid rgba(139,92,246,.38); border-radius:7px; padding:3px 9px;
  }
  .followups{ margin-top:9px; }
  .btn.f{ background:var(--surface2); color:var(--text); border:1px solid var(--border2); }
  .askbar{ display:flex; gap:8px; }
  #askbox{
    flex:1; min-width:0; height:38px; border-radius:10px; padding:0 12px;
    font-size:14px; font-family:inherit; color:var(--text);
    background:var(--surface2); border:1px solid var(--border2);
  }
  #askbox::placeholder{ color:var(--faint); }
  .btn.ask{ flex:none; padding:0 20px; background:linear-gradient(135deg,var(--accent2),var(--accent)); }
  .btn.asknew{ flex:none; padding:0 14px; background:rgba(239,68,68,.2); color:#fca5a5; border-color:rgba(239,68,68,.35); }

  details.inputbox{ margin:12px 6px 0; font-size:12px; }
  details.inputbox summary{ cursor:pointer; padding:5px 0; list-style:none; color:var(--muted); }
  details.inputbox summary::-webkit-details-marker{ display:none; }
  #capture{ color:var(--faint); padding:2px 0 4px; }

  .hist-head{ display:flex; align-items:center; margin:20px 6px 10px; }
  .hist-head .act{ margin-left:auto; }
  .hitem{ margin:0 0 10px; background:var(--surface); border:1px solid var(--border); border-radius:14px; padding:12px 14px; }
  .hq{ font-size:12.5px; color:var(--muted); white-space:pre-wrap; word-wrap:break-word; margin-bottom:8px; padding-left:10px; border-left:2px solid var(--accent); }
  .ha{ font-size:14.5px; line-height:1.5; white-space:pre-wrap; word-wrap:break-word; }

  @media (min-width:760px){
    .wrap{ max-width:1080px; }
    .layout{ display:grid; grid-template-columns:360px minmax(0,1fr); gap:20px; align-items:start; }
    .col-left{ position:sticky; top:76px; }
    .col-right .qline{ margin-top:4px; }
    #answer{ font-size:21px; min-height:120px; }
  }
</style></head>
<body>
<div class="wrap">
  <header>
    <span class="brand"><span class="logo"><svg width="15" height="15" viewBox="0 0 24 24" fill="none"><rect x="9" y="2.5" width="6" height="12" rx="3" fill="#fff"/><path d="M6 11a6 6 0 0 0 12 0" stroke="#fff" stroke-width="1.9" fill="none" stroke-linecap="round"/><path d="M12 17.5V21" stroke="#fff" stroke-width="1.9" stroke-linecap="round"/></svg></span>Voice Answer</span>
    <div id="wave" class="wave"><span></span><span></span><span></span><span></span><span></span></div>
    <div id="scan" class="scan"></div>
    <span id="badge" class="badge">idle</span>
  </header>

  <main class="layout">
    <div class="col-left">
      <section class="panel">
        <div class="row">
          <select id="role" onchange="setRole()"></select>
          <select id="topic" onchange="setTopic()"></select>
        </div>
        <div class="row">
          <select id="amode" onchange="setMode()"></select>
          <select id="engine" onchange="setEngine()"></select>
        </div>
        <div class="row">
          <select id="provider" onchange="setProvider()" title="Online API provider"></select>
          <select id="whisper" onchange="setWhisper()" title="Speech-to-text device"></select>
        </div>
        <div class="row">
          <select id="sttsel" onchange="setStt()" title="Speech-to-text engine"></select>
          <select id="monitor" onchange="setMonitor()" style="display:none"></select>
        </div>
        <div class="row">
          <button id="autobtn" class="btn" onclick="toggleAuto()">Auto: OFF</button>
          <button id="livebtn" class="btn" onclick="toggleLive()">Live: OFF</button>
          <button id="reaskbtn" class="btn" onclick="reask()">Re-ask</button>
          <button id="mutebtn" class="btn" onclick="toggleMute()">Mute</button>
        </div>
        <div class="row">
          <button id="navbtn" class="btn" onclick="toggleNav()">Nav: OFF</button>
          <button id="prevbtn" class="btn f" onclick="navStep('prev')">&larr; Prev</button>
          <button id="nextbtn" class="btn f" onclick="navStep('next')">Next &rarr;</button>
        </div>
        <div class="row">
          <button id="shotbtn" class="btn" onclick="screenshot()">Screenshot &rarr; ask</button>
          <button id="checkbtn" class="btn" onclick="checkConn()">Check</button>
        </div>
        <div class="row">
          <button id="minbtn" class="btn" onclick="toggleMinimize()">Minimize PC</button>
          <button id="killbtn" class="btn" onclick="killApp()">Kill app</button>
        </div>
      </section>
    </div>

    <div class="col-right">
      <div class="askbar">
        <input id="askbox" type="text" autocomplete="off" placeholder="Type a question or follow-up..." onkeydown="if(event.key==='Enter')ask()">
        <button class="btn ask" onclick="ask()">Ask</button>
        <button class="btn asknew" onclick="ask(true)">New</button>
      </div>
      <div id="transcript" class="qline">-</div>

      <section class="answer-card">
        <div class="head">
          <span class="lbl">Answer</span>
          <span class="acts">
            <button class="act sm" onclick="fontStep(-1)">A-</button>
            <button class="act sm" onclick="fontStep(1)">A+</button>
            <button class="act" onclick="copyAnswer()">Copy</button>
          </span>
        </div>
        <div id="answer">Waiting... use Right Ctrl (talk) or type here.</div>
        <div id="meta" class="meta"></div>
      </section>

      <div class="row followups">
        <button class="btn f" onclick="elaborate('example')">Example</button>
        <button class="btn f" onclick="elaborate('explain')">Explain more</button>
        <button class="btn f" onclick="elaborate('simpler')">Simpler</button>
      </div>

      <details class="inputbox">
        <summary>+ Capture details</summary>
        <div id="capture">Nothing yet.</div>
      </details>

      <div class="hist-head" id="hlabel" style="display:none">
        <span class="lbl">History</span>
        <button class="act" onclick="clearHistory()">Clear</button>
      </div>
      <div id="history"></div>
    </div>
  </main>
</div>
<script>
let last = -1, rolesBuilt = false, monitorsBuilt = false, builtTopics = '',
    modesBuilt = false, enginesBuilt = false, providersBuilt = false,
    whisperBuilt = false, sttBuiltSig = '';
const WLABEL = {auto:'Speech: Auto', cuda:'Speech: GPU', cpu:'Speech: CPU'};

function labelFor(s){
  if (s.status === 'reading') return ['READING SCREEN','processing'];
  if (s.mode === 'auto'){
    if (s.status === 'processing') return ['AUTO - answering', 'processing'];
    if (s.auto_hearing) return ['AUTO - hearing', 'voice'];
    return ['AUTO - listening', 'text'];
  }
  if (s.mode === 'live') return [s.status === 'processing' ? 'LIVE - answering' : 'LIVE - listening', 'voice'];
  if (s.mode === 'voice') return ['VOICE - recording','voice'];
  if (s.mode === 'text') return ['TEXT - typing','text'];
  if (s.status === 'processing') return ['processing','processing'];
  return ['idle',''];
}
function fillSelect(id, list, val, labelFn){
  const sel = document.getElementById(id);
  sel.innerHTML = '';
  list.forEach(v => {
    const o = document.createElement('option');
    o.value = v; o.textContent = labelFn ? labelFn(v) : v; sel.appendChild(o);
  });
  if (document.activeElement !== sel && val != null) sel.value = val;
}
function syncAllSelects(s){
  if (!rolesBuilt && s.roles && s.roles.length){ fillSelect('role', s.roles, s.role); rolesBuilt = true; }
  else if (document.activeElement !== document.getElementById('role') && s.role) document.getElementById('role').value = s.role;
  const tsig = (s.topics || []).join('|');
  if (tsig && tsig !== builtTopics){ fillSelect('topic', s.topics, s.topic); builtTopics = tsig; }
  else if (document.activeElement !== document.getElementById('topic') && s.topic) document.getElementById('topic').value = s.topic;
  if (!modesBuilt && s.answer_modes && s.answer_modes.length){ fillSelect('amode', s.answer_modes, s.answer_mode); modesBuilt = true; }
  else if (document.activeElement !== document.getElementById('amode') && s.answer_mode) document.getElementById('amode').value = s.answer_mode;
  if (!enginesBuilt && s.engines && s.engines.length){
    fillSelect('engine', s.engines, s.engine, t => t === 'offline' ? 'Offline (local)' : 'Online (cloud)');
    enginesBuilt = true;
  } else if (document.activeElement !== document.getElementById('engine') && s.engine) document.getElementById('engine').value = s.engine;
  const plist = s.providers || [];
  if (!providersBuilt && plist.length){
    fillSelect('provider', plist, s.provider);
    document.getElementById('provider').style.display = plist.length > 1 ? '' : 'none';
    providersBuilt = true;
  } else if (document.activeElement !== document.getElementById('provider') && s.provider) document.getElementById('provider').value = s.provider;
  if (!whisperBuilt && s.whisper_devices && s.whisper_devices.length){
    fillSelect('whisper', s.whisper_devices, s.whisper_device, v => WLABEL[v] || v);
    whisperBuilt = true;
  } else if (document.activeElement !== document.getElementById('whisper') && s.whisper_device) document.getElementById('whisper').value = s.whisper_device;
  const slist = s.stt_providers || ['local'];
  const ssig = slist.join('|');
  if (ssig && ssig !== sttBuiltSig){ fillSelect('sttsel', slist, s.stt_provider, v => 'STT: ' + v); sttBuiltSig = ssig; }
  else if (document.activeElement !== document.getElementById('sttsel') && s.stt_provider) document.getElementById('sttsel').value = s.stt_provider;
  if (!monitorsBuilt){
    const cnt = s.monitors || 1;
    if (cnt > 1){
      const arr = []; for (let i = 1; i <= cnt; i++) arr.push(String(i)); arr.push('0');
      fillSelect('monitor', arr, String(s.screenshot_monitor ?? 1), v => v === '0' ? 'All screens' : 'Screen ' + v);
      document.getElementById('monitor').style.display = '';
    }
    monitorsBuilt = true;
  } else if (document.activeElement !== document.getElementById('monitor') && s.screenshot_monitor != null){
    document.getElementById('monitor').value = String(s.screenshot_monitor);
  }
}
async function post(path){ try{ await fetch(path, {method:'POST'}); }catch(e){} poll(); }
function setRole(){ post('/role?name=' + encodeURIComponent(document.getElementById('role').value)); }
function setTopic(){ post('/topic?name=' + encodeURIComponent(document.getElementById('topic').value)); }
function setMode(){ post('/mode?name=' + encodeURIComponent(document.getElementById('amode').value)); }
function setEngine(){ post('/engine?name=' + encodeURIComponent(document.getElementById('engine').value)); }
function setProvider(){ post('/provider?name=' + encodeURIComponent(document.getElementById('provider').value)); }
function setWhisper(){ post('/whisperdevice?name=' + encodeURIComponent(document.getElementById('whisper').value)); }
function setStt(){ post('/stt?name=' + encodeURIComponent(document.getElementById('sttsel').value)); }
function setMonitor(){ post('/monitor?name=' + encodeURIComponent(document.getElementById('monitor').value)); }
function toggleAuto(){ post('/auto'); }
function toggleNav(){ post('/autonav'); }
function navStep(d){ post('/nav?dir=' + d); }
function toggleLive(){ post('/live'); }
function toggleMute(){ post('/mute'); }
function toggleMinimize(){ fetch('/minimize', {method:'POST'}).then(()=>setTimeout(poll,250)).catch(()=>{}); }
function reask(){ document.getElementById('answer').textContent = 'Re-asking...'; post('/reask'); }
function screenshot(){ document.getElementById('answer').textContent = 'Reading screen...'; post('/screenshot'); }
function checkConn(){ document.getElementById('answer').textContent = 'Checking connections...'; post('/check'); }
function elaborate(k){ document.getElementById('answer').textContent = 'Working...'; post('/elaborate?name=' + k); }
function clearHistory(){ post('/clear'); }
async function ask(fresh){
  const inp = document.getElementById('askbox');
  const t = (inp.value || '').trim();
  if (!t) return;
  inp.value = '';
  document.getElementById('answer').textContent = 'Thinking...';
  try{
    await fetch(fresh ? '/ask?fresh=1' : '/ask', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({text: t})
    });
  }catch(e){}
  poll();
}
async function killApp(){
  const code = prompt('Enter passcode to stop Voice Answer on the PC:');
  if (code === null) return;
  try{
    const r = await fetch('/kill?code=' + encodeURIComponent(code.trim()), {method:'POST'});
    const j = await r.json();
    document.getElementById('answer').textContent = (j && j.ok)
      ? 'Stopping Voice Answer...' : 'Kill failed: wrong passcode.';
  }catch(e){}
}
async function copyText(t){
  try{ await navigator.clipboard.writeText(t); }
  catch(e){
    const ta = document.createElement('textarea');
    ta.value = t; document.body.appendChild(ta); ta.select();
    try{ document.execCommand('copy'); }catch(_){}
    document.body.removeChild(ta);
  }
}
function copyAnswer(){ copyText(document.getElementById('answer').textContent || ''); }
function renderAnswer(el, text){
  el.innerHTML = '';
  const parts = String(text == null ? '' : text).split('```');
  if (parts.length < 2){ el.textContent = String(text == null ? '' : text); return; }
  parts.forEach((p, i) => {
    if (i % 2 === 1){
      const code = p.replace(/^[a-zA-Z0-9+#.\\-]*\\r?\\n/, '');
      const wrap = document.createElement('div'); wrap.className = 'codeblk';
      const btn = document.createElement('button'); btn.className = 'copycode';
      btn.textContent = 'Copy'; btn.onclick = () => copyText(code);
      const pre = document.createElement('pre'); pre.textContent = code;
      wrap.appendChild(btn); wrap.appendChild(pre); el.appendChild(wrap);
    } else if (p){
      const sp = document.createElement('span'); sp.textContent = p; el.appendChild(sp);
    }
  });
}
let ansFont = parseInt(localStorage.getItem('ansFont') || '19', 10);
function applyFont(){ document.getElementById('answer').style.fontSize = ansFont + 'px'; }
function fontStep(d){ ansFont = Math.max(13, Math.min(32, ansFont + d * 2)); localStorage.setItem('ansFont', ansFont); applyFont(); }
function renderHistory(h){
  const box = document.getElementById('history');
  box.innerHTML = '';
  for (let i = h.length - 1; i >= 0; i--){
    const d = document.createElement('div'); d.className = 'hitem';
    const q = document.createElement('div'); q.className = 'hq'; q.textContent = h[i].q;
    const a = document.createElement('div'); a.className = 'ha'; renderAnswer(a, h[i].a);
    d.appendChild(q); d.appendChild(a); box.appendChild(d);
  }
  document.getElementById('hlabel').style.display = h.length ? '' : 'none';
}
function render(s){
  const [txt, cls] = labelFor(s);
  const b = document.getElementById('badge');
  if (s.muted){ b.textContent = 'MUTED'; b.className = 'badge muted'; }
  else { b.textContent = txt; b.className = 'badge ' + cls; }
  document.getElementById('wave').classList.toggle('on', s.mode === 'voice' || s.mode === 'live' || (s.mode === 'auto' && s.auto_hearing));
  document.getElementById('scan').classList.toggle('on', s.status === 'reading');
  const ab = document.getElementById('autobtn');
  ab.textContent = s.mode === 'auto' ? 'Auto: ON' : 'Auto: OFF';
  ab.classList.toggle('on', s.mode === 'auto');
  const nb = document.getElementById('navbtn');
  nb.textContent = s.auto_nav ? ('Nav: ON' + (s.nav_unread ? ' (+' + s.nav_unread + ')' : '')) : 'Nav: OFF';
  nb.classList.toggle('on', !!s.auto_nav);
  const lb = document.getElementById('livebtn');
  lb.textContent = s.mode === 'live' ? 'Live: ON' : 'Live: OFF';
  lb.classList.toggle('on', s.mode === 'live');
  const mb = document.getElementById('mutebtn');
  mb.textContent = s.muted ? 'Unmute' : 'Mute';
  mb.classList.toggle('muted', s.muted);
  document.getElementById('minbtn').textContent = s.gui_minimized ? 'Restore PC' : 'Minimize PC';
  syncAllSelects(s);
  if (s.version > last){
    last = s.version;
    document.getElementById('capture').textContent = s.capture || 'Nothing yet.';
    document.getElementById('transcript').textContent = s.transcript || '-';
    renderAnswer(document.getElementById('answer'), s.answer || 'Waiting...');
    document.getElementById('meta').textContent = s.elapsed ? ('\\u23f1 ' + s.elapsed) : '';
    renderHistory(s.history || []);
  }
}
async function poll(){
  try{ const r = await fetch('/state', {cache:'no-store'}); render(await r.json()); }catch(e){}
}
function startStream(){
  try{
    const es = new EventSource('/stream');
    es.onmessage = e => { try{ render(JSON.parse(e.data)); }catch(_){} };
    es.onerror = () => { try{ es.close(); }catch(_){} setTimeout(startStream, 2000); };
  }catch(e){}
}
applyFont();
startStream();
setInterval(poll, 1500);
poll();
</script>
</body></html>
"""


class Handler(BaseHTTPRequestHandler):
    """HTTP + SSE handler for the LAN phone UI."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/state"):
            self._send(200, json.dumps(STATE.snapshot()), "application/json")
        elif self.path.startswith("/stream"):
            self._send_sse()
        elif self.path == "/" or self.path.startswith("/index"):
            self._send(200, PHONE_HTML, "text/html; charset=utf-8")
        else:
            self._send(404, "not found", "text/plain")

    def _send_sse(self):
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            def chunk(payload):
                self.wfile.write(
                    f"{len(payload):X}\r\n".encode("ascii") + payload + b"\r\n"
                )
                self.wfile.flush()

            last = -1
            ticks = 0
            while True:
                snap = STATE.snapshot()
                if snap["version"] != last:
                    last = snap["version"]
                    chunk(
                        b"data: " + json.dumps(snap).encode("utf-8") + b"\n\n"
                    )
                    ticks = 0
                else:
                    ticks += 1
                    if ticks >= 300:
                        chunk(b": ping\n\n")
                        ticks = 0
                time.sleep(0.05)
        except Exception:  # noqa: BLE001
            pass

    def do_POST(self):
        q = parse_qs(urlparse(self.path).query)
        name = (q.get("name") or [""])[0]
        ctrl = CONTROLLER

        if self.path.startswith("/ask"):
            fresh = (q.get("fresh") or ["0"])[0] in ("1", "true")
            n = int(self.headers.get("Content-Length", 0) or 0)
            raw = self.rfile.read(n).decode("utf-8", "replace") if n else ""
            try:
                text = json.loads(raw).get("text", "")
            except ValueError:
                text = raw
            text = (text or "").strip()
            if text and ctrl is not None:
                threading.Thread(
                    target=lambda: ctrl.answer_text(text, fresh=fresh),
                    daemon=True,
                ).start()
            self._send(200, json.dumps({"ok": bool(text)}), "application/json")
            return

        if ctrl is None:
            self._send(503, json.dumps({"ok": False}), "application/json")
            return

        if self.path.startswith("/role"):
            ctrl.set_role(name)
            self._send(
                200,
                json.dumps({"ok": True, "role": ctrl.role, "topic": ctrl.topic}),
                "application/json",
            )
        elif self.path.startswith("/topic"):
            ctrl.set_topic(name)
            self._send(
                200,
                json.dumps({"ok": True, "topic": ctrl.topic}),
                "application/json",
            )
        elif self.path.startswith("/mode"):
            ctrl.set_answer_mode(name)
            self._send(
                200,
                json.dumps({"ok": True, "answer_mode": ctrl.answer_mode}),
                "application/json",
            )
        elif self.path.startswith("/engine"):
            ctrl.set_engine(name)
            self._send(
                200,
                json.dumps({"ok": True, "engine": ctrl.engine}),
                "application/json",
            )
        elif self.path.startswith("/provider"):
            ctrl.set_provider(name)
            self._send(
                200,
                json.dumps({"ok": True, "provider": ctrl.provider}),
                "application/json",
            )
        elif self.path.startswith("/whisperdevice"):
            ctrl.set_whisper_device(name)
            self._send(
                200,
                json.dumps({"ok": True, "whisper_device": ctrl.whisper_device}),
                "application/json",
            )
        elif self.path.startswith("/stt"):
            ctrl.set_stt_provider(name)
            self._send(
                200,
                json.dumps({"ok": True, "stt_provider": ctrl.stt_provider}),
                "application/json",
            )
        elif self.path.startswith("/autonav"):
            ctrl.toggle_auto_nav()
            snap = STATE.snapshot()
            self._send(
                200,
                json.dumps({
                    "ok": True,
                    "auto_nav": bool(snap.get("auto_nav")),
                    "nav_index": snap.get("nav_index", -1),
                    "nav_count": snap.get("nav_count", 0),
                }),
                "application/json",
            )
        elif self.path.startswith("/nav"):
            direction = (q.get("dir") or [""])[0].lower()
            ok = ctrl.nav_prev() if direction == "prev" else ctrl.nav_next()
            snap = STATE.snapshot()
            self._send(
                200,
                json.dumps({
                    "ok": bool(ok),
                    "nav_index": snap.get("nav_index", -1),
                    "nav_count": snap.get("nav_count", 0),
                    "nav_unread": snap.get("nav_unread", 0),
                }),
                "application/json",
            )
        elif self.path.startswith("/auto"):
            ctrl.toggle_auto_detect()
            self._send(
                200,
                json.dumps({
                    "ok": True,
                    "mode": ctrl.mode,
                    "auto_detect": bool(STATE.snapshot().get("auto_detect")),
                }),
                "application/json",
            )
        elif self.path.startswith("/live"):
            ctrl.toggle_live()
            self._send(
                200,
                json.dumps({"ok": True, "mode": ctrl.mode}),
                "application/json",
            )
        elif self.path.startswith("/clear"):
            STATE.clear_history()
            ctrl.context = []
            self._send(200, json.dumps({"ok": True}), "application/json")
        elif self.path.startswith("/check"):
            res = check_connections()
            STATE.update(answer=res)
            self._send(
                200,
                json.dumps({"ok": True, "result": res}),
                "application/json",
            )
        elif self.path.startswith("/mute"):
            ctrl.toggle_muted()
            self._send(
                200,
                json.dumps({"ok": True, "muted": ctrl.muted}),
                "application/json",
            )
        elif self.path.startswith("/mousecontrol"):
            ok = ctrl.set_mouse_control(not ctrl.mouse_control)
            self._send(
                200,
                json.dumps({"ok": ok, "mouse_control": ctrl.mouse_control}),
                "application/json",
            )
        elif self.path.startswith("/reask"):
            threading.Thread(target=ctrl.reask, daemon=True).start()
            self._send(200, json.dumps({"ok": True}), "application/json")
        elif self.path.startswith("/elaborate"):
            threading.Thread(
                target=lambda: ctrl.elaborate(name), daemon=True
            ).start()
            self._send(200, json.dumps({"ok": True}), "application/json")
        elif self.path.startswith("/screenshot"):
            threading.Thread(target=ctrl.answer_screenshot, daemon=True).start()
            self._send(200, json.dumps({"ok": True}), "application/json")
        elif self.path.startswith("/monitor"):
            ctrl.set_screenshot_monitor(name)
            self._send(
                200,
                json.dumps(
                    {
                        "ok": True,
                        "screenshot_monitor": ctrl.screenshot_monitor,
                    }
                ),
                "application/json",
            )
        elif self.path.startswith("/minimize"):
            win = MIN_WINDOW
            ok = False
            if win is not None:
                try:
                    win.root.after(0, win.toggle_minimize)
                    ok = True
                except Exception:  # noqa: BLE001
                    pass
            self._send(200, json.dumps({"ok": ok}), "application/json")
        elif self.path.startswith("/kill"):
            code = (q.get("code") or [""])[0].strip()
            if code != config.KILL_PASSCODE:
                log.warning("kill request rejected (wrong passcode)")
                self._send(
                    200,
                    json.dumps({"ok": False, "error": "wrong passcode"}),
                    "application/json",
                )
                return
            win = MAIN_WINDOW
            if win is None:
                self._send(
                    200,
                    json.dumps({"ok": False, "error": "no window"}),
                    "application/json",
                )
                return
            log.info("kill requested from phone (passcode accepted)")

            def die():
                try:
                    win.root.destroy()
                except Exception:  # noqa: BLE001
                    pass

            win.root.after(400, die)
            self._send(200, json.dumps({"ok": True}), "application/json")
        else:
            self._send(404, "not found", "text/plain")


def get_lan_ip():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
    except OSError:
        ip = "127.0.0.1"
    finally:
        sock.close()
    return ip


def start_web_server():
    """Bind the phone web server and write the URL file (config.PHONE_URL_FILE)."""
    global WEB_SERVER
    server = None
    port = config.WEB_PORT
    if config.WEB_RANDOM_PORT:
        try:
            server = ThreadingHTTPServer(("0.0.0.0", 0), Handler)
            port = server.server_address[1]
        except OSError:
            log.warning("random web port bind failed; falling back to configured port")
            server = None
    if server is None:
        for candidate in range(config.WEB_PORT, config.WEB_PORT + 11):
            try:
                server = ThreadingHTTPServer(("0.0.0.0", candidate), Handler)
                port = candidate
                break
            except OSError:
                log.warning("web port %d busy; trying next", candidate)
    if server is None:
        msg = (
            f"Could not bind a web port near {config.WEB_PORT}. "
            "Is the app already running?"
        )
        log.error(msg)
        STATE.update(answer=msg)
        raise RuntimeError(msg)
    if port != config.WEB_PORT:
        log.info("using fallback web port %d", port)
    WEB_SERVER = server
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://{get_lan_ip()}:{port}"
    url_file = config.PHONE_URL_FILE
    with open(url_file, "w", encoding="utf-8") as f:
        f.write(
            f"Open on your phone (same Wi-Fi):\n\n    {url}\n\n"
            "Voice: hold Right Ctrl to talk, release to send.\n"
            "Text : hold Caps Lock to type, Enter twice to send.\n"
        )
    log.info("phone URL: %s", url)
    return url
