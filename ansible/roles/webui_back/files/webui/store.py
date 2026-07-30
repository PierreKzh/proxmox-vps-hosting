"""Persistance de la WebUI (back). Vérité au repos = tenants.yml (clair) + app-data.yml
(chiffré SOPS) dans le clone git local.

PERFORMANCE : le back est le SEUL à écrire users/tenants, donc lectures ET écritures
touchent les fichiers du clone LOCAL (pas de round-trip réseau) -> instantané. Le push
vers GitHub se fait en ARRIÈRE-PLAN (worker, hors du chemin des requêtes) : une écriture
rend la main dès les fichiers écrits ; le worker committe + pousse en différé (avec
rebase+retry sur conflit avec le runner). Conçu pour 1 process (uvicorn 1 worker).

Verrou = threading (in-process), pas fcntl : un seul process touche le clone au runtime.
"""
import copy
import datetime
import os
import subprocess
import threading
import time

import yaml

DATA_DIR = os.environ.get("WEBUI_DATA_DIR", "/opt/webui/data")
AGE_KEY_FILE = os.environ.get("WEBUI_AGE_KEY", "/opt/webui/age.key")
AGE_PUBKEY = os.environ.get("WEBUI_AGE_PUBKEY", "")
SSH_KEY = os.environ.get("WEBUI_SSH_KEY", "/opt/webui/deploy.key")
BRANCH = os.environ.get("WEBUI_BRANCH", "main")

TENANTS_FILE = os.path.join(DATA_DIR, "tenants.yml")
APPDATA_FILE = os.path.join(DATA_DIR, "app-data.yml")
AUDIT_FILE = os.path.join(DATA_DIR, "audit-log.yml")
SOPS_CONFIG = os.path.join(DATA_DIR, ".sops.yaml")

AUDIT_MAX = int(os.environ.get("WEBUI_AUDIT_MAX", "2000"))           # cap -> journal léger
AUDIT_INTERVAL = int(os.environ.get("WEBUI_AUDIT_INTERVAL", "300"))  # flush/push périodique (s)


class StoreError(Exception):
    pass


# --- git --------------------------------------------------------------------
def _git(*args, check=True):
    env = dict(os.environ)
    if os.path.exists(SSH_KEY):  # remote SSH (deploy key) ; absent en test local (remote fichier)
        env["GIT_SSH_COMMAND"] = (f"ssh -i {SSH_KEY} -o IdentitiesOnly=yes "
                                  "-o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=/dev/null")
    r = subprocess.run(["git", "-C", DATA_DIR, *args], env=env, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise StoreError(f"git {' '.join(args)} : {r.stderr.strip()}")
    return r


def _sync():
    """Aligne le clone sur origin (au boot uniquement)."""
    _git("fetch", "origin", BRANCH)
    _git("reset", "--hard", f"origin/{BRANCH}")


# --- SOPS (app-data.yml) ----------------------------------------------------
def _ensure_sops_config():
    if not AGE_PUBKEY:
        raise StoreError("WEBUI_AGE_PUBKEY manquant (clé publique age du back)")
    want = ("creation_rules:\n"
            "  - path_regex: app-data\\.yml$\n"
            f"    age: \"{AGE_PUBKEY}\"\n"
            "  - path_regex: audit-log\\.yml$\n"
            f"    age: \"{AGE_PUBKEY}\"\n")
    if not os.path.exists(SOPS_CONFIG) or open(SOPS_CONFIG).read() != want:
        with open(SOPS_CONFIG, "w") as f:
            f.write(want)


def _sops_decrypt(path):
    env = dict(os.environ, SOPS_AGE_KEY_FILE=AGE_KEY_FILE)
    r = subprocess.run(["sops", "-d", "--input-type", "yaml", "--output-type", "yaml",
                        os.path.basename(path)], cwd=DATA_DIR, env=env,
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise StoreError(f"sops -d {path} : {r.stderr.strip()}")
    return yaml.safe_load(r.stdout) or {}


def _sops_encrypt(data, path):
    _ensure_sops_config()
    plain = yaml.safe_dump(data, default_flow_style=False, sort_keys=True, allow_unicode=True)
    with open(path, "w") as f:
        f.write(plain)
    r = subprocess.run(["sops", "-e", "-i", os.path.basename(path)], cwd=DATA_DIR,
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise StoreError(f"sops -e {path} : {r.stderr.strip()}")


# --- état (fichiers locaux) -------------------------------------------------
def _empty_app():
    return {"users": {}, "invite_tokens": []}


def _load():
    """Lit l'état {tenants, app} depuis le clone LOCAL (sans réseau)."""
    tenants = {}
    if os.path.exists(TENANTS_FILE):
        tenants = (yaml.safe_load(open(TENANTS_FILE)) or {}).get("tenants", {}) or {}
    app = _sops_decrypt(APPDATA_FILE) if os.path.exists(APPDATA_FILE) else _empty_app()
    return {"tenants": tenants, "app": app}


def _write_files(state, before=None):
    """Écrit UNIQUEMENT les fichiers dont la partie a changé (si `before` fourni). Crucial :
    ne PAS re-chiffrer app-data.yml quand seul `tenants` a bougé (ex. ajout d'un forward).
    SOPS produit un ciphertext DIFFÉRENT à chaque chiffrement (nonce) -> re-chiffrer à vide
    ferait apparaître app-data.yml « modifié » et le pousserait sur GitHub pour rien.
    before=None (rotation de clé, etc.) -> réécrit tout."""
    if before is None or state["tenants"] != before["tenants"]:
        with open(TENANTS_FILE, "w") as f:
            yaml.safe_dump({"tenants": state["tenants"]}, f,
                           default_flow_style=False, sort_keys=True, allow_unicode=True)
    if before is None or state["app"] != before["app"]:
        _sops_encrypt(state["app"], APPDATA_FILE)


# --- git : commit (rapide) / push (réseau) ----------------------------------
def _commit(message):
    """git add+commit local. Renvoie True si un commit a été créé."""
    files = [f for f in ("tenants.yml", "app-data.yml", ".sops.yaml", "audit-log.yml")
             if os.path.exists(os.path.join(DATA_DIR, f))]
    _git("add", *files)
    if _git("diff", "--cached", "--quiet", check=False).returncode == 0:
        return False
    _git("-c", "user.name=webui", "-c", "user.email=webui@localhost", "commit", "-q", "-m", message)
    return True


_IDENT = ("-c", "user.name=webui", "-c", "user.email=webui@localhost")  # le user webui n'a pas de ~/.gitconfig


def _push():
    """Pousse les commits en attente (no-op si rien). Rebase+retry si le runner a poussé
    entre-temps — AVEC l'identité git (le rebase re-commite, sinon il échoue).
    `HEAD:BRANCH` (pas `BRANCH`) : pousse le HEAD courant vers la branche distante quel
    que soit le NOM de la branche locale (le clone initial peut être sur 'main')."""
    if _git("push", "origin", f"HEAD:{BRANCH}", check=False).returncode != 0:
        _git("fetch", "origin", BRANCH)
        if _git(*_IDENT, "rebase", f"origin/{BRANCH}", check=False).returncode != 0:
            _git("rebase", "--abort", check=False)
            raise StoreError("push impossible (conflit non résolu)")
        _git("push", "origin", f"HEAD:{BRANCH}")


# --- verrou + worker de push en arrière-plan --------------------------------
_lock = threading.RLock()          # sérialise lecture/écriture des fichiers + commit local
_hydrated = False
_push_event = threading.Event()    # demande au worker de committer+pousser
_pushing = threading.Event()       # le worker est en train de persister
_last_message = "webui: maj"


def _hydrate():
    global _hydrated
    if not _hydrated:
        # rebase (pas reset --hard) pour PRÉSERVER d'éventuels commits locaux non poussés
        # (ex. crash avant push) ; reset en dernier recours seulement.
        _git("fetch", "origin", BRANCH)
        if _git(*_IDENT, "rebase", f"origin/{BRANCH}", check=False).returncode != 0:
            _git("rebase", "--abort", check=False)
            _git("reset", "--hard", f"origin/{BRANCH}")
        _hydrated = True
        _push_event.set()            # pousse les commits locaux éventuellement préservés


def _worker():
    while True:
        _push_event.wait()
        _push_event.clear()
        _pushing.set()
        try:
            _flush_audit()           # l'audit en attente embarque dans le même commit/push
            with _lock:
                _commit(_last_message)
            _push()                  # TOUJOURS (no-op si rien) -> re-tente un push raté précédent
        except Exception:            # noqa: BLE001 — on retente, jamais fatal pour le service
            time.sleep(3)
            _push_event.set()
        finally:
            _pushing.clear()


threading.Thread(target=_worker, daemon=True, name="webui-pusher").start()


# --- journal d'audit (fichier SÉPARÉ chiffré, flush/push périodique) ---------
# Choix (cf. demande) : PAS dans app-data (séparation + app-data reste léger). Fichier
# dédié audit-log.yml, chiffré SOPS/age avec les MÊMES clés que app-data -> le RUNNER
# (qui clone le repo) ne peut pas le lire. Les événements s'accumulent en mémoire puis
# sont fusionnés dans le fichier soit au prochain push d'une mutation (gratuit), soit
# par un worker périodique (ex. connexion sans mutation) -> léger, aucun churn par action.
_audit_buf = []   # événements en attente (protégés par _lock)


def _now_iso():
    # Heure LOCALE du service (fuseau posé par l'unité systemd : Environment=TZ). astimezone()
    # rend un datetime « aware » avec le décalage explicite (ex. +02:00) -> ISO 8601 non ambigu,
    # lisible dans le fuseau de l'exploitant plutôt qu'en UTC.
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _flush_audit():
    """Fusionne le buffer dans audit-log.yml (chiffré, cap AUDIT_MAX). True si réécrit.
    NE déclenche PAS le push : l'appelant décide (worker de mutation, ou timer)."""
    with _lock:
        if not _audit_buf:
            return False
        events = (_sops_decrypt(AUDIT_FILE).get("events") if os.path.exists(AUDIT_FILE) else []) or []
        events.extend(_audit_buf)
        _audit_buf.clear()
        _sops_encrypt({"events": events[-AUDIT_MAX:]}, AUDIT_FILE)
    return True


def _audit_worker():
    """Flush périodique : couvre les événements SANS mutation associée (ex. connexions)."""
    global _last_message
    while True:
        time.sleep(AUDIT_INTERVAL)
        try:
            if _flush_audit():
                _last_message = "webui: audit"
                _push_event.set()
        except Exception:   # noqa: BLE001
            pass


threading.Thread(target=_audit_worker, daemon=True, name="webui-audit").start()


# --- API publique -----------------------------------------------------------
def read(fn):
    """Lecture (clone local, instantané)."""
    with _lock:
        _hydrate()
        return fn(_load())


def mutate(fn, message="webui: maj", sync_persist=False):
    """Écrit : fn(state) muté -> fichiers locaux -> push EN ARRIÈRE-PLAN (rend la main vite).
    Si fn lève, rien n'est écrit (rollback automatique : les fichiers ne changent pas).
    sync_persist=True : committe+pousse en synchrone (tests / cohérence explicite)."""
    global _last_message
    with _lock:
        _hydrate()
        state = _load()
        before = copy.deepcopy(state)
        result = fn(state)           # peut lever (OpError) -> on n'écrit pas
        if state != before:          # rien écrit si l'état n'a pas changé ; et `before` passé
            _write_files(state, before)  # -> n'écrit QUE la partie modifiée (tenants et/ou app)
            if sync_persist:         # pour ne pas re-chiffrer/pousser app-data.yml pour rien
                _commit(message)
                _push()
            else:
                _last_message = message
                _push_event.set()
    return result


def audit(actor, action, target="", result="ok", detail="", email=""):
    """Enregistre un événement d'audit (buffer mémoire ; persisté chiffré au prochain
    push d'une mutation ou par le worker périodique). Léger : aucune I/O ni push ici."""
    with _lock:
        _audit_buf.append({
            "ts": _now_iso(), "actor": actor or "?", "email": email,
            "action": action, "target": target, "result": result, "detail": detail,
        })


def read_audit(limit=300):
    """Derniers événements (plus récents d'abord) : fichier déchiffré + buffer non flushé.
    Enrichit chaque ligne avec l'email de l'acteur (résolu depuis app-data)."""
    with _lock:
        events = (_sops_decrypt(AUDIT_FILE).get("events") if os.path.exists(AUDIT_FILE) else []) or []
        events = events + list(_audit_buf)
        users = _sops_decrypt(APPDATA_FILE).get("users", {}) if os.path.exists(APPDATA_FILE) else {}
    out = []
    for e in reversed(events[-limit:]):
        em = e.get("email") or (users.get(e.get("actor")) or {}).get("email", "")
        out.append({**e, "email": em})
    return out


def flush(timeout=60):
    """Attend que le worker ait poussé tout en attente (tests / arrêt propre)."""
    deadline = time.time() + timeout
    while _push_event.is_set() or _pushing.is_set():
        if time.time() > deadline:
            raise StoreError("flush: timeout")
        time.sleep(0.05)
