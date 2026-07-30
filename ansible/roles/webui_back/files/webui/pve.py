"""Client minimal de l'API Proxmox pour les actions de PUISSANCE des VM (le « broker »
impératif de la WebUI). Le back tient un token Proxmox DÉDIÉ et BORNÉ (rôle WebuiPower =
VM.PowerMgmt + VM.Audit, scopé au pool tenant de l'env) : il ne peut QU'allumer/éteindre/
redémarrer, jamais créer/détruire/reconfigurer (≠ token du runner). L'effet est IMMÉDIAT,
contrairement au reconcile déclaratif. main.py appelle ça AVANT d'écrire l'état désiré
(`started`) dans tenants.yml — « tout par le broker, on déclare après ».

Stdlib seul (urllib) : pas de dépendance supplémentaire sur le back. L'API PVE
renvoie un UPID (tâche asynchrone) immédiatement, l'appel ne bloque donc pas.
"""
import json
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request

PVE_ENDPOINT = os.environ.get("WEBUI_PVE_ENDPOINT", "")   # https://<host>:8006/
PVE_TOKEN = os.environ.get("WEBUI_PVE_TOKEN", "")         # user@realm!tokenid=secret (puissance)
PVE_NODE = os.environ.get("WEBUI_PVE_NODE", "pve")
# Token DÉDIÉ aux sauvegardes (rôle WebuiBackup borné : VM.Backup + Datastore.AllocateSpace,
# scopé pool tenant de l'env + storages). Séparé du token de puissance -> chaque capacité minimale.
PVE_BACKUP_TOKEN = os.environ.get("WEBUI_PVE_BACKUP_TOKEN", "")
PVE_BACKUP_STORAGE = os.environ.get("WEBUI_PVE_BACKUP_STORAGE", "")  # datastore dir des dumps
# Token DÉDIÉ à la console noVNC (rôle WebuiConsole borné : VM.Console + VM.Audit, scopé pool
# tenants). Sépare la capacité « voir l'écran/clavier » de la puissance et de la sauvegarde.
PVE_CONSOLE_TOKEN = os.environ.get("WEBUI_PVE_CONSOLE_TOKEN", "")

# Action UI -> endpoint Proxmox /status/<x>. shutdown/reboot = ACPI (propre),
# stop = coupure dure. start = démarrage.
_ENDPOINT = {"start": "start", "shutdown": "shutdown", "stop": "stop", "reboot": "reboot"}

# PVE homelab : certificat auto-signé (provider en proxmox_insecure=true). On ne
# vérifie donc pas le cert (réseau interne infra, token en en-tête).
_CTX = ssl.create_default_context()
_CTX.check_hostname = False
_CTX.verify_mode = ssl.CERT_NONE


class PveError(Exception):
    """Échec d'une action de puissance côté Proxmox (config absente, HTTP, réseau)."""


def _api(method, path, data=None, token=None, timeout=15):
    """Appel API PVE (JSON). data = bytes de formulaire (ou None). token = token à
    présenter (défaut : le token de puissance). timeout = borne (s). Lève PveError."""
    tok = token or PVE_TOKEN
    if not PVE_ENDPOINT or not tok:
        raise PveError("API Proxmox non configurée (token absent)")
    url = f"{PVE_ENDPOINT.rstrip('/')}/api2/json{path}"
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Authorization": f"PVEAPIToken={tok}"})
    try:
        with urllib.request.urlopen(req, context=_CTX, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:200]
        raise PveError(f"Proxmox a refusé l'action (HTTP {e.code}) : {body}")
    except Exception as e:  # noqa: BLE001
        raise PveError(f"Proxmox injoignable : {e}")


def power(vmid, action):
    """PERSISTE l'intention de démarrage au boot de l'hôte via le flag « onboot » (start->1,
    shutdown/stop->0 ; reboot inchangé), PUIS POST /nodes/<node>/qemu/<vmid>/status/<action>.
    Sans onboot, une VM arrêtée se rallumerait à un reboot de l'hôte.

    L'onboot est écrit AVANT l'action : à cet instant la VM est encore hors-verrou et
    l'écriture de config est immédiate. La faire APRÈS un shutdown/stop entrait en contention
    avec le verrou de la tâche d'extinction -> l'appel bloquait plusieurs secondes (surtout à
    l'arrêt). Best-effort + timeout court : l'action de puissance prime (sinon PveError)."""
    if action not in _ENDPOINT:
        raise PveError(f"action inconnue : {action}")
    if action in ("start", "shutdown", "stop"):
        try:
            _api("POST", f"/nodes/{PVE_NODE}/qemu/{int(vmid)}/config",
                 data=urllib.parse.urlencode({"onboot": 1 if action == "start" else 0}).encode(),
                 timeout=6)
        except PveError:
            pass  # best-effort : l'action de puissance ci-dessous prime
    return _api("POST", f"/nodes/{PVE_NODE}/qemu/{int(vmid)}/status/{_ENDPOINT[action]}",
                data=b"")


def statuses(vmids):
    """Statut LIVE des VM (vmid -> 'running'/'stopped'). D'abord /cluster/resources (1 appel,
    filtré aux vmids du tenant) ; pour tout vmid ABSENT du résultat (cache d'agrégat en
    retard, ou pic de charge pendant une sauvegarde), on interroge le statut PAR VM
    (/qemu/<vmid>/status/current) -> évite un faux « provisioning » transitoire qui masquait
    le bouton Démarrer. BEST-EFFORT ; une VM toujours absente = pas encore créée."""
    want = {int(v) for v in vmids}
    if not want or not PVE_ENDPOINT or not PVE_TOKEN:
        return {}
    out = {}
    try:
        data = _api("GET", "/cluster/resources?type=vm", token=PVE_TOKEN)
        for it in data.get("data", []):
            vid = it.get("vmid")
            if vid in want:
                out[vid] = it.get("status", "unknown")
    except PveError:
        pass
    for vid in want - set(out):     # repli par VM sur les manquantes (statut autoritatif)
        try:
            r = _api("GET", f"/nodes/{PVE_NODE}/qemu/{int(vid)}/status/current", token=PVE_TOKEN)
            st = (r.get("data") or {}).get("status")
            if st:
                out[vid] = st
        except PveError:
            pass
    return out


# --- Sauvegardes (vzdump) : état LIVE, jamais persisté dans tenants.yml -------
# Le back n'écrit AUCUNE spec de backup : il pilote vzdump/qmrestore en IMPÉRATIF via le
# token borné WebuiBackup et RELIT la liste depuis le storage (comme le statut de puissance).
def backups_configured():
    """Le token de sauvegarde ET le storage cible sont-ils présents ?"""
    return bool(PVE_ENDPOINT and PVE_BACKUP_TOKEN and PVE_BACKUP_STORAGE)


def list_backups(vmid):
    """Archives d'une VM (lues sur le storage backup), plus récente d'abord :
    [{volid, size, ctime}]. BEST-EFFORT : [] si non configuré/injoignable."""
    if not backups_configured():
        return []
    path = (f"/nodes/{PVE_NODE}/storage/{PVE_BACKUP_STORAGE}/content"
            f"?content=backup&vmid={int(vmid)}")
    try:
        data = _api("GET", path, token=PVE_BACKUP_TOKEN)
    except PveError:
        return []
    out = [{"volid": it.get("volid"), "size": it.get("size", 0), "ctime": it.get("ctime", 0)}
           for it in data.get("data", []) if it.get("volid")]
    out.sort(key=lambda b: b["ctime"], reverse=True)
    return out


def backup_activity(vmid):
    """Activité de sauvegarde EN COURS pour ce vmid : 'backup' (vzdump), 'restore'
    (qmrestore) ou None. source=active -> SEULES les tâches en cours (l'API renvoie sinon
    l'archive des tâches TERMINÉES par défaut). Best-effort ; le token ne voit que SES
    propres tâches (pas besoin de Sys.Audit)."""
    if not backups_configured():
        return None
    try:
        data = _api("GET", f"/nodes/{PVE_NODE}/tasks?source=active&limit=100", token=PVE_BACKUP_TOKEN)
    except PveError:
        return None
    sv = str(int(vmid))
    for t in data.get("data", []):
        if str(t.get("id", "")) != sv:
            continue
        if t.get("type") == "vzdump":
            return "backup"
        if t.get("type") == "qmrestore":
            return "restore"
    return None


def create_backup(vmid, keep):
    """Lance une sauvegarde vzdump (mode snapshot, zstd) et purge à keep-last=N (atomique,
    APRÈS succès, côté PVE). Asynchrone : renvoie l'UPID immédiatement."""
    if not backups_configured():
        raise PveError("sauvegardes non configurées (token/storage absent)")
    data = urllib.parse.urlencode({
        "vmid": int(vmid), "storage": PVE_BACKUP_STORAGE,
        "mode": "snapshot", "compress": "zstd",
        "remove": 1, "prune-backups": f"keep-last={int(keep)}",
        # Pas de mail « sauvegarde réussie » à chaque job (bruit) : on ne notifie que les
        # échecs. En PVE 8 le nouveau système de notifications IGNORE mailnotification ->
        # on force le mode legacy-sendmail POUR CE job (API) pour que failure soit honoré.
        # Scopé au job : n'affecte pas la config de notification globale du PVE.
        "notification-mode": "legacy-sendmail",
        "mailnotification": "failure",
    }).encode()
    return _api("POST", f"/nodes/{PVE_NODE}/vzdump", data=data, token=PVE_BACKUP_TOKEN)


def restore_backup(vmid, volid):
    """Restaure une archive SUR la VM existante (même vmid, force=1). La VM doit être
    ARRÊTÉE (qmrestore refuse une VM en marche). Asynchrone : renvoie l'UPID."""
    if not backups_configured():
        raise PveError("sauvegardes non configurées")
    data = urllib.parse.urlencode({"vmid": int(vmid), "archive": volid, "force": 1}).encode()
    return _api("POST", f"/nodes/{PVE_NODE}/qemu", data=data, token=PVE_BACKUP_TOKEN)


def delete_backup(volid):
    """Supprime une archive de sauvegarde (par volid complet)."""
    if not backups_configured():
        raise PveError("sauvegardes non configurées")
    vol = urllib.parse.quote(volid, safe="")   # volid = "storage:backup/vzdump-..." -> encodé
    return _api("DELETE", f"/nodes/{PVE_NODE}/storage/{PVE_BACKUP_STORAGE}/content/{vol}",
                token=PVE_BACKUP_TOKEN)


def delete_all_backups(vmid):
    """Supprime TOUTES les archives d'un vmid (à la destruction de la VM : les dumps ne sont
    pas gérés par tofu -> resteraient orphelins sur le storage). Best-effort ; renvoie le
    nombre supprimé."""
    n = 0
    for b in list_backups(vmid):
        try:
            delete_backup(b["volid"])
            n += 1
        except PveError:
            pass
    return n


# --- Console noVNC (VNC over WebSocket) : état LIVE, jamais persisté --------
# Le back mint un ticket vncproxy (token borné WebuiConsole) puis RELAIE le WebSocket
# vncwebsocket vers PVE en injectant ce token. Le token ne quitte JAMAIS le back : le front
# ne fait que tunneler les octets. La VM doit être ALLUMÉE (le VNC de qemu n'existe que si
# le process tourne -> exactement le cas « bloqué dans GRUB » : la VM boote, donc tourne).
def console_configured():
    """Le token de console est-il présent ?"""
    return bool(PVE_ENDPOINT and PVE_CONSOLE_TOKEN)


def console_ticket(vmid):
    """POST vncproxy (websocket=1) -> {port, ticket, password}. `ticket` = paramètre d'URL du
    vncwebsocket (autorise le pont vers le port VNC) ; `password` = mot de passe RFB que noVNC
    présente au VNC de qemu (auth de bout en bout, tunnelée par le relais). Lève PveError."""
    if not console_configured():
        raise PveError("console non configurée (token absent)")
    data = urllib.parse.urlencode({"websocket": 1}).encode()
    r = _api("POST", f"/nodes/{PVE_NODE}/qemu/{int(vmid)}/vncproxy", data=data, token=PVE_CONSOLE_TOKEN)
    d = r.get("data") or {}
    if not d.get("port") or not d.get("ticket"):
        raise PveError("réponse vncproxy incomplète")
    return {"port": str(d["port"]), "ticket": d["ticket"], "password": d.get("password", d["ticket"])}


def console_ws_target(vmid, port, ticket):
    """URL wss + en-tête d'auth pour composer le vncwebsocket de PVE (côté back uniquement).
    Le token WebuiConsole est injecté ICI : il ne transite jamais par le front."""
    base = PVE_ENDPOINT.rstrip("/").replace("https://", "wss://", 1).replace("http://", "ws://", 1)
    q = urllib.parse.urlencode({"port": port, "vncticket": ticket})
    url = f"{base}/api2/json/nodes/{PVE_NODE}/qemu/{int(vmid)}/vncwebsocket?{q}"
    return url, {"Authorization": f"PVEAPIToken={PVE_CONSOLE_TOKEN}"}
