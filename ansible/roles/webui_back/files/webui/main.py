"""API interne de la WebUI (back, infra). Consommée UNIQUEMENT par le front (DMZ) :
le pare-feu n'ouvre que front -> back:8000, et chaque requête porte le secret partagé
(Authorization: Bearer <WEBUI_API_SECRET>, « est-ce bien le front »).

IDENTITÉ : le back NE fait PLUS confiance à un en-tête d'identité posé par le front. À la
fin de l'OAuth, il émet un JETON DE SESSION signé par une clé BACK-ONLY
(WEBUI_SESSION_TOKEN_SECRET, absente du front) lié à l'uid + expiration. Le front le stocke
et le présente (X-Webui-Token) à chaque appel ; le back DÉRIVE l'uid du jeton vérifié
(current_uid). Une RCE sur le front ne peut donc plus forger l'identité d'un compte
arbitraire — au pire elle rejoue les jetons des SESSIONS ACTIVES qu'elle détient.

Lancée par systemd via uvicorn (webui-api.service). Pas de docs OpenAPI exposées.
"""
import asyncio
import base64
import hmac
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

from fastapi import Depends, FastAPI, Header, HTTPException, WebSocket
from pydantic import BaseModel

import crypto
import ops
import pve
import store

API_SECRET = os.environ["WEBUI_API_SECRET"]          # injecté par systemd (webui.env)
# OAuth Google : l'ÉCHANGE (code -> id_token) est fait ICI (back, non exposé) -> le
# client_secret Google ne vit PLUS sur le front (DMZ) et c'est le back qui établit
# l'email (le front ne peut plus affirmer une identité au login).
GOOGLE_CLIENT_ID = os.environ.get("WEBUI_GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("WEBUI_GOOGLE_CLIENT_SECRET", "")
# Clé BACK-ONLY de signature des jetons de session (HMAC). Absente du front -> un front
# compromis ne peut pas forger de jeton pour un compte arbitraire. TTL en secondes.
SESSION_TOKEN_SECRET = os.environ.get("WEBUI_SESSION_TOKEN_SECRET", "").encode()
SESSION_TTL = int(os.environ.get("WEBUI_SESSION_TTL", str(24 * 3600)))
# Admin par défaut : codé (ops.ADMIN_EMAIL, surchargeable par WEBUI_ADMIN_EMAIL) -> cet
# email est admin à la connexion, sans invite/seed. Le role des AUTRES comptes vit dans
# app-data (role: admin), posé par l'onglet Utilisateurs.
VM_CONFIG = json.loads(os.environ.get("WEBUI_VM_CONFIG",
                       '{"os_list":[],"quota":{"cpu":1,"ram":512,"disk":10},"backups":{"keep":3}}'))
# Filet de sécurité : garantit les groupes de limites même si l'env est ancien (évite un
# KeyError dans effective_limits/limits_overview -> quota admin qui s'affiche vide).
VM_CONFIG.setdefault("quota", {"cpu": 1, "ram": 512, "disk": 10})
VM_CONFIG.setdefault("backups", {"keep": 3})
_DAYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]  # 0..6

app = FastAPI(title="webui back", docs_url=None, redoc_url=None, openapi_url=None)


def require_secret(authorization: str = Header(default="")):
    """Vérifie le secret partagé en temps constant. Le front est le seul appelant légitime."""
    if not hmac.compare_digest(authorization, f"Bearer {API_SECRET}"):
        raise HTTPException(status_code=401, detail="non autorisé")


@app.get("/health")
def health():
    """Sonde de vie (sans secret)."""
    return {"status": "ok"}


@app.get("/whoami", dependencies=[Depends(require_secret)])
def whoami():
    return {"service": "webui-back", "authenticated": True}


# --- Comptes ----------------------------------------------------------------
def _b64url_json(segment):
    """Décode un segment base64url (sans padding) d'un JWT -> dict."""
    pad = segment + "=" * (-len(segment) % 4)
    return json.loads(base64.urlsafe_b64decode(pad))


def _google_email(code, redirect_uri):
    """Échange le code OAuth chez Google (client_secret BACK-ONLY), valide l'id_token
    (aud = notre client_id, iss = Google, email vérifié) et renvoie l'email (minuscules).
    La signature n'est pas revérifiée : l'id_token vient directement de l'endpoint token de
    Google sur TLS (code flow). Lève HTTPException sur tout échec."""
    data = urllib.parse.urlencode({
        "code": code, "client_id": GOOGLE_CLIENT_ID, "client_secret": GOOGLE_CLIENT_SECRET,
        "redirect_uri": redirect_uri, "grant_type": "authorization_code",
    }).encode()
    req = urllib.request.Request(
        "https://oauth2.googleapis.com/token", data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            tok = json.loads(r.read() or b"{}")
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="échange OAuth Google échoué")
    if not tok.get("id_token"):
        raise HTTPException(status_code=400, detail="échange OAuth refusé")
    try:
        payload = _b64url_json(tok["id_token"].split(".")[1])
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="id_token illisible")
    if payload.get("aud") != GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=400, detail="jeton OAuth invalide (audience)")
    if payload.get("iss") not in ("https://accounts.google.com", "accounts.google.com"):
        raise HTTPException(status_code=400, detail="jeton OAuth invalide (émetteur)")
    if not payload.get("email") or payload.get("email_verified") is not True:
        raise HTTPException(status_code=400, detail="email Google non vérifié")
    return str(payload["email"]).lower()


# --- Jetons de session signés (back-only) -----------------------------------
def _b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _issue_token(uid):
    """Jeton de session signé HMAC (clé back-only). Forme : 'payload.sig' où
    payload = base64url({uid, exp})."""
    payload = _b64u(json.dumps({"uid": uid, "exp": int(time.time()) + SESSION_TTL},
                               separators=(",", ":")).encode())
    sig = _b64u(hmac.new(SESSION_TOKEN_SECRET, payload.encode(), "sha256").digest())
    return f"{payload}.{sig}"


def _verify_token(token):
    """Vérifie la signature (temps constant) + l'expiration. Renvoie l'uid, ou None."""
    try:
        payload, sig = token.split(".", 1)
        expected = _b64u(hmac.new(SESSION_TOKEN_SECRET, payload.encode(), "sha256").digest())
        if not hmac.compare_digest(sig, expected):
            return None
        data = _b64url_json(payload)
        if int(data.get("exp", 0)) < int(time.time()):
            return None
        return data.get("uid") or None
    except Exception:  # noqa: BLE001
        return None


def current_uid(x_webui_token: str = Header(...)):
    """Identité de l'appelant DÉRIVÉE du jeton de session signé (pas d'en-tête de confiance).
    Lève 401 si le jeton est absent, falsifié ou expiré."""
    uid = _verify_token(x_webui_token)
    if uid is None:
        raise HTTPException(status_code=401, detail="session invalide ou expirée")
    return uid


class OAuthIn(BaseModel):
    code: str
    redirect_uri: str
    token: str | None = None


@app.post("/oauth/google", dependencies=[Depends(require_secret)])
def oauth_google(body: OAuthIn):
    """Connexion / inscription OAuth. Le back fait l'ÉCHANGE Google LUI-MÊME (le front ne
    voit jamais le client_secret et n'affirme pas l'email) puis login/signup. Renvoie la
    vue du compte (+ tenant alloué) ET un JETON DE SESSION signé (à présenter ensuite)."""
    email = _google_email(body.code, body.redirect_uri)

    def do(s):
        existed = ops._find_by_email(s["app"]["users"], email)[0] is not None
        uid, _ = ops.login_or_signup(s, email, body.token)
        return uid, existed, ops.user_view(s, uid)
    try:
        uid, existed, view = store.mutate(do, "webui: connexion")
    except ops.OpError as e:
        store.audit("?", "login", result="denied", email=email, detail=str(e))
        raise HTTPException(status_code=400, detail=str(e))
    store.audit(uid, "login" if existed else "signup", email=email)
    return {**view, "token": _issue_token(uid)}


@app.get("/me", dependencies=[Depends(require_secret)])
def me(uid: str = Depends(current_uid)):
    """Vue lecture du compte courant (uid DÉRIVÉ du jeton de session signé, cf. current_uid)
    + statut LIVE des VM (lu depuis Proxmox, best-effort). Absente du PVE = pas encore créée
    (« provisioning »)."""
    try:
        view = store.read(lambda s: ops.user_view(s, uid, VM_CONFIG))
    except ops.OpError as e:
        raise HTTPException(status_code=404, detail=str(e))
    st = pve.statuses([vm["vmid"] for vm in view.get("vms", [])])
    for vm in view.get("vms", []):
        vm["status"] = st.get(vm["vmid"], "provisioning")
    return view


# --- VM (catalogue, clé SSH, création) --------------------------------------
@app.get("/config", dependencies=[Depends(require_secret)])
def config():
    """Catalogue OS + hôte public (pour le formulaire / commandes). Le quota (budget) est serveur."""
    return {"os_list": VM_CONFIG["os_list"], "public_host": VM_CONFIG.get("public_host", "")}


class SshKeyIn(BaseModel):
    pubkey: str


@app.put("/me/ssh-key", dependencies=[Depends(require_secret)])
def set_ssh_key(body: SshKeyIn, uid: str = Depends(current_uid)):
    try:
        store.mutate(lambda s: ops.set_ssh_key(s, uid, body.pubkey), "webui: compte")
    except ops.OpError as e:
        raise HTTPException(status_code=400, detail=str(e))
    store.audit(uid, "ssh_key.set")
    return {"ok": True}


@app.delete("/me", dependencies=[Depends(require_secret)])
def delete_me(uid: str = Depends(current_uid)):
    """L'utilisateur supprime son propre compte (cascade : tenant + VM + réseau)."""
    try:
        store.mutate(lambda s: ops.delete_account(s, uid), "webui: compte")
    except ops.OpError as e:
        raise HTTPException(status_code=400, detail=str(e))
    store.audit(uid, "account.delete")
    return {"ok": True}


class VmIn(BaseModel):
    name: str
    os: str
    cpu: int
    ram: int
    disk: int
    user: str = "admin"
    ssh_key: str | None = None
    password: str | None = None


@app.post("/vms", dependencies=[Depends(require_secret)])
def create_vm(body: VmIn, uid: str = Depends(current_uid)):
    # Mot de passe : validé (force) ICI puis CHIFFRÉ (age) avant stockage -> jamais de
    # clair dans tenants.yml. ops ne reçoit que le ciphertext (opaque).
    pwd_enc = None
    if body.password:
        if len(body.password) < 12:
            raise HTTPException(status_code=400, detail="mot de passe trop court (12 caractères minimum)")
        try:
            pwd_enc = crypto.encrypt_password(body.password)
        except crypto.CryptoError as e:
            raise HTTPException(status_code=500, detail=str(e))
    try:
        vm = store.mutate(
            lambda s: ops.create_vm(s, uid, body.name, body.os,
                                    body.cpu, body.ram, body.disk, VM_CONFIG,
                                    body.user, body.ssh_key, pwd_enc),
            "webui: vm")
    except ops.OpError as e:
        raise HTTPException(status_code=400, detail=str(e))
    store.audit(uid, "vm.create", target=str(vm.get("vmid", body.name)),
                detail=f"{body.name} · {body.os} {body.cpu}c/{body.ram}M/{body.disk}G")
    return vm


@app.delete("/vms/{name}", dependencies=[Depends(require_secret)])
def delete_vm(name: str, uid: str = Depends(current_uid)):
    try:
        vmid = store.mutate(lambda s: ops.delete_vm(s, uid, name), "webui: vm")
    except ops.OpError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # Les sauvegardes ne sont PAS gérées par tofu : on les purge ici (sinon orphelines sur
    # le storage). Best-effort — la VM/le disque sont détruits par le runner au reconcile.
    n = pve.delete_all_backups(vmid)
    store.audit(uid, "vm.delete", target=str(vmid),
                detail=f"{name}" + (f" · {n} sauvegarde(s) purgée(s)" if n else ""))
    return {"ok": True}


class ResizeIn(BaseModel):
    cpu: int
    ram: int
    disk: int


@app.post("/vms/{name}/resize", dependencies=[Depends(require_secret)])
def resize_vm(name: str, body: ResizeIn, uid: str = Depends(current_uid)):
    """Le client change vCPU/RAM/disque de SA VM (disque en hausse seule). Prend effet au
    reboot pour cpu/ram (le reconcile ne redémarre pas). Re-valide le quota effectif."""
    try:
        vm = store.mutate(
            lambda s: ops.resize_vm(s, uid, name, body.cpu, body.ram, body.disk, VM_CONFIG),
            "webui: vm")
    except ops.OpError as e:
        raise HTTPException(status_code=400, detail=str(e))
    store.audit(uid, "vm.resize", target=str(vm.get("vmid", name)),
                detail=f"{body.cpu}c/{body.ram}M/{body.disk}G")
    return vm


# --- Sauvegardes de VM (LIVE : lues/écrites sur Proxmox, jamais persistées) --
# Comme la puissance : impératif via le broker borné (token WebuiBackup), état relu depuis
# le storage. Rétention = keep effectif du tenant, appliquée par vzdump (prune-backups).
class VolidIn(BaseModel):
    volid: str


def _own_vmid(uid, name):
    """Résout+valide la propriété d'une VM du tenant, ou lève 404."""
    try:
        return store.read(lambda s: ops.vmid_of(s, uid, name))
    except ops.OpError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/vms/{name}/backups", dependencies=[Depends(require_secret)])
def list_backups(name: str, uid: str = Depends(current_uid)):
    """Archives de sauvegarde de la VM (live) + activité en cours ('backup'/'restore'/None).
    Propriété validée."""
    vmid = _own_vmid(uid, name)
    return {"backups": pve.list_backups(vmid), "activity": pve.backup_activity(vmid)}


@app.get("/vms/{name}/backup-activity", dependencies=[Depends(require_secret)])
def backup_activity(name: str, uid: str = Depends(current_uid)):
    """Activité en cours + nb d'archives (léger, pour le polling live de la page VM :
    l'activité anime le badge, le compte détecte l'apparition d'une nouvelle sauvegarde)."""
    vmid = _own_vmid(uid, name)
    return {"activity": pve.backup_activity(vmid), "count": len(pve.list_backups(vmid))}


@app.post("/vms/{name}/backups", dependencies=[Depends(require_secret)])
def create_backup(name: str, uid: str = Depends(current_uid)):
    """Sauvegarde manuelle : vzdump + purge à la rétention effective du tenant (asynchrone)."""
    vmid = _own_vmid(uid, name)
    keep = store.read(lambda s: ops.retention_of(s, uid, VM_CONFIG))
    try:
        pve.create_backup(vmid, keep)
    except pve.PveError as e:
        store.audit(uid, "vm.backup", target=str(vmid), result="error", detail=str(e)[:80])
        raise HTTPException(status_code=502, detail=str(e))
    store.audit(uid, "vm.backup", target=str(vmid), detail=f"keep-last={keep}")
    return {"ok": True}


class BackupScheduleIn(BaseModel):
    enabled: bool
    day: int = 0     # 0 = lundi .. 6 = dimanche
    hour: int = 3    # 0-23 (heure locale Europe/Paris)


@app.put("/vms/{name}/backup-schedule", dependencies=[Depends(require_secret)])
def set_backup_schedule(name: str, body: BackupScheduleIn, uid: str = Depends(current_uid)):
    """Planifie (hebdo, jour+heure) ou retire la sauvegarde AUTO de cette VM. Défaut : aucune."""
    vmid = _own_vmid(uid, name)
    try:
        r = store.mutate(
            lambda s: ops.set_vm_backup(s, uid, name, body.enabled, body.day, body.hour),
            "webui: sauvegarde")
    except ops.OpError as e:
        raise HTTPException(status_code=400, detail=str(e))
    detail = f"{_DAYS[body.day]} {body.hour}h" if body.enabled else "off"
    store.audit(uid, "vm.backup.schedule", target=str(vmid), detail=detail)
    return r


@app.post("/vms/{name}/backups/restore", dependencies=[Depends(require_secret)])
def restore_backup(name: str, body: VolidIn, uid: str = Depends(current_uid)):
    """Restauration EN PLACE (rollback destructif). L'archive doit appartenir à CETTE VM et
    la VM doit être ARRÊTÉE. Le reconcile runner réaligne ensuite la config (Tofu refresh)."""
    vmid = _own_vmid(uid, name)
    if body.volid not in {b["volid"] for b in pve.list_backups(vmid)}:
        raise HTTPException(status_code=404, detail="sauvegarde introuvable")
    if pve.statuses([vmid]).get(vmid) != "stopped":
        raise HTTPException(status_code=409, detail="arrête la VM avant de restaurer une sauvegarde")
    try:
        pve.restore_backup(vmid, body.volid)
    except pve.PveError as e:
        store.audit(uid, "vm.backup.restore", target=str(vmid), result="error", detail=str(e)[:80])
        raise HTTPException(status_code=502, detail=str(e))
    store.audit(uid, "vm.backup.restore", target=str(vmid), detail=body.volid.split("/")[-1])
    return {"ok": True}


@app.delete("/vms/{name}/backups", dependencies=[Depends(require_secret)])
def delete_backup(name: str, body: VolidIn, uid: str = Depends(current_uid)):
    """Supprime une archive (qui DOIT appartenir à cette VM)."""
    vmid = _own_vmid(uid, name)
    if body.volid not in {b["volid"] for b in pve.list_backups(vmid)}:
        raise HTTPException(status_code=404, detail="sauvegarde introuvable")
    try:
        pve.delete_backup(body.volid)
    except pve.PveError as e:
        raise HTTPException(status_code=502, detail=str(e))
    store.audit(uid, "vm.backup.delete", target=str(vmid), detail=body.volid.split("/")[-1])
    return {"ok": True}


@app.post("/internal/backup-sweep", dependencies=[Depends(require_secret)])
def backup_sweep():
    """Balayage AUTOMATIQUE HORAIRE (déclenché par le timer systemd du back via curl localhost
    + secret partagé — PAS de jeton de session). Sauvegarde les VM dont le planning hebdo tombe
    sur l'heure courante (heure locale Europe/Paris) et purge à leur rétention. Tout en-process
    (verrou du store) : aucun writer concurrent. Best-effort par VM."""
    lt = time.localtime()
    targets = store.read(lambda s: ops.backup_targets(s, VM_CONFIG, lt.tm_wday, lt.tm_hour))
    ok = err = 0
    for tgt in targets:
        try:
            pve.create_backup(tgt["vmid"], tgt["keep"])
            store.audit("system", "vm.backup", target=str(tgt["vmid"]),
                        detail=f"auto keep-last={tgt['keep']}")
            ok += 1
        except pve.PveError as e:
            store.audit("system", "vm.backup", target=str(tgt["vmid"]), result="error", detail=str(e)[:80])
            err += 1
    return {"total": len(targets), "started": ok, "errors": err}


class PowerIn(BaseModel):
    action: str   # start | shutdown | stop | reboot


@app.post("/vms/{name}/power", dependencies=[Depends(require_secret)])
def vm_power(name: str, body: PowerIn, uid: str = Depends(current_uid)):
    """Action de puissance : 100 % IMPÉRATIVE via l'API Proxmox (broker borné), effet
    immédiat. L'alimentation n'est PAS persistée (ni tenants.yml ni terraform) ; le
    statut réel est relu depuis le PVE (cf. /me). On valide la propriété de la VM AVANT."""
    if body.action not in ops._POWER_ACTIONS:
        raise HTTPException(status_code=400, detail="action invalide")
    try:
        vmid = store.read(lambda s: ops.vmid_of(s, uid, name))
    except ops.OpError as e:
        raise HTTPException(status_code=404, detail=str(e))
    try:
        pve.power(vmid, body.action)
    except pve.PveError as e:
        store.audit(uid, "vm.power", target=str(vmid), result="error", detail=body.action)
        raise HTTPException(status_code=502, detail=str(e))
    # Un reboot/start APPLIQUE la config cpu/ram en attente sur l'hôte -> on lève le plancher
    # de facturation du quota (seulement s'il y en avait un, pour éviter une écriture inutile).
    if body.action in ("start", "reboot") and store.read(lambda s: bool(ops._runsize(s, uid, vmid))):
        store.mutate(lambda s: ops.apply_pending_size(s, uid, vmid), "webui: reboot applique cpu/ram")
    store.audit(uid, "vm.power", target=str(vmid), detail=body.action)
    return {"ok": True, "action": body.action}


# --- Console noVNC : mint HTTP + relais WebSocket (token PVE back-only) ------
# La console donne un accès clavier/écran « physique » à la VM (interrompre GRUB, single-user,
# reset root) : LÉGITIME car c'est SA VM ; on valide la propriété du vmid comme partout. Le
# token WebuiConsole ne quitte jamais le back : le front ne fait que tunneler le WebSocket.
try:
    import aiohttp   # client WS async (back -> PVE) ; installé par le rôle webui_back
except ImportError:  # dép absente -> la console est simplement indisponible (le reste marche)
    aiohttp = None

# Stash court (in-process, worker uvicorn unique) : porte le {port, ticket} minté à l'ouverture
# HTTP jusqu'au relais WS. Le navigateur ne reçoit qu'un `sid` opaque + le mot de passe RFB ;
# le ticket/port/token ne transitent JAMAIS côté public. Usage unique + TTL court.
_CONSOLE_TTL = 30
_console_sessions = {}


def _console_put(uid, vmid, port, ticket):
    now = time.time()
    for k in [k for k, v in _console_sessions.items() if v["exp"] < now]:  # purge opportuniste
        _console_sessions.pop(k, None)
    sid = secrets.token_urlsafe(24)
    _console_sessions[sid] = {"uid": uid, "vmid": vmid, "port": port,
                              "ticket": ticket, "exp": now + _CONSOLE_TTL}
    return sid


def _console_pop(sid):
    sess = _console_sessions.pop(sid, None) if sid else None
    if not sess or sess["exp"] < time.time():
        return None
    return sess


@app.post("/vms/{name}/console", dependencies=[Depends(require_secret)])
def open_console(name: str, uid: str = Depends(current_uid)):
    """Ouvre une session console : mint un ticket vncproxy (la VM doit être ALLUMÉE) et renvoie
    {password, sid}. Le navigateur présente `password` à noVNC (auth RFB de bout en bout) et
    `sid` pour ouvrir le WebSocket ; ni le token PVE ni le ticket/port ne quittent le back."""
    vmid = _own_vmid(uid, name)
    if pve.statuses([vmid]).get(vmid) != "running":
        raise HTTPException(status_code=409, detail="démarre la VM pour ouvrir la console")
    try:
        tk = pve.console_ticket(vmid)
    except pve.PveError as e:
        store.audit(uid, "vm.console", target=str(vmid), result="error", detail=str(e)[:80])
        raise HTTPException(status_code=502, detail=str(e))
    sid = _console_put(uid, vmid, tk["port"], tk["ticket"])
    store.audit(uid, "vm.console", target=str(vmid))
    return {"password": tk["password"], "sid": sid}


async def _console_relay(browser, up):
    """Pont bidirectionnel navigateur(front) <-> PVE en octets bruts (RFB dans des trames WS
    binaires). S'arrête dès qu'un côté ferme."""
    async def b2p():
        try:
            while True:
                await up.send_bytes(await browser.receive_bytes())
        except Exception:  # noqa: BLE001  (déconnexion navigateur/front)
            pass

    async def p2b():
        try:
            async for msg in up:
                if msg.type == aiohttp.WSMsgType.BINARY:
                    await browser.send_bytes(msg.data)
                elif msg.type == aiohttp.WSMsgType.TEXT:
                    await browser.send_text(msg.data)
                else:
                    break
        except Exception:  # noqa: BLE001
            pass

    t1, t2 = asyncio.create_task(b2p()), asyncio.create_task(p2b())
    _done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
    for t in pending:
        t.cancel()


@app.websocket("/vms/{name}/console/ws")
async def console_ws(websocket: WebSocket, name: str):
    """Relais WebSocket : navigateur -> front -> [ici] -> PVE vncwebsocket. Auth identique aux
    routes HTTP (secret partagé front->back + jeton de session signé). Le back injecte le token
    WebuiConsole vers PVE ; il ne transite jamais côté public."""
    if aiohttp is None or not hmac.compare_digest(
            websocket.headers.get("authorization", ""), f"Bearer {API_SECRET}"):
        await websocket.close(code=1008)
        return
    uid = _verify_token(websocket.headers.get("x-webui-token", ""))
    if not uid:
        await websocket.close(code=1008)
        return
    sess = _console_pop(websocket.query_params.get("sid", ""))
    if not sess or sess["uid"] != uid:
        await websocket.close(code=1008)
        return
    try:                                    # la VM doit toujours appartenir à l'appelant
        vmid = store.read(lambda s: ops.vmid_of(s, uid, name))
    except ops.OpError:
        await websocket.close(code=1008)
        return
    if vmid != sess["vmid"]:
        await websocket.close(code=1008)
        return
    url, headers = pve.console_ws_target(vmid, sess["port"], sess["ticket"])
    await websocket.accept(subprotocol="binary")
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=10)) as cs:
            async with cs.ws_connect(url, headers=headers, ssl=pve._CTX,
                                     protocols=("binary",), max_msg_size=0) as up:
                await _console_relay(websocket, up)
    except Exception:  # noqa: BLE001  (PVE injoignable / ticket expiré / fermeture)
        pass
    finally:
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001
            pass


# --- Réseau : ports (forwards) + routes reverse-proxy -----------------------
class ForwardIn(BaseModel):
    vmid: int
    port: int
    proto: str = "tcp"
    pub_port: int | None = None


@app.post("/forwards", dependencies=[Depends(require_secret)])
def add_forward(body: ForwardIn, uid: str = Depends(current_uid)):
    try:
        fwd = store.mutate(
            lambda s: ops.add_forward(s, uid, body.vmid, body.port, body.proto, body.pub_port),
            "webui: réseau")
    except ops.OpError as e:
        raise HTTPException(status_code=400, detail=str(e))
    store.audit(uid, "forward.add", target=str(body.vmid),
                detail=f"{fwd['pub_port']}->{fwd['port']}/{fwd['proto']}")
    return fwd


@app.delete("/forwards/{pub_port}", dependencies=[Depends(require_secret)])
def delete_forward(pub_port: int, uid: str = Depends(current_uid)):
    try:
        store.mutate(lambda s: ops.delete_forward(s, uid, pub_port), "webui: réseau")
    except ops.OpError as e:
        raise HTTPException(status_code=400, detail=str(e))
    store.audit(uid, "forward.delete", target=str(pub_port))
    return {"ok": True}


class ProxyIn(BaseModel):
    vmid: int
    domain: str
    http: bool = False
    https: bool = True
    http_port: int = 80
    https_port: int = 443


@app.post("/proxy", dependencies=[Depends(require_secret)])
def add_proxy(body: ProxyIn, uid: str = Depends(current_uid)):
    try:
        entry = store.mutate(
            lambda s: ops.add_proxy(s, uid, body.vmid, body.domain, body.http, body.https,
                                    body.http_port, body.https_port),
            "webui: réseau")
    except ops.OpError as e:
        raise HTTPException(status_code=400, detail=str(e))
    store.audit(uid, "proxy.add", target=body.domain, detail=str(body.vmid))
    return entry


@app.delete("/proxy/{domain}", dependencies=[Depends(require_secret)])
def delete_proxy(domain: str, uid: str = Depends(current_uid)):
    try:
        store.mutate(lambda s: ops.delete_proxy(s, uid, domain), "webui: réseau")
    except ops.OpError as e:
        raise HTTPException(status_code=400, detail=str(e))
    store.audit(uid, "proxy.delete", target=domain)
    return {"ok": True}


class InviteIn(BaseModel):
    max_uses: int = 1
    days: int = 7


@app.post("/invites", dependencies=[Depends(require_secret)])
def create_invite(body: InviteIn, uid: str = Depends(current_uid)):
    """L'admin génère un invite_token (clair renvoyé une seule fois)."""
    try:
        token = store.mutate(
            lambda s: ops.gen_invite(s, uid, body.max_uses, body.days),
            "webui: invite")
    except ops.OpError as e:
        raise HTTPException(status_code=403, detail=str(e))
    store.audit(uid, "invite.create", detail=f"{body.max_uses} usages / {body.days}j")
    return {"token": token}


@app.get("/invites", dependencies=[Depends(require_secret)])
def list_invites(uid: str = Depends(current_uid)):
    """Liste des invites (métadonnées, sans le hash) — admin."""
    try:
        return store.read(lambda s: ops.list_invites(s, uid))
    except ops.OpError as e:
        raise HTTPException(status_code=403, detail=str(e))


@app.delete("/invites/{invite_id}", dependencies=[Depends(require_secret)])
def revoke_invite(invite_id: str, uid: str = Depends(current_uid)):
    """L'admin supprime un invite."""
    try:
        store.mutate(lambda s: ops.revoke_invite(s, uid, invite_id), "webui: invite")
    except ops.OpError as e:
        raise HTTPException(status_code=403, detail=str(e))
    store.audit(uid, "invite.revoke", target=invite_id)
    return {"ok": True}


@app.get("/audit", dependencies=[Depends(require_secret)])
def get_audit(uid: str = Depends(current_uid)):
    """Journal d'audit (admin uniquement) : derniers événements, plus récents d'abord."""
    try:
        store.read(lambda s: ops._require_admin(s, uid))  # lève OpError si non-admin
    except ops.OpError as e:
        raise HTTPException(status_code=403, detail=str(e))
    return {"events": store.read_audit(300)}


@app.get("/users", dependencies=[Depends(require_secret)])
def list_users(uid: str = Depends(current_uid)):
    """Tous les comptes (admin) — onglet Utilisateurs."""
    try:
        return store.read(lambda s: ops.list_users(s, uid))
    except ops.OpError as e:
        raise HTTPException(status_code=403, detail=str(e))


@app.get("/users/{target_uid}/backup-counts", dependencies=[Depends(require_secret)])
def user_backup_counts(target_uid: str, uid: str = Depends(current_uid)):
    """(admin) Nombre de sauvegardes par VM d'un tenant (live, lu sur le storage backup)."""
    try:
        vmids = store.read(lambda s: ops.user_vmids(s, uid, target_uid))
    except ops.OpError as e:
        raise HTTPException(status_code=403, detail=str(e))
    return {str(v): len(pve.list_backups(v)) for v in vmids}


class RoleIn(BaseModel):
    admin: bool


@app.post("/users/{target_uid}/role", dependencies=[Depends(require_secret)])
def set_user_role(target_uid: str, body: RoleIn, uid: str = Depends(current_uid)):
    """Admin : bascule un compte admin <-> user (le role est stocké dans app-data)."""
    try:
        r = store.mutate(lambda s: ops.set_user_role(s, uid, target_uid, body.admin),
                         "webui: compte")
    except ops.OpError as e:
        raise HTTPException(status_code=400, detail=str(e))
    store.audit(uid, "role.set", target=target_uid, detail="admin" if body.admin else "user")
    return r


# --- Limites & quotas (admin) -----------------------------------------------
def _limits_detail(lim):
    """Résumé compact des limites pour l'audit (— = hérité/absent)."""
    def g(f):
        return str((lim.get("quota") or {}).get(f, "—"))
    keep = (lim.get("backups") or {}).get("keep", "—")
    return f"quota {g('cpu')}c/{g('ram')}M/{g('disk')}G · {keep} sauvegardes"


class LimitsIn(BaseModel):
    quota: dict = {}
    backups: dict = {}


@app.get("/limits", dependencies=[Depends(require_secret)])
def get_limits(uid: str = Depends(current_uid)):
    """Vue admin des limites : défauts globaux + effectifs + override/conso par utilisateur."""
    try:
        return store.read(lambda s: ops.limits_overview(s, uid, VM_CONFIG))
    except ops.OpError as e:
        raise HTTPException(status_code=403, detail=str(e))


@app.put("/limits/global", dependencies=[Depends(require_secret)])
def set_global_limits(body: LimitsIn, uid: str = Depends(current_uid)):
    """Admin : fixe les limites globales par défaut (tous champs requis ; None = illimité)."""
    try:
        lim = store.mutate(
            lambda s: ops.set_global_limits(s, uid, {"quota": body.quota, "backups": body.backups}),
            "webui: limites")
    except ops.OpError as e:
        raise HTTPException(status_code=400, detail=str(e))
    store.audit(uid, "limits.global", detail=_limits_detail(lim))
    return lim


@app.put("/limits/user/{target_uid}", dependencies=[Depends(require_secret)])
def set_user_limits(target_uid: str, body: LimitsIn, uid: str = Depends(current_uid)):
    """Admin : override des limites d'un tenant (champs partiels ; vide = hérite, None = illimité)."""
    try:
        r = store.mutate(
            lambda s: ops.set_user_limits(s, uid, target_uid, {"quota": body.quota, "backups": body.backups}),
            "webui: limites")
    except ops.OpError as e:
        raise HTTPException(status_code=400, detail=str(e))
    store.audit(uid, "limits.user", target=target_uid, detail=_limits_detail(r.get("limits", {})))
    return r
