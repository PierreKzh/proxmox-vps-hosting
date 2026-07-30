// Front web de la WebUI (DMZ), Node.js/Express. Server-rendered, design « provider clair ».
// AUCUNE donnée ni secret durable : authentifie via OAuth Google (session = cookie signé)
// et appelle l'API back (infra) avec le secret partagé + un jeton de session signé back-only.
'use strict';
const express = require('express');
const session = require('express-session');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const WebSocket = require('ws');   // relais WS console (navigateur <-> back)

const PORT = parseInt(process.env.WEBUI_FRONT_PORT || '8080', 10);
const BACK = process.env.WEBUI_BACK_URL;            // http://<back>:8000
const API_SECRET = process.env.WEBUI_API_SECRET;    // secret partagé front<->back
const SESSION_SECRET = process.env.WEBUI_SESSION_SECRET;
const GOOGLE_CLIENT_ID = process.env.WEBUI_GOOGLE_CLIENT_ID;   // public (construit l'URL d'auth)
// Pas de WEBUI_GOOGLE_CLIENT_SECRET ici : l'échange OAuth est fait par le BACK (non exposé).
const REDIRECT_URI = (process.env.WEBUI_PUBLIC_URL || '').replace(/\/$/, '') + '/auth/google/callback';

const app = express();
app.disable('x-powered-by');
app.set('trust proxy', 1);   // derrière le revproxy : X-Forwarded-Proto -> req.secure
app.use(express.urlencoded({ extended: false }));
// Middleware de session gardé dans une variable : on le REJOUE sur l'upgrade WebSocket de la
// console (le middleware Express ne s'applique pas aux requêtes d'upgrade) pour authentifier.
const sessionMiddleware = session({
  secret: SESSION_SECRET, resave: false, saveUninitialized: false,
  cookie: { httpOnly: true, sameSite: 'lax', secure: 'auto' },
});
app.use(sessionMiddleware);

// CSRF (defense-in-depth, en plus de sameSite:lax) : sur toute requête qui MODIFIE l'état,
// on exige que l'en-tête Origin (envoyé par les navigateurs sur les POST) corresponde à
// notre origine publique. Origin absent (cas rare/non-navigateur) -> laissé passer, sameSite
// couvre. Les appels front->back (server-side) ne traversent PAS ce middleware.
const PUBLIC_ORIGIN = (process.env.WEBUI_PUBLIC_URL || '').replace(/\/$/, '');
app.use((req, res, next) => {
  if (req.method === 'POST' || req.method === 'PUT' || req.method === 'DELETE') {
    const o = req.headers.origin;
    if (o && o !== PUBLIC_ORIGIN) return res.status(403).send('origine refusée');
  }
  next();
});

// noVNC vendorisé (bundle ESM unique, ~184 Ko). Lu une fois au boot, servi avec cache long.
// Self-contained : aucun CDN, aucun asset annexe, aucun eval/worker (CSP-propre).
const NOVNC = fs.readFileSync(path.join(__dirname, 'assets', 'novnc.mjs'));
app.get('/assets/novnc.mjs', (req, res) => {
  res.type('application/javascript').set('Cache-Control', 'public, max-age=604800, immutable').send(NOVNC);
});

// Embarque une valeur JS dans un <script> sans risque d'injection (ferme la balise / commentaire).
const jsEmbed = (v) => JSON.stringify(v).replace(/</g, '\\u003c').replace(/-->/g, '--\\x3e');

// Appel à l'API back avec le secret (+ identité assertée si fournie). Lève {status, detail}.
async function back(method, path, body, token) {
  const headers = { Authorization: 'Bearer ' + API_SECRET };
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (token) headers['X-Webui-Token'] = token;   // jeton de session signé (back-only)
  const res = await fetch(BACK + path, {
    method, headers, body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  const text = await res.text();
  let data; try { data = JSON.parse(text); } catch { data = text; }
  if (!res.ok) { const e = new Error('back'); e.status = res.status; e.detail = (data && data.detail) || ''; throw e; }
  return data;
}

const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g,
  (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

// L'anti-flood (rate-limit per-IP) est posé au PARE-FEU (nft sur :443), PAS ici : le front
// est derrière le stream SNI L4 du revproxy et ne voit PAS l'IP réelle du client (il verrait
// 127.0.0.1 pour tout le monde -> un limiteur ici serait global et « lockable »). Le fw, lui,
// voit la vraie IP source. Surface protégée faible de toute façon (login = OAuth Google,
// invite = 192 bits + auth Google complète par essai).

const ram = (mb) => (mb >= 1024 ? `${(mb / 1024).toLocaleString('fr')} Go` : `${mb} Mo`);

// Taille d'archive (octets -> Go/Mo) et date (ctime unix -> locale) pour les sauvegardes.
const bytesH = (n) => {
  n = Number(n) || 0;
  if (n >= 1073741824) return `${(n / 1073741824).toFixed(1)} Go`;
  if (n >= 1048576) return `${(n / 1048576).toFixed(0)} Mo`;
  return `${n} o`;
};
const tsH = (s) => { const d = new Date((Number(s) || 0) * 1000); return isNaN(d.getTime()) ? '—' : d.toLocaleString('fr-FR'); };

// Budget du compte — page compte : total autorisé (cpu/ram/disk) + consommation. Le
// nombre de VM est libre (affiché à titre indicatif).
function quotaTable(me) {
  const q = (me.limits && me.limits.quota) || {}; const u = me.usage || {};
  const keep = (me.limits && me.limits.backups && me.limits.backups.keep) || 0;
  return `<table>
<tr><th>Ressource</th><th>Total autorisé</th><th>Utilisé</th></tr>
<tr><td>vCPU</td><td>${q.cpu}</td><td>${u.cpu || 0}</td></tr>
<tr><td>RAM</td><td>${ram(q.ram)}</td><td>${ram(u.ram || 0)}</td></tr>
<tr><td>Disque</td><td>${q.disk} Go</td><td>${u.disk || 0} Go</td></tr>
<tr><td>Nombre de VM</td><td class="muted">libre</td><td>${u.vms || 0}</td></tr>
<tr><td>Sauvegardes par VM</td><td>${keep}</td><td class="muted">au-delà, la plus ancienne est supprimée</td></tr>
</table>`;
}

// Unités par champ (labels du formulaire admin).
const UNITS = { cpu: 'vCPU', ram: 'Mo', disk: 'Go', keep: 'nb' };

// Champ de budget (admin) : input numérique. Pour un override user, vide = hérite du défaut global.
function limField(grp, f, val) {
  const num = (val == null) ? '' : val;
  return `<div><label>${f} <span class="muted">(${UNITS[f]})</span></label>
    <input class="w-s" type="number" min="1" name="${grp}.${f}" value="${num}" placeholder="—"></div>`;
}

// Reconstruit {quota, backups} depuis un POST admin. Champ rempli -> int ; vide -> omis
// (= hérite du global).
function parseLimits(body) {
  const out = { quota: {}, backups: {} };
  for (const f of ['cpu', 'ram', 'disk']) {
    const raw = (body[`quota.${f}`] || '').trim();
    if (raw !== '') out.quota[f] = parseInt(raw, 10);
  }
  const keep = (body['backups.keep'] || '').trim();
  if (keep !== '') out.backups.keep = parseInt(keep, 10);
  return out;
}

// Statut LIVE renvoyé par le back (lu depuis Proxmox) : running / stopped / provisioning.
function badge(st) {
  if (st === 'running') return '<span class="badge ready">en marche</span>';
  if (st === 'stopped') return '<span class="badge off">éteinte</span>';
  return '<span class="badge provisioning">création…</span>';
}

// Badge « rafraîchissable » : data-vm-badge (nom) + data-st (statut courant) -> le
// poller client (cf. shell) le met à jour sans recharger la page.
const badgeFor = (vm) =>
  `<span data-vm-badge="${esc(vm.name)}" data-st="${esc(vm.status)}">${badge(vm.status)}</span>`;

// Poller de statut (inséré dans chaque page connectée). Objectif : que les boutons soient
// TOUJOURS d'accord avec l'état réel, sans latence perçue ni désaccord entre onglets.
//  - État partagé via localStorage (vmst_<nom>) + événement 'storage' -> tous les onglets
//    ouverts (liste VM, page VM, console) convergent.
//  - Actions d'alimentation : marquées « en attente » (vmp_<nom>) avec un libellé transitoire
//    (« Démarrage… », « Extinction… »). Tant que PVE n'a pas confirmé l'état visé, on affiche
//    ce libellé et on masque les boutons contradictoires -> plus de bouton « en désaccord ».
//  - Sondage RAPIDE (1,5 s) tant qu'une action est en attente, LENT (5 s) au repos, en pause
//    si l'onglet est masqué. PVE a de la latence (start/shutdown) : on converge vite puis on calme.
const POLLER = `<script>
(function(){
  var LS; try{LS=window.localStorage;}catch(e){LS=null;}
  function bh(s){return s==='running'?'<span class="badge ready">en marche</span>':s==='stopped'?'<span class="badge off">éteinte</span>':'<span class="badge provisioning">création…</span>';}
  function gSt(n){try{var v=LS&&LS.getItem('vmst_'+n);if(!v)return null;var o=JSON.parse(v);return (o&&o.s)?o:null;}catch(e){return null;}}
  function sSt(n,s){try{if(LS)LS.setItem('vmst_'+n,JSON.stringify({s:s,ts:Date.now()}));}catch(e){}}
  function gPend(n){try{var v=LS&&LS.getItem('vmp_'+n);return v?JSON.parse(v):null;}catch(e){return null;}}
  function cPend(n){try{if(LS)LS.removeItem('vmp_'+n);}catch(e){}}
  var onVm=location.pathname.indexOf('/vm/')===0;
  // action -> état visé + libellé + délai mini d'affichage + délai maxi (garde-fou si l'action échoue).
  var ACT={start:{want:'running',label:'Démarrage…',min:1500,max:45000},
    shutdown:{want:'stopped',label:'Extinction…',min:1500,max:120000},
    stop:{want:'stopped',label:'Arrêt forcé…',min:1000,max:20000},
    reboot:{want:'running',label:'Redémarrage…',min:6000,max:20000}};
  function applyPower(n,key){
    var host=null;document.querySelectorAll('[data-power]').forEach(function(e){if(e.getAttribute('data-power')===n)host=e;});
    if(!host)return;
    host.querySelectorAll('[data-pw]').forEach(function(c){c.style.display=c.getAttribute('data-pw')===key?'':'none';});
  }
  function pendActive(n){var p=gPend(n);return (p&&Date.now()-p.ts<=p.max)?p:null;}
  function settle(n,live){var p=gPend(n);if(!p)return;var age=Date.now()-p.ts;
    if(age>p.max||(age>=p.min&&live===p.want))cPend(n);}   // action réglée (état atteint) ou périmée
  function renderOne(el){
    var n=el.getAttribute('data-vm-badge');
    var p=pendActive(n);
    if(p){el.innerHTML='<span class="badge provisioning">'+p.label+'</span>';applyPower(n,'busy');return;}
    var s=el.getAttribute('data-st');el.innerHTML=bh(s);
    applyPower(n,(s==='running'||s==='stopped')?s:'prov');
  }
  function renderAll(){document.querySelectorAll('[data-vm-badge]').forEach(renderOne);}
  // Marque une action (submit d'un formulaire d'alim OU appel depuis la console) : état partagé.
  window.vmPending=function(n,act){var c=ACT[act];if(!c||!LS)return;
    try{LS.setItem('vmp_'+n,JSON.stringify({want:c.want,label:c.label,min:c.min,max:c.max,ts:Date.now()}));}catch(e){}
    renderAll();tick();};
  // Au chargement : le serveur est autoritatif. On MÉMORISE running/stopped. Si le serveur
  // rend un statut transitoire (provisioning), on n'hérite du dernier état connu QUE s'il est
  // RÉCENT (<60 s) -> lisse un vide PVE passager (ex. sauvegarde) SANS masquer une VM
  // réellement neuve (nom réutilisé : l'ancien état localStorage est périmé -> « création… »).
  document.querySelectorAll('[data-vm-badge]').forEach(function(el){
    var n=el.getAttribute('data-vm-badge'),s=el.getAttribute('data-st');
    if(s==='running'||s==='stopped'){sSt(n,s);}else{var m=gSt(n);if(m&&Date.now()-m.ts<60000)el.setAttribute('data-st',m.s);}
  });
  renderAll();
  function anyPending(){var r=false;document.querySelectorAll('[data-vm-badge]').forEach(function(el){if(pendActive(el.getAttribute('data-vm-badge')))r=true;});return r;}
  function tick(){
    if(document.hidden)return;
    if(!document.querySelector('[data-vm-badge]'))return;   // page sans badge (ex. console) : géré à part
    fetch('/status.json',{headers:{Accept:'application/json'}}).then(function(r){return r.ok?r.json():null;}).then(function(d){
    if(!d)return;
    document.querySelectorAll('[data-vm-badge]').forEach(function(el){
      var n=el.getAttribute('data-vm-badge'); if(!(n in d))return;
      var s=d[n]; if(s!=='running'&&s!=='stopped')return;   // ignore transitoire (sauvegarde, statut PVE vide)
      settle(n,s);
      var prev=el.getAttribute('data-st'); sSt(n,s); el.setAttribute('data-st',s);
      if(onVm&&prev&&prev!==s&&!pendActive(n)){location.reload();return;}   // état stabilisé -> panneaux serveur à jour
      renderOne(el);
    });
  }).catch(function(){});}
  function loop(){var fast=anyPending();tick();setTimeout(loop,fast?1500:5000);}
  loop();
  document.addEventListener('visibilitychange',function(){if(!document.hidden)tick();});
  window.addEventListener('storage',function(ev){if(ev.key&&(ev.key.indexOf('vmst_')===0||ev.key.indexOf('vmp_')===0))renderAll();});
  // Formulaires d'alim de la page VM : marquer l'action AVANT la navigation POST->reload,
  // pour que l'état transitoire soit déjà en place au rechargement (et dans les autres onglets).
  document.addEventListener('submit',function(ev){
    var f=ev.target,a=f&&f.getAttribute&&f.getAttribute('action');if(!a)return;
    var m=a.match(/^\\/vms\\/([^/]+)\\/power$/);if(!m)return;
    var inp=f.querySelector('input[name=action]');if(inp)window.vmPending(decodeURIComponent(m[1]),inp.value);
  },true);
})();
</script>`;

// UX transverse : la page ne saute plus en haut au clic (scroll préservé sur POST->redirect),
// et les messages (toasts flottants) disparaissent seuls après 5 s.
const UX = `<script>(function(){
  try{history.scrollRestoration='manual';}catch(e){}
  var K='scroll_'+location.pathname;
  // Restauration SYNCHRONE : ce script est en fin de <body>, donc exécuté avant le premier
  // paint -> on repositionne le scroll sans saut visible (« vibration »).
  try{var y=sessionStorage.getItem(K);if(y!==null)window.scrollTo(0,parseInt(y,10));}catch(e){}
  function save(){try{sessionStorage.setItem(K,String(window.scrollY));}catch(e){}}
  window.addEventListener('pagehide',save);
  document.addEventListener('submit',save,true);
  window.addEventListener('pageshow',function(ev){if(ev.persisted){try{var v=sessionStorage.getItem(K);if(v!==null)window.scrollTo(0,parseInt(v,10));}catch(e){}}});
  Array.prototype.forEach.call(document.querySelectorAll('.flash,.flash-ok'),function(el){
    setTimeout(function(){el.style.opacity='0';setTimeout(function(){if(el.parentNode)el.parentNode.removeChild(el);},400);},5000);
  });
})();</script>`;

// Icône « copier » (SVG inline, hérite de la couleur du bouton). Sert dans ENH.
const COPY_ICON = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>';

// Enrichissements UX progressifs (aucune dépendance) : boutons « œil » sur les champs mot de
// passe et bouton « copier » injecté sur chaque commande à copier-coller (.cmd).
const ENH = `<script>(function(){
  document.querySelectorAll('button[data-eye]').forEach(function(b){
    var inp=b.parentNode.querySelector('input'); if(!inp)return;
    function show(e){if(e)e.preventDefault();inp.type='text';b.textContent='🐵';}   // maintenir : yeux ouverts
    function hide(){inp.type='password';b.textContent='🙈';}                       // relâché : yeux cachés
    b.addEventListener('pointerdown',show);
    b.addEventListener('pointerup',hide);
    b.addEventListener('pointerleave',hide);
    b.addEventListener('pointercancel',hide);
    b.addEventListener('blur',hide);
  });
  document.querySelectorAll('code.cmd').forEach(function(el){
    var text=el.textContent;                       // capturé AVANT d'injecter le bouton
    var b=document.createElement('button');
    b.type='button'; b.className='copybtn'; b.setAttribute('aria-label','Copier la commande');
    b.innerHTML=${jsEmbed(COPY_ICON)}+'<span>Copier</span>';
    b.addEventListener('click',function(){
      function ok(){b.classList.add('ok');b.querySelector('span').textContent='Copié';
        setTimeout(function(){b.classList.remove('ok');b.querySelector('span').textContent='Copier';},1500);}
      if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(text).then(ok).catch(function(){});}
      else{try{var t=document.createElement('textarea');t.value=text;document.body.appendChild(t);t.select();document.execCommand('copy');document.body.removeChild(t);ok();}catch(e){}}
    });
    el.appendChild(b);
  });
})();</script>`;

const CSS = `
:root{--bg:#f5f6f8;--panel:#fff;--border:#e4e7ec;--text:#1d2433;--muted:#667085;
--accent:#3b5bdb;--accent-d:#2f49b5;--ok:#2f9e44;--warn:#b8730a;--err:#e03131;--radius:10px}
*{box-sizing:border-box}
body{margin:0;font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--text);font-size:15px;line-height:1.55}
a{color:var(--accent);text-decoration:none}
.layout{display:flex;min-height:100vh}
.sidebar{width:220px;background:var(--panel);border-right:1px solid var(--border);display:flex;flex-direction:column;padding:1.3rem .9rem;position:sticky;top:0;height:100vh}
.brand{font-weight:700;font-size:1.3rem;letter-spacing:.5px;padding:.1rem .6rem 1.4rem}
.brand span{color:var(--accent)}
.nav a{display:block;padding:.5rem .7rem;border-radius:8px;color:var(--text);margin-bottom:.2rem;font-weight:500}
.nav a.active{background:#eef2ff;color:var(--accent-d)}
.nav a:hover{background:#f2f4f7}
.side-foot{margin-top:auto;border-top:1px solid var(--border);padding-top:.9rem;font-size:.84rem;color:var(--muted);word-break:break-all}
.side-foot a{display:inline-block;margin-top:.3rem}
.linklike{background:none;border:none;color:var(--accent);padding:0;margin-top:.3rem;cursor:pointer;font:inherit}
.linklike:hover{text-decoration:underline}
.main{flex:1;min-width:0;padding:1.7rem 2.2rem}
.infobar{display:flex;flex-wrap:wrap;gap:.4rem 1.8rem;background:var(--panel);border:1px solid var(--border);border-radius:10px;padding:.7rem 1.05rem;margin:0 0 1.5rem;font-size:.88rem;color:var(--muted)}
.infobar b{color:var(--text);font-weight:600}
h1{font-size:1.5rem;margin:.1rem 0;display:flex;align-items:center;gap:.6rem}
h2{font-size:1.02rem;margin:0 0 .9rem}
.row{display:flex;align-items:center;justify-content:space-between;gap:1rem;margin-bottom:1.3rem}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(225px,1fr));gap:1rem;margin-bottom:1.6rem}
.card{background:var(--panel);border:1px solid var(--border);border-radius:var(--radius);padding:1.1rem;display:block;color:var(--text)}
a.card{transition:border-color .12s,box-shadow .12s}
a.card:hover{border-color:var(--accent);box-shadow:0 2px 10px rgba(59,91,219,.10)}
.card-top{display:flex;align-items:center;justify-content:space-between;margin-bottom:.5rem}
.card-top h3{margin:0;font-size:1.06rem}
.specs{margin-top:.5rem;font-size:.86rem}
.ip{margin-top:.35rem}
.muted{color:var(--muted);font-size:.88rem}
.warn-text{color:var(--err);font-size:.9rem}
.badge{display:inline-flex;align-items:center;gap:.4rem;font-size:.76rem;font-weight:600;padding:.18rem .55rem;border-radius:999px}
.badge::before{content:"";width:7px;height:7px;border-radius:50%;background:currentColor}
.badge.ready{color:var(--ok);background:#e9f7ec}
.badge.error{color:var(--err);background:#fdecec}
.badge.provisioning{color:var(--warn);background:#fdf0db}
.badge.off{color:var(--muted);background:#eceef1}
.actions{display:flex;flex-wrap:wrap;gap:.6rem}
.btn{display:inline-block;border:1px solid var(--border);background:var(--panel);color:var(--text);padding:.45rem .9rem;border-radius:8px;font-size:.9rem;cursor:pointer;font-weight:500}
.btn:hover{background:#f2f4f7}
.btn:disabled{opacity:.45;cursor:not-allowed;background:var(--panel)}
.btn-primary{background:var(--accent);border-color:var(--accent);color:#fff}
.btn-primary:hover{background:var(--accent-d)}
.btn-danger{color:var(--err);border-color:#f3c6c6;background:#fff}
.btn-danger:hover{background:#fdecec}
.panel{background:var(--panel);border:1px solid var(--border);border-radius:var(--radius);padding:1.3rem;margin-bottom:1.2rem}
label{display:block;font-size:.83rem;color:var(--muted);margin-bottom:.25rem;font-weight:500}
input,select,textarea{font:inherit;padding:.5rem .6rem;border:1px solid var(--border);border-radius:8px;background:#fff;width:100%;max-width:380px}
textarea{max-width:100%;width:100%}
.inline{display:flex;flex-wrap:wrap;gap:.7rem 1rem;align-items:flex-end}
.inline>div{display:flex;flex-direction:column}
.inline input,.inline select{width:auto}
.inline .w-s{width:5rem}.inline .w-m{width:7rem}.inline .w-l{width:16rem}
.chk{flex-direction:row!important;align-items:center;gap:.5rem}
.chk label{margin:0;cursor:pointer;color:var(--text);font-weight:500}
.chk input[type=checkbox]{appearance:none;-webkit-appearance:none;width:18px;height:18px;flex:none;
  border:1.5px solid var(--border);border-radius:5px;background:#fff;cursor:pointer;position:relative;
  transition:background .12s,border-color .12s}
.chk input[type=checkbox]:hover{border-color:var(--accent)}
.chk input[type=checkbox]:checked{background:var(--accent);border-color:var(--accent)}
.chk input[type=checkbox]:checked::after{content:"";position:absolute;left:6px;top:2px;width:4px;height:8px;
  border:solid #fff;border-width:0 2px 2px 0;transform:rotate(45deg)}
.chk input[type=checkbox]:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
table{width:100%;border-collapse:collapse;margin-bottom:.9rem}
th,td{text-align:left;padding:.55rem .5rem;border-bottom:1px solid var(--border);font-size:.9rem;vertical-align:middle}
th{color:var(--muted);font-weight:600;font-size:.74rem;text-transform:uppercase;letter-spacing:.4px}
tr:last-child td{border-bottom:none}
code{background:#f2f4f7;padding:.12rem .4rem;border-radius:5px;font-size:.86em}
.cmd{display:block;position:relative;background:#0f1726;color:#d7e0f0;padding:.65rem 4.5rem .65rem .85rem;border-radius:8px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.82rem;overflow-x:auto;margin:.4rem 0 .7rem}
.copybtn{position:absolute;top:50%;right:.4rem;transform:translateY(-50%);display:inline-flex;align-items:center;gap:.35rem;background:#1e2a3d;color:#c3d0e6;border:1px solid #33415a;border-radius:6px;padding:.3rem .55rem;font-size:.72rem;line-height:1;cursor:pointer;font-family:system-ui,sans-serif}
.copybtn span{line-height:1}
.copybtn:hover{background:#27374f}
.copybtn.ok{color:#5bd6a0;border-color:#2f9e44}
.copybtn svg{display:block}
.pw-wrap{position:relative;max-width:380px}
.pw-wrap input{padding-right:2.6rem}
.eye{position:absolute;right:.3rem;top:50%;transform:translateY(-50%);background:none;border:none;cursor:pointer;font-size:1.05rem;line-height:1;padding:.25rem;opacity:.6}
.eye:hover{opacity:1}
.toasts{position:fixed;top:1rem;left:50%;transform:translateX(-50%);z-index:1000;display:flex;flex-direction:column;gap:.5rem;width:680px;max-width:92vw;pointer-events:none}
.flash{background:#fdecec;color:var(--err);border:1px solid #f3c6c6;padding:.65rem .9rem;border-radius:8px;box-shadow:0 6px 20px rgba(0,0,0,.12);pointer-events:auto;transition:opacity .4s}
.flash-ok{background:#e9f7ec;color:var(--ok);border:1px solid #b7e0c1;padding:.65rem .9rem;border-radius:8px;box-shadow:0 6px 20px rgba(0,0,0,.12);pointer-events:auto;transition:opacity .4s}
.dl{display:grid;grid-template-columns:auto 1fr;gap:.45rem 1.4rem;font-size:.92rem;margin:0}
.dl dt{color:var(--muted)} .dl dd{margin:0}
.back{font-size:.88rem;color:var(--muted);margin-bottom:.7rem;display:inline-block}
.empty{color:var(--muted);padding:.5rem 0 1.4rem}
.hint{font-size:.83rem;color:var(--muted);margin:.2rem 0 .8rem}
.tok{background:#eef2ff;border:1px solid #c9d4ff;color:var(--accent-d);padding:.55rem .8rem;border-radius:8px;margin-bottom:1rem;font-size:.9rem}
.login-bg{display:flex;align-items:center;justify-content:center;min-height:100vh;background:var(--bg)}
.login-box{background:var(--panel);border:1px solid var(--border);border-radius:14px;padding:2.4rem 2.2rem;width:380px;box-shadow:0 4px 24px rgba(20,30,50,.06)}
.login-box h1{justify-content:center;font-size:1.6rem;margin-bottom:.3rem}
.login-box .sub{text-align:center;color:var(--muted);margin-bottom:1.6rem;font-size:.92rem}
.gbtn{width:100%;text-align:center;padding:.7rem;font-size:1rem}
@media(max-width:760px){.layout{flex-direction:column}.sidebar{width:auto;height:auto;position:static;flex-direction:row;align-items:center;gap:1rem;padding:.7rem 1rem}.brand{padding:0;font-size:1.15rem}.nav{display:flex;gap:.3rem}.nav a{margin:0}.side-foot{margin:0 0 0 auto;border:none;padding:0;text-align:right}.main{padding:1.2rem}.inline input,.inline select{max-width:100%}}
`;

// Favicon SVG inline (data URI) : carré arrondi bleu accent + « k » blanc. Simple,
// net, sans fichier binaire ni route dédiée. %23 = '#' encodé pour le data URI.
const FAVICON = "data:image/svg+xml,"
  + "%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E"
  + "%3Crect width='64' height='64' rx='14' fill='%233b5bdb'/%3E"
  + "%3Ctext x='32' y='45' font-family='system-ui,sans-serif' font-size='40' "
  + "font-weight='700' fill='white' text-anchor='middle'%3Ek%3C/text%3E%3C/svg%3E";

function head() {
  return `<!doctype html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>my cloud</title>
<link rel="icon" href="${FAVICON}">
<style>${CSS}</style></head>`;
}

function shell({ active, me, body, flash, ok }) {
  const admin = me.role === 'admin'
    ? `<a href="/users" class="${active === 'users' ? 'active' : ''}">Utilisateurs</a>`
      + `<a href="/invites" class="${active === 'invites' ? 'active' : ''}">Invites</a>`
      + `<a href="/audit" class="${active === 'audit' ? 'active' : ''}">Logs</a>` : '';
  const f = (ok || flash)
    ? `<div class="toasts">${ok ? `<div class="flash-ok">${esc(ok)}</div>` : ''}${flash ? `<div class="flash">${esc(flash)}</div>` : ''}</div>`
    : '';
  return `${head()}<body><div class="layout">
<aside class="sidebar">
  <div class="brand">my<span>·</span>cloud</div>
  <nav class="nav">
    <a href="/" class="${active === 'vms' ? 'active' : ''}">Mes VM</a>
    <a href="/account" class="${active === 'account' ? 'active' : ''}">Mon compte</a>
    ${admin}
  </nav>
  <div class="side-foot">${esc(me.email)}<br><form method="post" action="/logout"><button type="submit" class="linklike">Déconnexion</button></form></div>
</aside>
<main class="main">${f}${body}</main>
</div>${POLLER}${UX}${ENH}</body></html>`;
}

app.get('/health', (req, res) => res.json({ status: 'ok' }));

// --- Auth (OAuth Google) ---------------------------------------------------
app.get('/login', (req, res) => {
  const err = req.query.err ? `<div class="flash">${esc(req.query.err)}</div>` : '';
  res.send(`${head()}<body class="login-bg"><div class="login-box">
<h1>my<span style="color:#3b5bdb">·</span>cloud</h1>
<p class="sub">Connecte-toi pour gérer tes machines.</p>
${err}
<form method="get" action="/auth/google">
  <label>Invite token <span class="muted">(seulement pour créer un compte)</span></label>
  <input name="token" type="text" placeholder="(laisser vide si tu as déjà un compte)" style="max-width:100%;margin-bottom:1rem">
  <button class="btn btn-primary gbtn" type="submit">Se connecter avec Google</button>
</form>
</div></body></html>`);
});

app.get('/auth/google', (req, res) => {
  if (req.query.token) req.session.invite = String(req.query.token).trim();
  const state = crypto.randomBytes(16).toString('hex');
  req.session.oauth_state = state;
  const url = 'https://accounts.google.com/o/oauth2/v2/auth?' + new URLSearchParams({
    client_id: GOOGLE_CLIENT_ID, redirect_uri: REDIRECT_URI, response_type: 'code',
    scope: 'openid email profile', state, access_type: 'online', prompt: 'select_account',
  });
  res.redirect(url);
});

app.get('/auth/google/callback', async (req, res) => {
  const fail = (m) => res.redirect('/login?err=' + encodeURIComponent(m));
  if (!req.query.code || !req.query.state || req.query.state !== req.session.oauth_state) {
    return fail('échec de la connexion Google');
  }
  delete req.session.oauth_state;
  const invite = req.session.invite; delete req.session.invite;
  try {
    // L'ÉCHANGE OAuth (code -> id_token -> email vérifié) est fait par le BACK : le
    // client_secret Google n'est plus sur le front, et c'est le back qui établit l'email
    // (un front compromis ne peut donc plus affirmer « je suis X » au login). Le back
    // valide aud/iss/email_verified puis fait login/signup.
    const u = await back('POST', '/oauth/google', {
      code: String(req.query.code), redirect_uri: REDIRECT_URI, token: invite || null,
    });
    req.session.uid = u.uid; req.session.email = u.email; req.session.role = u.role;
    req.session.token = u.token;   // jeton de session signé par le back (présenté à chaque appel)
    res.redirect('/');
  } catch (e) {
    fail(e.detail || 'connexion refusée');
  }
});

// Déconnexion en POST (un GET cross-site — lien/image piégé — ne doit pas pouvoir
// déconnecter l'utilisateur). Le middleware Origin + sameSite protègent ce POST.
app.post('/logout', (req, res) => req.session.destroy(() => res.redirect('/login')));

// Charge la vue compte + config ; redirige au login si la session est invalide.
async function load(req, res) {
  const uid = req.session.uid;
  if (!uid) { res.redirect('/login'); return null; }
  try {
    const me = await back('GET', '/me', undefined, req.session.token);
    const cfg = await back('GET', '/config');
    return { uid, me, cfg };
  } catch (e) {
    req.session.destroy(() => {}); res.redirect('/login'); return null;
  }
}
const takeFlash = (req) => { const f = req.session.flash; req.session.flash = null; return f; };
const takeFlashOk = (req) => { const f = req.session.flashOk; req.session.flashOk = null; return f; };
// Préfixe /24 du tenant (3 premiers octets), DÉRIVÉ de me.subnet — pas de préfixe
// codé en dur : prod (10.120.x) et preprod (10.121.x) s'affichent correctement.
const net24Of = (me) => (me.subnet ? me.subnet.split('/')[0].split('.').slice(0, 3).join('.') : '');

// --- Dashboard : liste des VM (cartes cliquables) --------------------------
app.get('/', async (req, res) => {
  const ctx = await load(req, res); if (!ctx) return;
  const { me, cfg } = ctx; const net24 = net24Of(me);
  const mask = (me.subnet && me.subnet.split('/')[1]) || '24';

  const cards = (me.vms || []).map((v) =>
    `<a class="card" href="/vm/${encodeURIComponent(v.name)}">
  <div class="card-top"><h3>${esc(v.name)}</h3>${badgeFor(v)}</div>
  <div class="muted">${esc(v.os)}</div>
  <div class="specs">${esc(v.cpu)} vCPU · ${ram(v.ram)} RAM · ${esc(v.disk)} Go disque</div>
  <div class="muted ip">${net24}.${esc(v.ip)}/${mask}</div>
</a>`).join('');
  const grid = cards
    ? `<div class="cards">${cards}</div>`
    : '<p class="empty">Aucune machine pour le moment — créez-en une ci-dessous.</p>';

  const key = me.ssh_key;
  const opts = (cfg.os_list || []).map((o) => `<option>${esc(o)}</option>`).join('');

  res.send(shell({ active: 'vms', me, flash: takeFlash(req), ok: takeFlashOk(req), body: `
<h1>Mes VM</h1>
${grid}
<div class="panel" id="create"><h2>Créer une VM</h2>
  <form method="post" action="/vms">
    <div class="inline">
      <div><label>Nom</label><input name="name" class="w-m" pattern="[a-z0-9-]{1,20}" placeholder="web-01" required></div>
      <div><label>OS</label><select name="os">${opts}</select></div>
      <div><label>Utilisateur</label><input name="user" class="w-m" pattern="[a-z][a-z0-9_-]{0,31}" value="admin"></div>
      <div><label>vCPU</label><input name="cpu" class="w-s" type="number" min="1" value="1"></div>
      <div><label>RAM (Mo)</label><input name="ram" class="w-m" type="number" min="256" step="256" value="1024"></div>
      <div><label>Disque (Go)</label><input name="disk" class="w-s" type="number" min="5" value="10"></div>
    </div>
    <p class="hint" style="margin-top:1rem">Accès à la VM : renseigne <b>au moins une clé SSH OU un mot de passe</b> (les deux possible).</p>
    <label>Clé SSH publique ${key ? '<span class="muted">(ta clé par défaut est pré-remplie)</span>' : ''}</label>
    <textarea name="ssh_key" rows="2" placeholder="ssh-ed25519 AAAA...">${key ? esc(key) : ''}</textarea>
    <div style="margin:.7rem 0"><label>Mot de passe <span class="muted">(optionnel, 12 caractères minimum)</span></label>
      <div class="pw-wrap"><input name="password" type="password" minlength="12" autocomplete="new-password" placeholder="(laisser vide si clé SSH)">
        <button type="button" class="eye" data-eye title="Maintenir pour afficher" aria-label="Maintenir pour afficher le mot de passe">🙈</button></div></div>
    <p><button class="btn btn-primary" type="submit">Créer</button></p>
  </form>
</div>`}));
});

// --- Mon compte : clé SSH par défaut + suppression de compte ----------------
app.get('/account', async (req, res) => {
  const ctx = await load(req, res); if (!ctx) return;
  const { me } = ctx;
  const key = me.ssh_key;
  const keyState = key
    ? `<p class="muted">Clé par défaut enregistrée : <code>${esc(key.slice(0, 42))}…</code></p>`
    : '<p class="muted">Aucune clé par défaut — tu peux saisir une clé ou un mot de passe directement à la création d\'une VM.</p>';
  res.send(shell({ active: 'account', me, flash: takeFlash(req), ok: takeFlashOk(req), body: `
<h1>Mon compte</h1>
<div class="panel"><h2>Informations</h2><dl class="dl">
  <dt>Email</dt><dd>${esc(me.email)}</dd>
  <dt>Rôle</dt><dd>${esc(me.role)}</dd>
  <dt>Sous-réseau privé</dt><dd><code>${esc(me.subnet || '—')}</code></dd>
  <dt>Ports publics dédiés</dt><dd><code>${(me.port_block && me.port_block.length) ? esc(me.port_block[0] + '–' + me.port_block[1]) : '—'}</code></dd>
</dl></div>
<div class="panel"><h2>Ressources &amp; quotas</h2>
  <p class="hint">Ton budget de ressources cumulé et ta consommation actuelle. Le nombre de VM est libre. Fixé par l'administrateur.</p>
  ${quotaTable(me)}
</div>
<div class="panel"><h2>Clé SSH par défaut</h2>${keyState}
  <p class="hint">Pré-remplie dans le formulaire de création d'une VM ; tu peux en saisir une différente (ou un mot de passe) par VM.</p>
  <form method="post" action="/ssh-key">
    <textarea name="pubkey" rows="2" placeholder="ssh-ed25519 AAAA..."></textarea>
    <p><button class="btn btn-primary" type="submit">Enregistrer la clé</button></p>
  </form>
</div>
<div class="panel"><h2>Supprimer mon compte</h2>
  <p class="hint">Supprime définitivement ton compte et <b>toutes</b> tes ressources (VM, ports, domaines). Action irréversible. Retape ton email <code>${esc(me.email)}</code> pour confirmer.</p>
  <form method="post" action="/account/delete" class="inline">
    <div><input name="confirm" class="w-l" placeholder="${esc(me.email)}" autocomplete="off"></div>
    <div><button class="btn btn-danger" type="submit">Supprimer mon compte</button></div>
  </form>
</div>`}));
});

// --- Page d'une VM : détails + config (SSH, ports, domaines web) -----------
app.get('/vm/:name', async (req, res) => {
  const ctx = await load(req, res); if (!ctx) return;
  const { me, cfg } = ctx; const net24 = net24Of(me);
  const vm = (me.vms || []).find((v) => v.name === req.params.name);
  if (!vm) return res.redirect('/');
  const mask = (me.subnet && me.subnet.split('/')[1]) || '24';
  const ip = `${net24}.${vm.ip}`;
  const ipCidr = `${ip}/${mask}`;
  const H = `<input type="hidden" name="vm" value="${esc(vm.name)}">`;
  const fwds = (me.forwards || []).filter((f) => f.vmid === vm.vmid);
  const prox = (me.proxy || []).filter((p) => p.vmid === vm.vmid);
  // Sauvegardes (état live lu depuis Proxmox ; best-effort si le back est indisponible).
  let bk = { backups: [], running: false };
  try { bk = await back('GET', '/vms/' + encodeURIComponent(vm.name) + '/backups', undefined, req.session.token); } catch (e) { /* ignore */ }

  // Accès SSH (forward vers le 22) — commande prête, ou bouton pour l'ouvrir.
  const ssh = fwds.find((f) => f.port === 22);
  const sshSection = ssh
    ? `<code class="cmd">ssh -p ${esc(ssh.pub_port)} ${esc(vm.user || me.tenant)}@${esc(cfg.public_host)}</code>
<form method="post" action="/forwards/${esc(ssh.pub_port)}/delete">${H}<button class="btn btn-danger">Fermer l'accès SSH</button></form>`
    : `<p class="muted">Aucun accès SSH ouvert pour cette VM.</p>
<form method="post" action="/ssh/${esc(vm.vmid)}">${H}<button class="btn">Ouvrir l'accès SSH</button></form>`;

  // Ports (forwards hors 22)
  const ports = fwds.filter((f) => f.port !== 22);
  const prows = ports.map((f) =>
    `<tr><td><code>${esc(f.pub_port)}</code></td><td>${esc(f.port)}</td><td>${esc(f.proto)}</td>
<td style="text-align:right"><form method="post" action="/forwards/${esc(f.pub_port)}/delete">${H}<button class="btn btn-danger">supprimer</button></form></td></tr>`).join('');
  const portsTable = ports.length
    ? `<table><tr><th>Port public</th><th>Port interne</th><th>Proto</th><th></th></tr>${prows}</table>`
    : '<p class="empty">Aucun port ouvert.</p>';

  // Domaines web (proxy 80/443) — relabelisé, sans jargon « reverse proxy ». Les deux
  // ports sont indépendants (l'un, l'autre, ou les deux) -> on liste ceux qui sont ouverts.
  const drows = prox.map((p) => {
    const parts = [];
    if (p.http) parts.push(p.http_port && p.http_port !== 80 ? `HTTP (80→${p.http_port})` : 'HTTP (80)');
    if (p.https) parts.push(p.https_port && p.https_port !== 443 ? `HTTPS (443→${p.https_port})` : 'HTTPS (443)');
    return `<tr><td>${esc(p.domain)}</td><td>${parts.join(' + ')}</td>
<td style="text-align:right"><form method="post" action="/proxy/${encodeURIComponent(p.domain)}/delete">${H}<button class="btn btn-danger">supprimer</button></form></td></tr>`;
  }).join('');
  const domainsTable = prox.length
    ? `<table><tr><th>Domaine</th><th>Mode</th><th></th></tr>${drows}</table>`
    : '<p class="empty">Aucun domaine.</p>';

  // Alimentation : 100 % impérative (broker back -> Proxmox), effet immédiat ; le
  // statut est relu en direct depuis le PVE. running -> arrêt/redémarrage/forçage ;
  // stopped -> démarrage ; sinon (en cours de création) -> pas d'action. Le « forcer »
  // confirme (coupure dure ; message sans apostrophe = sûr dans l'attribut onsubmit).
  const pbtn = (action, label, cls, confirmMsg) =>
    `<form method="post" action="/vms/${encodeURIComponent(vm.name)}/power" style="display:inline"`
    + (confirmMsg ? ` onsubmit="return confirm('${confirmMsg}')"` : '') + `>
  <input type="hidden" name="action" value="${action}">
  <button class="btn ${cls}">${label}</button></form>`;
  // Les trois jeux de boutons sont TOUS rendus ; le poller (cf. POLLER) affiche le bon
  // selon le statut (serveur -> mémoire de session -> poll). Le panneau s'auto-répare
  // donc comme le badge : un statut PVE transitoirement vide (juste après une sauvegarde)
  // ne fait plus disparaître le bouton Démarrer.
  const runBtns = pbtn('shutdown', 'Arrêter', '')
    + pbtn('reboot', 'Redémarrer', '')
    + pbtn('stop', "Forcer l'arrêt", 'btn-danger',
           `Forcer la coupure de ${esc(vm.name)} ? Les données non enregistrées seront perdues.`);
  const startBtn = pbtn('start', 'Démarrer', 'btn-primary');
  const pw = vm.status === 'running' ? 'running' : vm.status === 'stopped' ? 'stopped' : 'prov';
  const psh = (k) => (k === pw ? '' : 'none');   // visible côté serveur (fallback sans JS)
  const powerPanel = `<div class="panel" data-power="${esc(vm.name)}"><h2>Alimentation</h2>
  <p class="hint">Arrêt = extinction propre (ACPI). Forcer = coupure immédiate (comme débrancher l'alimentation).</p>
  <div class="actions" data-pw="running" style="display:${psh('running')}">${runBtns}</div>
  <div class="actions" data-pw="stopped" style="display:${psh('stopped')}">${startBtn}</div>
  <p class="muted" data-pw="prov" style="display:${psh('prov')}">Machine en cours de création…</p>
  <p class="muted" data-pw="busy" style="display:none">Action en cours…</p>
  <div class="actions" style="margin-top:.8rem;border-top:1px solid var(--border);padding-top:.9rem">
    <a class="btn" href="/vm/${encodeURIComponent(vm.name)}/console">Ouvrir la console</a>
  </div></div>`;

  // Redimensionnement : vCPU/RAM prennent effet au reboot (pas de hotplug) ; disque en
  // hausse seule + extension du FS à faire dans la VM.
  // Baisse cpu/ram en attente de reboot : la VM tourne encore à l'ancienne taille (encore
  // décomptée du quota tant que pas redémarrée).
  const pendingNote = vm.pending_reboot
    ? `<p class="hint" style="color:var(--warn)"><b>Redémarrage requis</b> — la VM tourne encore avec <b>${esc(vm.run_cpu)} vCPU / ${ram(vm.run_ram)}</b> (config précédente). Redémarre-la (panneau Alimentation) pour appliquer <b>${esc(vm.cpu)} vCPU / ${ram(vm.ram)}</b> ; d'ici là, l'ancienne taille reste décomptée de ton quota.</p>`
    : '';
  const resourcesPanel = `<div class="panel"><h2>Ressources</h2>
  <p class="hint"><b>vCPU / RAM</b> : le changement prend effet au <b>prochain redémarrage</b> de la VM (panneau Alimentation ci-dessus). <b>Disque</b> : augmentation uniquement.</p>
  ${pendingNote}
  <form method="post" action="/vms/${encodeURIComponent(vm.name)}/resize" class="inline">
    <div><label>vCPU</label><input name="cpu" class="w-s" type="number" min="1" value="${esc(vm.cpu)}"></div>
    <div><label>RAM (Mo)</label><input name="ram" class="w-m" type="number" min="256" step="256" value="${esc(vm.ram)}"></div>
    <div><label>Disque (Go)</label><input name="disk" class="w-s" type="number" min="${esc(vm.disk)}" value="${esc(vm.disk)}"></div>
    <div><button class="btn btn-primary" type="submit">Appliquer</button></div>
  </form>
  <p class="hint" style="margin:1rem 0 .2rem"><b>Agrandir le disque</b> — après avoir augmenté la taille ci-dessus, étends la partition et le système de fichiers <b>dans la VM</b> :</p>
  <code class="cmd">sudo growpart /dev/sda 1 &amp;&amp; sudo resize2fs /dev/sda1</code></div>`;

  // Sauvegardes : manuelle (bouton) + auto HEBDOMADAIRE par VM (opt-in : jour + heure).
  // Rétention = keep effectif du tenant. Restauration = rollback destructif, VM arrêtée requise.
  const keep = (me.limits && me.limits.backups && me.limits.backups.keep) || 0;
  const stopped = vm.status === 'stopped';
  const atLimit = (bk.backups || []).length >= keep && keep > 0;
  const actTxt = bk.activity === 'backup' ? 'Sauvegarde…'
    : bk.activity === 'restore' ? 'Restauration…' : '';
  const brows = (bk.backups || []).map((b) =>
    `<tr><td class="muted">${esc(tsH(b.ctime))}</td><td>${esc(bytesH(b.size))}</td>
<td style="text-align:right">
  <form method="post" action="/vms/${encodeURIComponent(vm.name)}/backup/restore" style="display:inline" onsubmit="return confirm('Restaurer cette sauvegarde ecrasera l etat actuel de ${esc(vm.name)}. Continuer ?')">
    <input type="hidden" name="volid" value="${esc(b.volid)}">
    <button class="btn"${stopped ? '' : ' disabled title="Éteins la VM pour pouvoir restaurer"'}>Restaurer</button></form>
  <form method="post" action="/vms/${encodeURIComponent(vm.name)}/backup/delete" style="display:inline" onsubmit="return confirm('Supprimer cette sauvegarde ?')">
    <input type="hidden" name="volid" value="${esc(b.volid)}"><button class="btn btn-danger">supprimer</button></form>
</td></tr>`).join('');
  const backupsTable = (bk.backups && bk.backups.length)
    ? `<table><tr><th>Date</th><th>Taille</th><th></th></tr>${brows}</table>`
    : '<p class="empty">Aucune sauvegarde.</p>';
  // Planning auto hebdomadaire de CETTE VM (opt-in). Jour 0=lundi..6=dimanche.
  const sched = (me.vm_backups || {})[String(vm.vmid)] || null;
  const DAYS = ['lundi', 'mardi', 'mercredi', 'jeudi', 'vendredi', 'samedi', 'dimanche'];
  const daySel = DAYS.map((d, i) => `<option value="${i}"${sched && sched.day === i ? ' selected' : ''}>${d}</option>`).join('');
  const hourSel = Array.from({ length: 24 }, (_, h) =>
    `<option value="${h}"${(sched ? sched.hour : 3) === h ? ' selected' : ''}>${String(h).padStart(2, '0')} h</option>`).join('');
  const backupsPanel = `<div class="panel"><h2>Sauvegardes</h2>
  <p class="hint">Jusqu'à <b>${esc(keep)}</b> sauvegarde(s) conservée(s) (au-delà, la plus ancienne est supprimée). La <b>restauration</b> remplace la VM par l'état sauvegardé.</p>
  <div id="bk-activity">${actTxt ? `<span class="badge provisioning">${esc(actTxt)}</span>` : ''}</div>
  ${stopped ? '' : '<p class="muted">La VM est en marche : éteins-la (panneau Alimentation) pour pouvoir restaurer une sauvegarde.</p>'}
  <form method="post" action="/vms/${encodeURIComponent(vm.name)}/backup" class="inline" style="margin-top:.4rem"${atLimit ? ` onsubmit="return confirm('Limite de ${esc(keep)} sauvegarde(s) atteinte : la plus ancienne sera supprimee. Continuer ?')"` : ''}><div><button class="btn btn-primary" type="submit">Sauvegarder maintenant</button></div></form>
  <div style="margin-top:1rem">${backupsTable}</div>
  <div style="margin-top:1.2rem;border-top:1px solid var(--border);padding-top:1.1rem">
    <p class="hint" style="margin-top:0"><b>Sauvegarde automatique</b> — une fois par semaine, au jour et à l'heure choisis (heure de Paris). Désactivée par défaut.</p>
    <form method="post" action="/vms/${encodeURIComponent(vm.name)}/backup-schedule" class="inline">
      <div class="chk"><input id="bkauto" name="enabled" type="checkbox"${sched ? ' checked' : ''}><label for="bkauto">Activer</label></div>
      <div><label>Jour</label><select name="day" class="w-m">${daySel}</select></div>
      <div><label>Heure</label><select name="hour" class="w-s">${hourSel}</select></div>
      <div><button class="btn" type="submit">Enregistrer</button></div>
    </form>
  </div></div>
  <script>(function(){
    var n=${JSON.stringify(vm.name)},was=${bk.activity ? 'true' : 'false'},cnt=${(bk.backups || []).length};
    function t(a){return a==='backup'?'Sauvegarde…':a==='restore'?'Restauration…':'';}
    function tick(){fetch('/vm/'+encodeURIComponent(n)+'/backup.json').then(function(r){return r.ok?r.json():null;}).then(function(d){
      if(!d)return;var el=document.getElementById('bk-activity');if(!el)return;
      if(typeof d.count==='number'&&d.count!==cnt){location.reload();return;}   // nouvelle sauvegarde apparue
      if(d.activity){was=true;el.innerHTML='<span class="badge provisioning">'+t(d.activity)+'</span>';}
      else{if(was){location.reload();return;}el.innerHTML='';}
    }).catch(function(){});}
    // Rythme adaptatif : rapide pendant une sauvegarde/restauration, lent au repos, en pause
    // quand l'onglet est en arrière-plan (évite un flot de requêtes inutiles dans le réseau).
    function loop(){if(!document.hidden)tick();setTimeout(loop,was?3000:12000);}
    tick();loop();
    document.addEventListener('visibilitychange',function(){if(!document.hidden)tick();});
  })();</script>`;

  res.send(shell({ active: 'vms', me, flash: takeFlash(req), ok: takeFlashOk(req), body: `
<a class="back" href="/">← Mes VM</a>
<div class="row"><h1>${esc(vm.name)} ${badgeFor(vm)}</h1></div>
<div class="panel"><h2>Détails</h2><dl class="dl">
  <dt>OS</dt><dd>${esc(vm.os)}</dd>
  <dt>Adresse IP privée</dt><dd><code>${esc(ipCidr)}</code></dd>
  <dt>Ressources</dt><dd>${esc(vm.cpu)} vCPU · ${ram(vm.ram)} RAM · ${esc(vm.disk)} Go disque</dd>
  <dt>Utilisateur</dt><dd><code>${esc(vm.user || me.tenant)}</code></dd>
  <dt>Statut</dt><dd>${badgeFor(vm)}</dd>
</dl></div>
${powerPanel}
${resourcesPanel}
${backupsPanel}
<div class="panel"><h2>Accès SSH</h2>${sshSection}</div>
<div class="panel"><h2>Ports (TCP/UDP)</h2>
  <p class="hint">Ouvre un port public vers cette VM (jeux, services…). Le SSH a son raccourci ci-dessus. Tes ports publics dédiés : <b>${(me.port_block && me.port_block.length) ? esc(me.port_block[0] + '–' + me.port_block[1]) : '—'}</b>.</p>
  ${portsTable}
  <form method="post" action="/forwards" class="inline">${H}
    <input type="hidden" name="vmid" value="${esc(vm.vmid)}">
    <div><label>Port interne</label><input name="port" class="w-s" type="number" min="1" max="65535" value="80"></div>
    <div><label>Proto</label><select name="proto"><option>tcp</option><option>udp</option></select></div>
    <div><label>Port public</label><input name="pub_port" class="w-m" type="number" placeholder="auto"></div>
    <div><button class="btn btn-primary" type="submit">Ouvrir le port</button></div>
  </form>
</div>
<div class="panel"><h2>Domaines web (ports 80/443)</h2>
  <p class="hint">Crée un <code>CNAME</code> vers <code>${esc(cfg.public_host)}</code>, puis coche les ports à publier. Le « port VM » est optionnel (défaut 80/443).</p>
  ${domainsTable}
  <form method="post" action="/proxy" class="inline">${H}
    <input type="hidden" name="vmid" value="${esc(vm.vmid)}">
    <div><label>Domaine</label><input name="domain" class="w-l" placeholder="app.mondomaine.fr"></div>
    <div class="chk"><input id="phttp" name="http" type="checkbox" checked><label for="phttp">HTTP (80)</label></div>
    <div><label>→ port VM</label><input name="http_port" class="w-s" type="number" min="1" max="65535" value="80"></div>
    <div class="chk"><input id="phttps" name="https" type="checkbox" checked><label for="phttps">HTTPS (443)</label></div>
    <div><label>→ port VM</label><input name="https_port" class="w-s" type="number" min="1" max="65535" value="443"></div>
    <div><button class="btn btn-primary" type="submit">Ajouter</button></div>
  </form>
</div>
<div class="panel"><h2>Supprimer la VM</h2>
  <p class="hint">Action irréversible : la machine, son disque <b>et toutes ses sauvegardes</b> sont détruits. Retape le nom <code>${esc(vm.name)}</code> pour confirmer.</p>
  <form method="post" action="/vms/${encodeURIComponent(vm.name)}/delete" class="inline">
    <div><input name="confirm" class="w-l" placeholder="${esc(vm.name)}" autocomplete="off"></div>
    <div><button class="btn btn-danger" type="submit">Supprimer définitivement</button></div>
  </form>
</div>`}));
});

// --- Actions VM ------------------------------------------------------------
app.post('/ssh-key', async (req, res) => {
  if (req.session.token) {
    try { await back('PUT', '/me/ssh-key', { pubkey: req.body.pubkey }, req.session.token);
      req.session.flashOk = 'Clé SSH enregistrée.'; }
    catch (e) { req.session.flash = e.detail || 'clé refusée'; }
  }
  res.redirect('/account');
});

app.post('/vms', async (req, res) => {
  if (req.session.token) {
    try {
      await back('POST', '/vms', {
        name: req.body.name, os: req.body.os, user: req.body.user || 'admin',
        cpu: parseInt(req.body.cpu, 10), ram: parseInt(req.body.ram, 10), disk: parseInt(req.body.disk, 10),
        ssh_key: req.body.ssh_key || null, password: req.body.password || null,
      }, req.session.token);
      req.session.flashOk = 'VM en cours de création.';
    } catch (e) { req.session.flash = e.detail || 'création refusée'; }
  }
  res.redirect('/');
});

// Statut LIVE des VM (JSON) consommé par le poller des pages (auto-refresh des badges).
app.get('/status.json', async (req, res) => {
  if (!req.session.token) return res.status(401).json({});
  try {
    const me = await back('GET', '/me', undefined, req.session.token);
    const out = {};
    (me.vms || []).forEach((v) => { out[v.name] = v.status; });
    res.json(out);
  } catch (e) { res.status(502).json({}); }
});

app.post('/vms/:name/delete', async (req, res) => {
  const vmPage = '/vm/' + encodeURIComponent(req.params.name);
  if (req.session.token) {
    if ((req.body.confirm || '').trim() !== req.params.name) {  // confirmation ÉCRITE (re-saisie du nom)
      req.session.flash = 'Saisis le nom exact de la VM pour confirmer la suppression.';
      return res.redirect(vmPage);
    }
    try { await back('DELETE', '/vms/' + encodeURIComponent(req.params.name), undefined, req.session.token);
      req.session.flashOk = 'VM supprimée (machine, disque et sauvegardes).'; }
    catch (e) { req.session.flash = e.detail || 'suppression refusée'; return res.redirect(vmPage); }
  }
  res.redirect('/');
});

// Suppression de compte (cascade) — confirmation ÉCRITE par re-saisie de l'email,
// validée côté serveur. Succès -> session détruite + retour au login.
app.post('/account/delete', async (req, res) => {
  if (!req.session.token) return res.redirect('/login');
  if ((req.body.confirm || '').trim().toLowerCase() !== (req.session.email || '').toLowerCase()) {
    req.session.flash = 'Saisis ton email exact pour confirmer la suppression du compte.';
    return res.redirect('/account');
  }
  try {
    await back('DELETE', '/me', undefined, req.session.token);
  } catch (e) {
    req.session.flash = e.detail || 'suppression refusée';
    return res.redirect('/account');
  }
  req.session.destroy(() => res.redirect('/login?err=' + encodeURIComponent('Compte supprimé.')));
});

const POWER_MSG = { start: 'Démarrage de la VM…', shutdown: 'Arrêt de la VM…', stop: 'Arrêt forcé de la VM…', reboot: 'Redémarrage de la VM…' };
app.post('/vms/:name/power', async (req, res) => {
  if (req.session.token) {
    try {
      await back('POST', '/vms/' + encodeURIComponent(req.params.name) + '/power',
        { action: req.body.action }, req.session.token);
      req.session.flashOk = POWER_MSG[req.body.action] || 'Action envoyée.';
    } catch (e) { req.session.flash = e.detail || 'action refusée'; }
  }
  res.redirect('/vm/' + encodeURIComponent(req.params.name));
});

app.post('/vms/:name/resize', async (req, res) => {
  if (req.session.token) {
    try {
      await back('POST', '/vms/' + encodeURIComponent(req.params.name) + '/resize', {
        cpu: parseInt(req.body.cpu, 10), ram: parseInt(req.body.ram, 10), disk: parseInt(req.body.disk, 10),
      }, req.session.token);
      req.session.flashOk = 'Ressources enregistrées. Redémarre la VM (panneau Alimentation) pour appliquer vCPU/RAM. Pour le disque, agrandis la partition dans la VM (commande ci-dessous).';
    } catch (e) { req.session.flash = e.detail || 'modification refusée'; }
  }
  res.redirect('/vm/' + encodeURIComponent(req.params.name));
});

// --- Sauvegardes (contextuelles à une VM ; retour sur sa page) -------------
app.post('/vms/:name/backup', async (req, res) => {
  const dest = '/vm/' + encodeURIComponent(req.params.name);
  if (req.session.token) {
    try {
      await back('POST', '/vms/' + encodeURIComponent(req.params.name) + '/backups', {}, req.session.token);
      req.session.flashOk = 'Sauvegarde lancée.';
    } catch (e) { req.session.flash = e.detail || 'sauvegarde refusée'; }
  }
  res.redirect(dest);
});

app.post('/vms/:name/backup/restore', async (req, res) => {
  const dest = '/vm/' + encodeURIComponent(req.params.name);
  if (req.session.token) {
    try {
      await back('POST', '/vms/' + encodeURIComponent(req.params.name) + '/backups/restore',
        { volid: req.body.volid }, req.session.token);
      req.session.flashOk = 'Restauration lancée.';
    } catch (e) { req.session.flash = e.detail || 'restauration refusée'; }
  }
  res.redirect(dest);
});

app.post('/vms/:name/backup/delete', async (req, res) => {
  const dest = '/vm/' + encodeURIComponent(req.params.name);
  if (req.session.token) {
    try {
      await back('DELETE', '/vms/' + encodeURIComponent(req.params.name) + '/backups',
        { volid: req.body.volid }, req.session.token);
      req.session.flashOk = 'Sauvegarde supprimée.';
    } catch (e) { req.session.flash = e.detail || 'suppression refusée'; }
  }
  res.redirect(dest);
});

app.post('/vms/:name/backup-schedule', async (req, res) => {
  const dest = '/vm/' + encodeURIComponent(req.params.name);
  if (req.session.token) {
    try {
      await back('PUT', '/vms/' + encodeURIComponent(req.params.name) + '/backup-schedule', {
        enabled: req.body.enabled === 'on',
        day: parseInt(req.body.day, 10) || 0, hour: parseInt(req.body.hour, 10) || 0,
      }, req.session.token);
      req.session.flashOk = req.body.enabled === 'on'
        ? 'Sauvegarde automatique planifiée.' : 'Sauvegarde automatique désactivée.';
    } catch (e) { req.session.flash = e.detail || 'enregistrement refusé'; }
  }
  res.redirect(dest);
});

// Activité de sauvegarde/restauration en cours (JSON) — poll de la page VM.
app.get('/vm/:name/backup.json', async (req, res) => {
  if (!req.session.token) return res.status(401).json({});
  try {
    const r = await back('GET', '/vms/' + encodeURIComponent(req.params.name) + '/backup-activity',
      undefined, req.session.token);
    res.json({ activity: r.activity || null, count: r.count });
  } catch (e) { res.status(502).json({}); }
});

// --- Console noVNC (intégrée dans une page du site) ----------------------------------------
// La console vit dans le chrome habituel (barre latérale) et non plus en plein écran. Le mint
// (ticket vncproxy) est fait côté client via /console/mint (le navigateur ne reçoit que le mot
// de passe RFB de SA VM + un `sid` opaque). Un même overlay « La VM est éteinte » + bouton
// Démarrer couvre le cas initial (VM arrêtée) ET la déconnexion (extinction) -> message unique.
app.get('/vm/:name/console', async (req, res) => {
  const ctx = await load(req, res); if (!ctx) return;
  const { me } = ctx;
  const name = req.params.name;
  const vm = (me.vms || []).find((v) => v.name === name);
  if (!vm) return res.redirect('/');
  const body = `
<a class="back" href="/vm/${encodeURIComponent(name)}">← ${esc(name)}</a>
<div class="row"><h1>Console <span class="muted" style="font-weight:400">${esc(name)}</span> <span id="cst" class="badge provisioning">Connexion…</span></h1>
  <div class="actions" id="pwbar">
    <button class="btn" data-act="reboot" data-when="running" style="display:none">Redémarrer</button>
    <button class="btn" data-act="shutdown" data-when="running" style="display:none">Arrêter</button>
    <button class="btn btn-danger" data-act="stop" data-when="running" style="display:none">Forcer l'arrêt</button>
    <button class="btn btn-primary" data-act="start" data-when="stopped" style="display:none">Démarrer</button>
    <button id="fs" class="btn">Plein écran</button>
  </div></div>
<div class="panel" style="padding:0;overflow:hidden">
  <div id="cwrap" style="position:relative;background:#000;height:62vh">
    <div id="screen" style="position:absolute;inset:0"></div>
    <div id="overlay" style="position:absolute;inset:0;display:none;flex-direction:column;align-items:center;justify-content:center;gap:1.1rem;background:rgba(15,17,21,.92);color:#e6e8ee;text-align:center;padding:1.5rem">
      <div id="ovmsg" style="font-size:1.05rem"></div>
      <button id="ovbtn" class="btn btn-primary" style="display:none"></button>
    </div>
  </div>
</div>
<script type="module">
import RFB from '/assets/novnc.mjs';
const NAME=${jsEmbed(name)}, OFF='La VM est éteinte.';
const screen=document.getElementById('screen'),overlay=document.getElementById('overlay'),
  ovmsg=document.getElementById('ovmsg'),ovbtn=document.getElementById('ovbtn'),
  cst=document.getElementById('cst'),cwrap=document.getElementById('cwrap'),pwbar=document.getElementById('pwbar');
let rfb=null,stopReq=0,rebootReq=0;   // instants d'un arrêt / redémarrage DEMANDÉ (on sait interpréter la déconnexion à venir)
const TRANS={shutdown:'Extinction…',stop:'Arrêt forcé…',reboot:'Redémarrage…'};
// noVNC (scaleViewport) recalcule sa taille sur l'événement window 'resize'. Comme la console
// est intégrée (pas plein écran d'emblée), on force ce recalcul dès que le conteneur bouge
// (rendu initial, entrée/sortie plein écran) -> plus besoin de basculer en plein écran pour voir.
new ResizeObserver(()=>window.dispatchEvent(new Event('resize'))).observe(cwrap);
function status(t,c){cst.textContent=t;cst.className='badge '+c;}
function setPower(state){pwbar.querySelectorAll('[data-when]').forEach(function(b){   // 'running' | 'stopped' | 'none'
  b.style.display=(b.getAttribute('data-when')===state)?'':'none';});}
function overlayShow(msg,label,fn){ovmsg.textContent=msg;
  if(label){ovbtn.textContent=label;ovbtn.style.display='';ovbtn.disabled=false;ovbtn.onclick=fn;}
  else{ovbtn.style.display='none';ovbtn.onclick=null;}
  overlay.style.display='flex';}
function overlayHide(){overlay.style.display='none';}
async function isRunning(){try{const r=await fetch('/status.json');if(r.ok){const d=await r.json();return d[NAME]==='running';}}catch(e){}return false;}
async function mint(){const r=await fetch('/vm/'+encodeURIComponent(NAME)+'/console/mint',{method:'POST',headers:{'Content-Type':'application/json'}});
  if(r.status===409)return{stopped:true};
  if(!r.ok)throw new Error('mint '+r.status);
  return await r.json();}
async function connect(){
  overlayHide();status('Connexion…','provisioning');
  let m;try{m=await mint();}catch(e){status('Indisponible','off');overlayShow('Console momentanément indisponible.','Réessayer',connect);return;}
  if(m.stopped){status('Éteinte','off');setPower('stopped');overlayShow(OFF,'Démarrer la VM',startVm);return;}
  const proto=location.protocol==='https:'?'wss':'ws';
  const url=proto+'://'+location.host+'/vm/'+encodeURIComponent(NAME)+'/console/ws?sid='+encodeURIComponent(m.sid);
  try{
    rfb=new RFB(screen,url,{credentials:{password:m.password}});
    rfb.scaleViewport=true;rfb.focusOnClick=true;
    rfb.addEventListener('connect',()=>{status('Connecté','ready');setPower('running');overlayHide();
      setTimeout(()=>window.dispatchEvent(new Event('resize')),50);});   // 1er rendu à la bonne taille
    rfb.addEventListener('credentialsrequired',()=>rfb.sendCredentials({password:m.password}));
    rfb.addEventListener('disconnect',async()=>{rfb=null;
      // Arrêt explicitement demandé (< 90 s) : on affiche tout de suite « éteinte » + Démarrer,
      // sans attendre status.json (PVE reporte encore « running » qq s après un shutdown ACPI).
      if(Date.now()-stopReq<90000){status('Éteinte','off');setPower('stopped');overlayShow(OFF,'Démarrer la VM',startVm);return;}
      // Redémarrage demandé : la session VNC peut sauter ; on se reconnecte au lieu d'alarmer.
      if(Date.now()-rebootReq<25000){status('Reconnexion…','provisioning');setPower('none');setTimeout(connect,2000);return;}
      if(await isRunning()){status('Déconnecté','off');setPower('running');overlayShow('Connexion perdue.','Reconnecter',connect);}
      else{status('Éteinte','off');setPower('stopped');overlayShow(OFF,'Démarrer la VM',startVm);}});
  }catch(e){status('Erreur','off');overlayShow('Erreur : '+e.message,'Réessayer',connect);}
}
async function post(act){
  if(window.vmPending)window.vmPending(NAME,act);   // état transitoire partagé (autres onglets : page VM)
  try{await fetch('/vm/'+encodeURIComponent(NAME)+'/console/power/'+act,{method:'POST'});}catch(e){}}
async function startVm(){overlayShow('Démarrage…');await post('start');
  let n=0;(function wait(){setTimeout(async()=>{n++;
    if(await isRunning()){connect();return;}
    if(n<25)wait();else overlayShow(OFF,'Démarrer la VM',startVm);
  },1000);})();}
async function power(act){
  if(act==='start')return startVm();
  if(act==='stop'&&!confirm('Forcer la coupure ? Les données non enregistrées seront perdues.'))return;
  if(act==='shutdown'||act==='stop')stopReq=Date.now();
  if(act==='reboot')rebootReq=Date.now();
  setPower('none');status(TRANS[act],'provisioning');   // pas de bouton contradictoire pendant la transition
  await post(act);   // arrêt/forçage -> la déconnexion VNC bascule l'overlay ; reboot -> la session survit
  if(act==='reboot')setTimeout(function(){if(rfb){status('Connecté','ready');setPower('running');}},7000);
}
pwbar.querySelectorAll('button[data-act]').forEach(function(b){b.onclick=function(){power(b.getAttribute('data-act'));};});
document.getElementById('fs').onclick=()=>{
  if(document.fullscreenElement){if(document.exitFullscreen)document.exitFullscreen();}
  else if(cwrap.requestFullscreen)cwrap.requestFullscreen();
};
connect();
</script>`;
  res.send(shell({ active: 'vms', me, body }));
});

// Mint d'un ticket console (VM allumée requise) : renvoie {password, sid} au navigateur, ou 409
// si la VM est éteinte. Le token PVE reste back-only (le back compose vncproxy).
app.post('/vm/:name/console/mint', async (req, res) => {
  if (!req.session.token) return res.status(401).json({});
  try {
    const m = await back('POST', '/vms/' + encodeURIComponent(req.params.name) + '/console', {}, req.session.token);
    res.json({ password: m.password, sid: m.sid });
  } catch (e) { res.status(e.status === 409 ? 409 : 502).json({ detail: e.detail || '' }); }
});

// Actions d'alimentation depuis la barre de la console (retour JSON, pas de redirection) :
// start/shutdown/reboot/stop. Le back valide/borne (token WebuiPower). Sert le bouton Démarrer
// de l'overlay ET les boutons d'alimentation en haut de la console.
const CONSOLE_POWER = new Set(['start', 'shutdown', 'reboot', 'stop']);
app.post('/vm/:name/console/power/:action', async (req, res) => {
  if (!req.session.token) return res.status(401).json({});
  const action = req.params.action;
  if (!CONSOLE_POWER.has(action)) return res.status(400).json({ detail: 'action invalide' });
  try {
    await back('POST', '/vms/' + encodeURIComponent(req.params.name) + '/power', { action }, req.session.token);
    res.json({ ok: true });
  } catch (e) { res.status(502).json({ detail: e.detail || '' }); }
});

// --- Actions réseau (contextuelles à une VM ; retour sur sa page) ----------
const vmDest = (req) => (req.body.vm ? '/vm/' + encodeURIComponent(req.body.vm) : '/');

app.post('/forwards', async (req, res) => {
  if (req.session.token) {
    try {
      await back('POST', '/forwards', {
        vmid: parseInt(req.body.vmid, 10), port: parseInt(req.body.port, 10),
        proto: req.body.proto, pub_port: req.body.pub_port ? parseInt(req.body.pub_port, 10) : null,
      }, req.session.token);
      req.session.flashOk = 'Port ouvert.';
    } catch (e) { req.session.flash = e.detail || 'ouverture refusée'; }
  }
  res.redirect(vmDest(req));
});

app.post('/ssh/:vmid', async (req, res) => {
  if (req.session.token) {
    try { await back('POST', '/forwards', { vmid: parseInt(req.params.vmid, 10), port: 22, proto: 'tcp' }, req.session.token);
      req.session.flashOk = 'Accès SSH ouvert.'; }
    catch (e) { req.session.flash = e.detail || 'ouverture SSH refusée'; }
  }
  res.redirect(vmDest(req));
});

app.post('/forwards/:pub/delete', async (req, res) => {
  if (req.session.token) {
    try { await back('DELETE', '/forwards/' + encodeURIComponent(req.params.pub), undefined, req.session.token);
      req.session.flashOk = 'Port fermé.'; }
    catch (e) { req.session.flash = e.detail || 'suppression refusée'; }
  }
  res.redirect(vmDest(req));
});

app.post('/proxy', async (req, res) => {
  if (req.session.token) {
    try {
      await back('POST', '/proxy', {
        vmid: parseInt(req.body.vmid, 10), domain: req.body.domain,
        http: req.body.http === 'on', https: req.body.https === 'on',
        http_port: parseInt(req.body.http_port, 10) || 80,
        https_port: parseInt(req.body.https_port, 10) || 443,
      }, req.session.token);
      req.session.flashOk = 'Domaine publié.';
    } catch (e) { req.session.flash = e.detail || 'ajout refusé'; }
  }
  res.redirect(vmDest(req));
});

app.post('/proxy/:domain/delete', async (req, res) => {
  if (req.session.token) {
    try { await back('DELETE', '/proxy/' + encodeURIComponent(req.params.domain), undefined, req.session.token);
      req.session.flashOk = 'Domaine retiré.'; }
    catch (e) { req.session.flash = e.detail || 'suppression refusée'; }
  }
  res.redirect(vmDest(req));
});

// --- Invites (admin) -------------------------------------------------------
app.get('/invites', async (req, res) => {
  const ctx = await load(req, res); if (!ctx) return;
  const { me } = ctx;
  if (me.role !== 'admin') return res.redirect('/');
  let invites = [];
  try { invites = await back('GET', '/invites', undefined, req.session.token); } catch (e) { /* ignore */ }
  const tok = req.session.lastInvite; req.session.lastInvite = null;
  const shown = tok ? `<div class="tok">Nouveau token : <code>${esc(tok)}</code> — à transmettre une seule fois.</div>` : '';
  const rows = invites.map((i) =>
    `<tr><td>${esc(i.created_at)}</td><td>${esc(i.expires_at)}</td><td>${esc(i.used_count)}/${esc(i.max_uses)}</td>
<td>${i.active ? 'oui' : 'non'}</td>
<td style="text-align:right"><form method="post" action="/admin/invite/${esc(i.id)}/delete"><button class="btn btn-danger">supprimer</button></form></td></tr>`).join('');
  const table = rows
    ? `<table><tr><th>Créé le</th><th>Expire le</th><th>Usages</th><th>Actif</th><th></th></tr>${rows}</table>`
    : '<p class="empty">Aucun invite.</p>';
  res.send(shell({ active: 'invites', me, flash: takeFlash(req), ok: takeFlashOk(req), body: `
<h1>Invites</h1>
${shown}
<div class="panel"><h2>Générer un invite</h2>
  <form method="post" action="/admin/invite" class="inline">
    <div><label>Usages max</label><input name="max_uses" class="w-s" type="number" min="1" value="1"></div>
    <div><label>Expire dans (jours)</label><input name="days" class="w-s" type="number" min="1" value="7"></div>
    <div><button class="btn btn-primary" type="submit">Générer</button></div>
  </form>
</div>
<div class="panel"><h2>Invites existants</h2>${table}</div>`}));
});

// Utilisateurs (admin) : liste des comptes + case « admin » (le role vit dans app-data).
app.get('/users', async (req, res) => {
  const ctx = await load(req, res); if (!ctx) return;
  const { me } = ctx;
  if (me.role !== 'admin') return res.redirect('/');
  let users = []; let lim = { global_effective: { quota: {}, backups: {} } };
  try { users = await back('GET', '/users', undefined, req.session.token); } catch (e) { /* ignore */ }
  try { lim = await back('GET', '/limits', undefined, req.session.token); } catch (e) { /* ignore */ }
  const rows = users.map((u) => {
    const em = u.deleted_at ? `${esc(u.email)} <span class="muted">(supprimé)</span>`
      : `<a href="/users/${encodeURIComponent(u.uid)}">${esc(u.email)}</a>`;
    return `<tr><td>${em}</td><td><code>${esc(u.uid)}</code></td><td>${esc(u.role)}</td><td>${esc(u.vms)}</td><td class="muted">${esc(u.created_at || '')}</td></tr>`;
  }).join('');
  const table = rows
    ? `<table><tr><th>Email</th><th>Tenant</th><th>Rôle</th><th>VM</th><th>Créé le</th></tr>${rows}</table>`
    : '<p class="empty">Aucun compte.</p>';
  const G = lim.global_effective || { quota: {}, backups: {} };
  const qF = ['cpu', 'ram', 'disk'];
  const gForm = `<form method="post" action="/admin/limits/global">
  <p class="muted" style="margin:.3rem 0">Budget cumulé par tenant (le nombre de VM est libre)</p><div class="inline">${qF.map((f) => limField('quota', f, G.quota[f])).join('')}</div>
  <p class="muted" style="margin:.8rem 0 .3rem">Sauvegardes conservées par VM</p><div class="inline">${limField('backups', 'keep', (G.backups || {}).keep)}</div>
  <p style="margin-top:1rem"><button class="btn btn-primary" type="submit">Enregistrer les défauts globaux</button></p>
</form>`;
  res.send(shell({ active: 'users', me, flash: takeFlash(req), ok: takeFlashOk(req), body: `
<h1>Utilisateurs</h1>
<p class="hint">Clique sur un compte pour gérer son rôle, ses limites et voir sa consommation.</p>
<div class="panel">${table}</div>
<div class="panel"><h2>Défauts globaux (ressources)</h2>${gForm}</div>`}));
});

// Détail d'un utilisateur (admin) : rôle, conso réelle (par VM + total), limites (override).
app.get('/users/:uid', async (req, res) => {
  const ctx = await load(req, res); if (!ctx) return;
  const { me } = ctx;
  if (me.role !== 'admin') return res.redirect('/');
  let lim = { users: [] };
  try { lim = await back('GET', '/limits', undefined, req.session.token); } catch (e) { /* ignore */ }
  const u = (lim.users || []).find((x) => x.uid === req.params.uid);
  if (!u) return res.redirect('/users');
  const ov = u.override || {}; const use = u.usage || {};
  const qF = ['cpu', 'ram', 'disk'];
  const fld = (grp, f) => limField(grp, f, (ov[grp] || {})[f]);
  // Nombre de sauvegardes par VM (live, lu sur le storage — best-effort).
  let bcounts = {};
  try { bcounts = await back('GET', '/users/' + encodeURIComponent(req.params.uid) + '/backup-counts', undefined, req.session.token); } catch (e) { /* ignore */ }
  const vmRows = (u.vms || []).map((v) =>
    `<tr><td>${esc(v.name)}</td><td><code>${esc(v.vmid)}</code></td><td>${esc(v.cpu)}</td><td>${ram(v.ram)}</td><td>${esc(v.disk)} Go</td><td>${esc(bcounts[String(v.vmid)] || 0)}</td></tr>`).join('')
    || '<tr><td colspan="6" class="muted">Aucune VM.</td></tr>';
  res.send(shell({ active: 'users', me, flash: takeFlash(req), ok: takeFlashOk(req), body: `
<a class="back" href="/users">← Utilisateurs</a>
<div class="row"><h1>${esc(u.email)} <span class="muted" style="font-size:1rem">tenant <code>${esc(u.uid)}</code></span></h1></div>
<div class="panel"><h2>Rôle</h2>
  <p class="hint">Le rôle admin donne accès à la gestion des comptes, invites, limites et logs. On ne peut pas retirer le dernier admin.</p>
  <form method="post" action="/users/${encodeURIComponent(u.uid)}/role" class="inline">
    <div class="chk"><input id="radmin" type="checkbox" name="admin"${u.role === 'admin' ? ' checked' : ''}><label for="radmin">Administrateur</label></div>
    <div><button class="btn btn-primary" type="submit">Enregistrer le rôle</button></div>
  </form></div>
<div class="panel"><h2>Consommation</h2>
  <table><tr><th>VM</th><th>VMID</th><th>vCPU</th><th>RAM</th><th>Disque</th><th>Sauvegardes</th></tr>
  ${vmRows}
  <tr style="font-weight:600"><td colspan="2">Total (${(u.vms || []).length} VM)</td><td>${use.cpu || 0}</td><td>${ram(use.ram || 0)}</td><td>${use.disk || 0} Go</td><td></td></tr></table></div>
<div class="panel"><h2>Limites (override)</h2>
  <p class="hint">Champ vide = hérite du défaut global.</p>
  <form method="post" action="/admin/limits/user/${encodeURIComponent(u.uid)}">
    <p class="muted" style="margin:.3rem 0">Budget cumulé (cpu / ram / disque)</p><div class="inline">${qF.map((f) => fld('quota', f)).join('')}</div>
    <p class="muted" style="margin:.8rem 0 .3rem">Sauvegardes conservées par VM</p><div class="inline">${fld('backups', 'keep')}</div>
    <p style="margin-top:1rem"><button class="btn btn-primary" type="submit">Enregistrer les limites</button></p>
  </form></div>`}));
});

app.post('/users/:uid/role', async (req, res) => {
  if (req.session.uid && req.session.role === 'admin') {
    try { await back('POST', '/users/' + encodeURIComponent(req.params.uid) + '/role', { admin: req.body.admin === 'on' }, req.session.token);
      req.session.flashOk = 'Rôle enregistré.'; }
    catch (e) { req.session.flash = e.detail || 'changement de rôle refusé'; }
  }
  res.redirect('/users/' + encodeURIComponent(req.params.uid));
});

app.post('/admin/limits/global', async (req, res) => {
  if (req.session.uid && req.session.role === 'admin') {
    try { await back('PUT', '/limits/global', parseLimits(req.body), req.session.token);
      req.session.flashOk = 'Défauts globaux enregistrés.'; }
    catch (e) { req.session.flash = e.detail || 'enregistrement refusé'; }
  }
  res.redirect('/users');
});

app.post('/admin/limits/user/:uid', async (req, res) => {
  if (req.session.uid && req.session.role === 'admin') {
    try { await back('PUT', '/limits/user/' + encodeURIComponent(req.params.uid), parseLimits(req.body), req.session.token);
      req.session.flashOk = 'Limites enregistrées.'; }
    catch (e) { req.session.flash = e.detail || 'enregistrement refusé'; }
  }
  res.redirect('/users/' + encodeURIComponent(req.params.uid));
});

// Journal d'audit (admin) — événements lus depuis le back (fichier chiffré côté infra).
app.get('/audit', async (req, res) => {
  const ctx = await load(req, res); if (!ctx) return;
  const { me } = ctx;
  if (me.role !== 'admin') return res.redirect('/');
  let events = [];
  try { const r = await back('GET', '/audit', undefined, req.session.token); events = r.events || []; }
  catch (e) { /* ignore */ }
  const rows = events.map((e) =>
    `<tr><td class="muted">${esc(e.ts)}</td><td>${esc(e.email || e.actor)}</td><td><code>${esc(e.action)}</code></td>
<td>${esc(e.target || '')}</td><td>${e.result === 'ok' ? '✓' : `<span class="warn-text">${esc(e.result)}</span>`}</td>
<td class="muted">${esc(e.detail || '')}</td></tr>`).join('');
  const table = rows
    ? `<table><tr><th>Date</th><th>Acteur</th><th>Action</th><th>Cible</th><th>Résultat</th><th>Détail</th></tr>${rows}</table>`
    : '<p class="empty">Aucun événement.</p>';
  res.send(shell({ active: 'audit', me, flash: takeFlash(req), body: `
<h1>Journal d'audit</h1>
<p class="hint">Actions sensibles (connexions, VM, réseau, invites, comptes) — les ${events.length} plus récentes.</p>
<div class="panel">${table}</div>`}));
});

app.post('/admin/invite', async (req, res) => {
  if (req.session.uid && req.session.role === 'admin') {
    try {
      const r = await back('POST', '/invites',
        { max_uses: parseInt(req.body.max_uses, 10), days: parseInt(req.body.days, 10) }, req.session.token);
      req.session.lastInvite = r.token;
    } catch (e) { req.session.flash = e.detail || 'génération refusée'; }
  }
  res.redirect('/invites');
});

app.post('/admin/invite/:id/delete', async (req, res) => {
  if (req.session.uid && req.session.role === 'admin') {
    try { await back('DELETE', '/invites/' + encodeURIComponent(req.params.id), undefined, req.session.token);
      req.session.flashOk = 'Invite supprimé.'; }
    catch (e) { req.session.flash = e.detail || 'suppression refusée'; }
  }
  res.redirect('/invites');
});

// --- Relais WebSocket de la console : navigateur -> [front] -> back -> PVE ------------------
// L'upgrade WS n'est PAS traité par les middlewares Express : on rejoue la session À LA MAIN
// pour authentifier, on vérifie l'Origin (anti-CSWSH ; sameSite lax couvre déjà), puis on
// ouvre le WS back (bearer + jeton de session) AVANT d'accepter le navigateur -> aucune trame
// RFB perdue. Le back injecte le token PVE vers PVE ; le front ne fait que tunneler les octets.
const wssConsole = new WebSocket.Server({
  noServer: true,
  handleProtocols: (protocols) => (protocols.has('binary') ? 'binary' : false),
});

const server = app.listen(PORT, '0.0.0.0', () => console.log(`webui-front (design) sur :${PORT}`));

server.on('upgrade', (req, socket, head) => {
  let u;
  try { u = new URL(req.url, 'http://localhost'); } catch { socket.destroy(); return; }
  const m = u.pathname.match(/^\/vm\/([^/]+)\/console\/ws$/);
  if (!m) { socket.destroy(); return; }                 // seul le WS console est accepté
  const origin = req.headers.origin;
  if (origin && origin !== PUBLIC_ORIGIN) { socket.destroy(); return; }
  sessionMiddleware(req, {}, () => {
    const token = req.session && req.session.token;
    if (!token) { socket.destroy(); return; }
    const name = decodeURIComponent(m[1]);
    const sid = u.searchParams.get('sid') || '';
    const backUrl = BACK.replace(/^http/, 'ws')
      + '/vms/' + encodeURIComponent(name) + '/console/ws?sid=' + encodeURIComponent(sid);
    const up = new WebSocket(backUrl, ['binary'],
      { headers: { Authorization: 'Bearer ' + API_SECRET, 'X-Webui-Token': token } });
    const reject = () => socket.destroy();
    up.on('error', reject);
    up.on('unexpected-response', reject);
    up.on('open', () => {
      up.removeListener('error', reject);
      up.removeListener('unexpected-response', reject);
      wssConsole.handleUpgrade(req, socket, head, (ws) => {
        ws.on('message', (d, isBinary) => { if (up.readyState === WebSocket.OPEN) up.send(d, { binary: isBinary }); });
        up.on('message', (d, isBinary) => { if (ws.readyState === WebSocket.OPEN) ws.send(d, { binary: isBinary }); });
        const close = () => { try { ws.close(); } catch (e) { /* */ } try { up.close(); } catch (e) { /* */ } };
        ws.on('close', close); ws.on('error', close);
        up.on('close', close); up.on('error', close);
      });
    });
  });
});
