"""Opérations métier de la WebUI (back). Fonctions PURES sur l'état {tenants, app} :
elles le mutent en place et sont appelées DANS store.mutate (donc sous flock + persistées).
La séparation alloc (calcul) / ops (métier) / store (I/O) garde chaque couche testable seule.

Modèle de compte : chaque utilisateur = un tenant (clé tNN), identifié par son email
(unique). L'admin est un utilisateur comme les autres avec role=admin (déterminé par
l'email admin configuré ; il ne lui faut pas d'invite_token).
"""
import base64
import datetime
import hashlib
import os
import re
import secrets
import struct

import alloc

# Admin PAR DÉFAUT : cet email est TOUJOURS admin à la connexion (sans invite ni seed
# manuel) -> bootstrap garanti dès le 1er login. Codé en dur (surchargeable par l'env
# WEBUI_ADMIN_EMAIL). Le role des AUTRES comptes reste géré dans app-data.
ADMIN_EMAIL = (os.environ.get("WEBUI_ADMIN_EMAIL") or "admin@example.com").strip().lower()

# Types de clés SSH publiques acceptés (Proxmox VALIDE la clé au cloud-init : une clé
# malformée fait échouer le clone avec « SSH public key validation error »).
_SSH_KEY_TYPES = {
    "ssh-ed25519", "ssh-rsa", "ssh-dss",
    "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
    "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com",
}


def _valid_ssh_pubkey(pubkey):
    """Valide une clé SSH publique : type connu + blob base64 bien formé (champs
    longueur-préfixés entièrement consommés, 1er champ = le type). Rejette une clé
    bidon (faux base64) qui ferait planter le clone Proxmox."""
    parts = pubkey.split()
    if len(parts) < 2 or parts[0] not in _SSH_KEY_TYPES:
        return False
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except Exception:  # noqa: BLE001
        return False
    i, fields = 0, []
    while i + 4 <= len(blob):
        (n,) = struct.unpack(">I", blob[i:i + 4])
        i += 4
        if i + n > len(blob):
            return False
        fields.append(blob[i:i + n])
        i += n
    return i == len(blob) and bool(fields) and fields[0] == parts[0].encode()


class OpError(Exception):
    """Erreur métier (invite invalide, droit manquant, introuvable...)."""


def _today():
    return datetime.date.today()


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _find_by_email(users, email):
    for uid, u in users.items():
        if u.get("email") == email and not u.get("deleted_at"):
            return uid, u
    return None, None


# --- Budget de ressources & rétention (par tenant) --------------------------
# Deux réglages : un budget cumulé cpu/ram/disk (le nombre de VM est libre, borné par le
# budget + le bloc de 100 vmid) ET la rétention de sauvegardes (nb d'archives conservées
# par VM). Trois couches : baseline (env WEBUI_VM_CONFIG) <- override GLOBAL (app["limits"],
# admin) <- override PAR TENANT (users[tid]["limits"], admin). Champ absent = hérite.
# Back = seul writer. La rétention est appliquée par vzdump (prune-backups keep-last).
_LIMIT_FIELDS = {"quota": ("cpu", "ram", "disk"), "backups": ("keep",)}


def _merge_limits(baseline, glob, over):
    """Fusionne les couches -> {quota, backups} avec, par champ, un int (limite) ou None (illimité)."""
    eff = {}
    for grp, fields in _LIMIT_FIELDS.items():
        eff[grp] = {}
        for f in fields:
            v = baseline[grp][f]
            if isinstance(glob, dict) and isinstance(glob.get(grp), dict) and f in glob[grp]:
                v = glob[grp][f]
            if isinstance(over, dict) and isinstance(over.get(grp), dict) and f in over[grp]:
                v = over[grp][f]
            eff[grp][f] = v
    return eff


def effective_limits(state, uid, baseline):
    """Limites EFFECTIVES d'un tenant : {quota: {cpu, ram, disk}, backups: {keep}} (int/champ)."""
    u = state["app"]["users"].get(uid, {})
    return _merge_limits(baseline, state["app"].get("limits", {}), u.get("limits", {}))


def retention_of(state, uid, baseline):
    """Rétention EFFECTIVE d'un tenant (nb de sauvegardes conservées par VM)."""
    return effective_limits(state, uid, baseline)["backups"]["keep"]


def backup_targets(state, baseline, weekday, hour):
    """VM à sauvegarder MAINTENANT (balayage horaire) : celles dont le planning HEBDOMADAIRE
    (jour de semaine 0=lundi..6=dimanche + heure 0-23, stocké par VM dans app-data) tombe sur
    (weekday, hour). [{uid, name, vmid, keep}]. Par défaut aucune VM n'a de planning (opt-in)."""
    out = []
    for uid, u in state["app"]["users"].items():
        if u.get("deleted_at") or not u.get("tenant"):
            continue
        sched = u.get("vm_backups") or {}
        if not sched:
            continue
        t = state["tenants"].get(u["tenant"], {})
        keep = effective_limits(state, uid, baseline)["backups"]["keep"]
        by_id = {str(v["vmid"]): v for v in t.get("vms", [])}
        for vmid, s in sched.items():
            v = by_id.get(str(vmid))
            if v and int(s.get("day", -1)) == weekday and int(s.get("hour", -1)) == hour:
                out.append({"uid": uid, "name": v["name"], "vmid": v["vmid"], "keep": keep})
    return out


def set_vm_backup(state, uid, name, enabled, day=0, hour=3):
    """Planifie (ou retire) la sauvegarde AUTO hebdomadaire d'UNE VM du tenant. enabled=False
    -> retire le planning (défaut : pas de sauvegarde auto). day 0=lundi..6=dimanche, hour 0-23.
    Stocké dans app-data (u['vm_backups'][vmid])."""
    t = _tenant_of(state, uid)
    vm = next((v for v in t["vms"] if v["name"] == name), None)
    if not vm:
        raise OpError("VM introuvable")
    u = state["app"]["users"][uid]
    sched = u.setdefault("vm_backups", {})
    key = str(vm["vmid"])
    if not enabled:
        sched.pop(key, None)
        if not sched:
            u.pop("vm_backups", None)
        return {"enabled": False}
    try:
        day, hour = int(day), int(hour)
    except (TypeError, ValueError):
        raise OpError("planning invalide")
    if not (0 <= day <= 6) or not (0 <= hour <= 23):
        raise OpError("planning invalide (jour 0-6, heure 0-23)")
    sched[key] = {"day": day, "hour": hour}
    return {"enabled": True, "day": day, "hour": hour}


# --- Facturation du quota : déclaré vs engagé ------------------------------
# cpu/ram ne changent qu'au REBOOT (pas de hotplug). Une BAISSE laisse donc la VM tourner
# à l'ancienne taille sur l'hôte jusqu'au redémarrage : si on décomptait tout de suite la
# valeur déclarée (plus basse), le tenant libérerait du budget sans rien libérer côté hôte
# -> il pourrait cumuler plus de ressources RÉELLES que son quota. On mémorise donc un
# « plancher » (taille encore engagée) par vmid dans app-data (back-only, hors tenants.yml
# -> pas d'impact tofu) et on facture max(déclaré, engagé). Le plancher est levé au
# reboot/start (apply_pending_size), moment où Proxmox applique la config en attente.
def _runsize(state, uid, vmid):
    """Plancher de facturation cpu/ram d'une VM : taille encore ENGAGÉE sur l'hôte tant que la
    VM n'a pas rebooté (baisse cpu/ram en attente). {} si rien en attente."""
    u = state["app"]["users"].get(uid) or {}
    return (u.get("vm_runsize") or {}).get(str(vmid), {})


def apply_pending_size(state, uid, vmid):
    """Le REBOOT/START applique la config en attente sur l'hôte : la VM tourne désormais à sa
    taille DÉCLARÉE -> on lève le plancher de facturation cpu/ram mémorisé pour ce vmid."""
    u = state["app"]["users"].get(uid) or {}
    rs = u.get("vm_runsize")
    if rs and str(vmid) in rs:
        rs.pop(str(vmid), None)
        if not rs:
            u.pop("vm_runsize", None)


def _usage(state, uid):
    """Conso FACTURÉE d'un tenant (nb VM + Σ cpu/ram/disk) : pour cpu/ram, MAX entre le
    déclaré et l'engagé (une baisse non suivie de reboot reste décomptée). disk = déclaré
    (hausse seule, appliquée en ligne)."""
    u = state["app"]["users"].get(uid) or {}
    t = state["tenants"].get(u.get("tenant"), {}) if u.get("tenant") else {}
    vms = t.get("vms", [])
    run = u.get("vm_runsize") or {}
    cpu = ram = disk = 0
    for v in vms:
        r = run.get(str(v["vmid"]), {})
        cpu += max(v["cpu"], r.get("cpu", 0))
        ram += max(v["ram"], r.get("ram", 0))
        disk += v["disk"]
    return {"vms": len(vms), "cpu": cpu, "ram": ram, "disk": disk}


def _sanitize_limits(raw, partial):
    """Valide/normalise un dict {quota, backups}. Valeur None = illimité, sinon int >= 1.
    partial=True (override tenant) : un champ absent = hérite (non stocké).
    partial=False (défauts globaux) : tous les champs sont requis."""
    if not isinstance(raw, dict):
        raise OpError("limites invalides")
    out = {}
    for grp, fields in _LIMIT_FIELDS.items():
        src = raw.get(grp) or {}
        if not isinstance(src, dict):
            raise OpError("limites invalides")
        grp_out = {}
        for f in fields:
            if f not in src:
                if not partial:
                    raise OpError(f"limite {grp}.{f} requise")
                continue                       # hérite (override partiel)
            if src[f] is None:
                grp_out[f] = None              # illimité explicite
                continue
            try:
                iv = int(src[f])
            except (TypeError, ValueError):
                raise OpError(f"limite {grp}.{f} invalide")
            if iv < 1:
                raise OpError(f"limite {grp}.{f} doit être ≥ 1 (ou illimitée)")
            grp_out[f] = iv
        if grp_out:
            out[grp] = grp_out
    return out


def login_or_signup(state, email, token=None):
    """Connexion / inscription OAuth. L'ADMIN PAR DÉFAUT (ADMIN_EMAIL, codé) devient/reste
    admin à la connexion, SANS invite (bootstrap garanti). Email connu -> renvoie le compte
    (role STOCKÉ). Email inconnu -> exige un invite_token valide, crée le compte (role=user)
    + alloue un tenant. Le role des AUTRES comptes vit dans app-data (onglet Utilisateurs)."""
    users = state["app"]["users"]

    # Admin par défaut (codé) : garanti admin à chaque connexion, sans invite.
    if ADMIN_EMAIL and (email or "").strip().lower() == ADMIN_EMAIL:
        seed_admin(state, ADMIN_EMAIL)          # crée si absent (role=admin) ou garantit le role
        return _find_by_email(users, ADMIN_EMAIL)

    uid, u = _find_by_email(users, email)
    if u:
        return uid, u

    _consume_invite(state, token)  # tout nouveau compte exige une invite (lève si invalide)
    try:
        tid, fields = alloc.allocate_tenant(state["tenants"])
    except alloc.AllocError as e:
        raise OpError(str(e))
    state["tenants"][tid] = fields
    users[tid] = {
        "email": email, "role": "user", "tenant": tid,
        "created_at": _today().isoformat(), "deleted_at": None,
    }
    return tid, users[tid]


def delete_account(state, uid):
    """L'utilisateur supprime SON propre compte. Retire ENTIÈREMENT le tenant (le runner
    détruira VM/forwards/proxy au reconcile) et marque le compte supprimé (soft delete).
    Les blocs alloués (subnet/vmid/ports) redeviennent libres -> une nouvelle inscription
    exigera une nouvelle invite. L'admin PEUT se supprimer : son statut admin suit la
    config (WEBUI_ADMIN_EMAIL) -> il redevient admin à la reconnexion."""
    u = state["app"]["users"].get(uid)
    if not u or u.get("deleted_at"):
        raise OpError("compte introuvable")
    tid = u.get("tenant")
    if tid and tid in state["tenants"]:
        del state["tenants"][tid]  # le runner DÉTRUIT toutes les ressources du tenant
    u["deleted_at"] = _today().isoformat()
    u["tenant"] = None


def seed_admin(state, email):
    """Crée l'admin PAR DÉFAUT À LA MAIN (seed unique, pas au démarrage) : compte NORMAL
    (uid tNN alloué comme tout compte, role=admin) s'il n'existe pas déjà. Idempotent.
    Bootstrap : il faut au moins un admin pour générer des invites. Tous les comptes ont
    une clé tNN (jamais de clé spéciale)."""
    email = (email or "").strip().lower()
    if not email:
        return
    users = state["app"]["users"]
    _uid, u = _find_by_email(users, email)
    if u:                       # déjà présent -> garantit simplement le role admin
        if u.get("role") != "admin":
            u["role"] = "admin"
        return
    tid, fields = alloc.allocate_tenant(state["tenants"])
    state["tenants"][tid] = fields
    users[tid] = {
        "email": email, "role": "admin", "tenant": tid,
        "created_at": _today().isoformat(), "deleted_at": None,
    }


def list_users(state, actor_uid):
    """Tous les comptes (admin only) pour l'onglet Utilisateurs : email, role, nb VM, dates."""
    _require_admin(state, actor_uid)
    out = []
    for uid, u in state["app"]["users"].items():
        tid = u.get("tenant")
        out.append({
            "uid": uid,
            "email": u.get("email", ""),
            "role": u.get("role", "user"),
            "created_at": u.get("created_at"),
            "deleted_at": u.get("deleted_at"),
            "vms": len(state["tenants"].get(tid, {}).get("vms", [])) if tid else 0,
        })
    return out


def set_user_role(state, actor_uid, target_uid, make_admin):
    """Admin : bascule un compte admin <-> user (le role vit dans app-data). Garde-fou :
    on NE retire PAS le dernier admin actif (anti lock-out) ; on ne touche pas un supprimé."""
    _require_admin(state, actor_uid)
    u = state["app"]["users"].get(target_uid)
    if not u or u.get("deleted_at"):
        raise OpError("compte introuvable")
    if make_admin:
        u["role"] = "admin"
    else:
        admins = [a for a in state["app"]["users"].values()
                  if a.get("role") == "admin" and not a.get("deleted_at")]
        if u.get("role") == "admin" and len(admins) <= 1:
            raise OpError("impossible de retirer le dernier administrateur")
        u["role"] = "user"
    return {"uid": target_uid, "role": u["role"]}


def gen_invite(state, actor_uid, max_uses=1, days=7):
    """L'admin génère un invite_token. Le CLAIR n'est renvoyé qu'ici (jamais stocké)."""
    _require_admin(state, actor_uid)
    token = secrets.token_urlsafe(24)
    state["app"]["invite_tokens"].append({
        "token_hash": _hash(token),
        "created_by": actor_uid,
        "created_at": _today().isoformat(),
        "max_uses": int(max_uses),
        "used_count": 0,
        "expires_at": (_today() + datetime.timedelta(days=int(days))).isoformat(),
    })
    return token


def _invite_id(inv):
    """Identifiant stable d'un invite = préfixe de son hash (présent sur TOUS, anciens inclus)."""
    return inv["token_hash"][:12]


def list_invites(state, actor_uid):
    """Liste des invites (métadonnées seules, JAMAIS le hash complet) pour l'admin."""
    _require_admin(state, actor_uid)
    today = _today().isoformat()
    out = []
    for inv in state["app"]["invite_tokens"]:
        out.append({
            "id": _invite_id(inv),
            "created_at": inv.get("created_at"),
            "expires_at": inv["expires_at"],
            "max_uses": inv["max_uses"],
            "used_count": inv["used_count"],
            "active": inv["used_count"] < inv["max_uses"] and inv["expires_at"] >= today,
        })
    return out


def revoke_invite(state, actor_uid, invite_id):
    """L'admin supprime un invite (par id = préfixe de hash). Marche pour TOUS les invites."""
    _require_admin(state, actor_uid)
    before = len(state["app"]["invite_tokens"])
    state["app"]["invite_tokens"] = [
        i for i in state["app"]["invite_tokens"] if _invite_id(i) != invite_id]
    if len(state["app"]["invite_tokens"]) == before:
        raise OpError("invite introuvable")


def _consume_invite(state, token):
    if not token:
        raise OpError("invite_token requis pour créer un compte")
    h = _hash(token)
    today = _today().isoformat()
    for inv in state["app"]["invite_tokens"]:
        if inv["token_hash"] == h and inv["used_count"] < inv["max_uses"] and inv["expires_at"] >= today:
            inv["used_count"] += 1
            return inv
    raise OpError("invite_token invalide, expiré ou épuisé")


def _require_admin(state, actor_uid):
    u = state["app"]["users"].get(actor_uid)
    if not u or u.get("role") != "admin" or u.get("deleted_at"):
        raise OpError("réservé à l'administrateur")


def user_view(state, uid, baseline=None):
    """Vue lecture d'un compte + son tenant (blocs alloués) pour l'UI. Avec baseline
    fournie, ajoute les limites EFFECTIVES du tenant + sa conso (pour l'affichage quota)."""
    u = state["app"]["users"].get(uid)
    if not u or u.get("deleted_at"):
        raise OpError("compte introuvable")
    t = state["tenants"].get(u["tenant"], {}) if u.get("tenant") else {}
    # Enrichit chaque VM (copie -> ne mute pas l'état) d'un indicateur de baisse cpu/ram en
    # attente de reboot (pending_reboot + taille encore en service run_cpu/run_ram).
    run_all = u.get("vm_runsize") or {}
    vms_out = []
    for v in t.get("vms", []):
        r = run_all.get(str(v["vmid"]), {})
        vv = dict(v)
        vv["pending_reboot"] = bool(r)
        vv["run_cpu"] = r.get("cpu", v["cpu"])
        vv["run_ram"] = r.get("ram", v["ram"])
        vms_out.append(vv)
    view = {
        "uid": uid,
        "email": u["email"],
        "role": u["role"],
        "vm_backups": u.get("vm_backups", {}),   # planning auto par VM (vmid -> {day, hour})
        "tenant": u.get("tenant"),
        "user": t.get("user"),
        "ssh_key": t.get("ssh_key"),
        "subnet": t.get("subnet"),
        "vmid_block": t.get("vmid_block"),
        "port_block": t.get("port_block"),
        "vms": vms_out,
        "forwards": t.get("forwards", []),
        "proxy": t.get("proxy", []),
    }
    if baseline is not None:
        view["limits"] = effective_limits(state, uid, baseline)
        view["usage"] = _usage(state, uid)
    return view


def limits_overview(state, actor_uid, baseline):
    """Vue admin des limites (onglet Limites) : baseline (env), défauts globaux + effectifs,
    et par utilisateur son override + effectif + conso."""
    _require_admin(state, actor_uid)
    glob = state["app"].get("limits", {})
    users = []
    for uid, u in state["app"]["users"].items():
        if u.get("deleted_at"):
            continue
        tid = u.get("tenant")
        t = state["tenants"].get(tid, {}) if tid else {}
        users.append({
            "uid": uid, "email": u.get("email", ""), "role": u.get("role", "user"),
            "override": u.get("limits", {}),
            "effective": _merge_limits(baseline, glob, u.get("limits", {})),
            "usage": _usage(state, uid),
            "vms": [{"name": v["name"], "vmid": v["vmid"], "cpu": v["cpu"], "ram": v["ram"], "disk": v["disk"]}
                    for v in t.get("vms", [])],
        })
    return {
        "baseline": {"quota": baseline["quota"], "backups": baseline["backups"]},
        "global": glob,
        "global_effective": _merge_limits(baseline, glob, {}),
        "users": users,
    }


def user_vmids(state, actor_uid, target_uid):
    """(admin) vmids des VM d'un tenant — pour compter ses sauvegardes dans la fiche admin."""
    _require_admin(state, actor_uid)
    u = state["app"]["users"].get(target_uid)
    if not u or u.get("deleted_at") or not u.get("tenant"):
        return []
    t = state["tenants"].get(u["tenant"], {})
    return [v["vmid"] for v in t.get("vms", [])]


def set_global_limits(state, actor_uid, limits):
    """Admin : fixe les limites GLOBALES par défaut (tous champs requis ; None = illimité)."""
    _require_admin(state, actor_uid)
    state["app"]["limits"] = _sanitize_limits(limits, partial=False)
    return state["app"]["limits"]


def set_user_limits(state, actor_uid, target_uid, limits):
    """Admin : override des limites d'UN tenant (champs partiels ; absent = hérite du global,
    None = illimité). Un override devenu vide efface l'entrée (retour à l'héritage)."""
    _require_admin(state, actor_uid)
    u = state["app"]["users"].get(target_uid)
    if not u or u.get("deleted_at"):
        raise OpError("compte introuvable")
    clean = _sanitize_limits(limits, partial=True)
    if clean:
        u["limits"] = clean
    else:
        u.pop("limits", None)
    return {"uid": target_uid, "limits": u.get("limits", {})}


def _tenant_of(state, uid):
    u = state["app"]["users"].get(uid)
    if not u or u.get("deleted_at") or not u.get("tenant"):
        raise OpError("compte sans tenant")
    t = state["tenants"].get(u["tenant"])
    if not t:
        raise OpError("tenant introuvable")
    return t


def set_ssh_key(state, uid, pubkey):
    """Le tenant renseigne sa clé SSH publique (1 clé ; injectée dans toutes ses VM).
    Validée à fond car Proxmox la rejette au cloud-init si malformée (-> clone planté)."""
    t = _tenant_of(state, uid)
    pubkey = (pubkey or "").strip()
    if not _valid_ssh_pubkey(pubkey):
        raise OpError("clé SSH publique invalide (format attendu : « ssh-ed25519 AAAA... » bien formé)")
    t["ssh_key"] = pubkey


def create_vm(state, uid, name, os_name, cpu, ram, disk, config, user="admin",
              ssh_key=None, password_enc=None):
    """Crée une VM : valide (auth, OS du catalogue, limites par VM, quota cumulé) puis
    alloue vmid+ip. user = login SSH de CETTE VM (défaut debian). AUTH PAR VM : au moins
    une clé SSH OU un mot de passe (les deux possible). ssh_key omise -> on retombe sur
    la clé par défaut du tenant (si posée). config = {os_list, vm_max, quota}."""
    t = _tenant_of(state, uid)
    name = (name or "").strip()
    if not re.fullmatch(r"[a-z0-9-]{1,20}", name):
        raise OpError("nom invalide (a-z, 0-9, tiret ; 1 à 20 caractères)")
    if any(v["name"] == name for v in t["vms"]):
        raise OpError("nom déjà utilisé")
    user = (user or "admin").strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", user) or user == "root":
        raise OpError("utilisateur SSH invalide (minuscules, commence par une lettre, pas « root »)")
    # Auth par VM : clé fournie, sinon clé par défaut du tenant ; + mot de passe optionnel.
    # password_enc = mot de passe DÉJÀ CHIFFRÉ (age) par le back (jamais de clair ici ni
    # dans tenants.yml) ; sa validation de force a eu lieu côté API avant chiffrement.
    ssh_key = (ssh_key or "").strip() or t.get("ssh_key") or None
    password_enc = (password_enc or "").strip() or None
    if not ssh_key and not password_enc:
        raise OpError("renseigne au moins une clé SSH ou un mot de passe")
    if ssh_key and not _valid_ssh_pubkey(ssh_key):
        raise OpError("clé SSH publique invalide (format attendu : « ssh-ed25519 AAAA... » bien formé)")
    if os_name not in config["os_list"]:
        raise OpError("OS inconnu")
    try:
        cpu, ram, disk = int(cpu), int(ram), int(disk)
    except (TypeError, ValueError):
        raise OpError("ressources invalides")
    # Budget EFFECTIF du tenant (baseline env <- global admin <- override tenant).
    lim = effective_limits(state, uid, config)
    q = lim["quota"]
    if cpu < 1 or ram < 256 or disk < 5:
        raise OpError("ressources sous le minimum (1 vCPU / 256 Mo / 5 Go)")
    use = _usage(state, uid)   # conso FACTURÉE (inclut les baisses cpu/ram en attente de reboot)
    if use["cpu"] + cpu > q["cpu"]:
        raise OpError(f"budget CPU dépassé (max {q['cpu']} vCPU cumulés)")
    if use["ram"] + ram > q["ram"]:
        raise OpError(f"budget RAM dépassé (max {q['ram']} Mo cumulés)")
    if use["disk"] + disk > q["disk"]:
        raise OpError(f"budget disque dépassé (max {q['disk']} Go cumulés)")
    try:
        a = alloc.allocate_vm(t)
    except alloc.AllocError as e:
        raise OpError(str(e))
    # ssh_key/password_enc posés EXPLICITEMENT (str ou None) -> tofu n'hérite PAS de la
    # clé du tenant pour une VM « mot de passe seul ». password_enc = chiffré age (le
    # runner le déchiffre au reconcile) -> AUCUN mot de passe en clair dans tenants.yml.
    vm = {"name": name, "vmid": a["vmid"], "ip": a["ip"], "os": os_name,
          "cpu": cpu, "ram": ram, "disk": disk, "user": user,
          "ssh_key": ssh_key, "password_enc": password_enc}
    t["vms"].append(vm)
    return vm


def delete_vm(state, uid, name):
    """Supprime une VM (par nom) + ses forwards/proxy. Le runner la détruira au reconcile."""
    t = _tenant_of(state, uid)
    vm = next((v for v in t["vms"] if v["name"] == name), None)
    if not vm:
        raise OpError("VM introuvable")
    vmid = vm["vmid"]
    t["vms"] = [v for v in t["vms"] if v["name"] != name]
    t["forwards"] = [f for f in t.get("forwards", []) if f.get("vmid") != vmid]
    t["proxy"] = [p for p in t.get("proxy", []) if p.get("vmid") != vmid]
    # Retire aussi le planning de sauvegarde auto ET le plancher de facturation de cette VM.
    u = state["app"]["users"].get(uid) or {}
    if u.get("vm_backups"):
        u["vm_backups"].pop(str(vmid), None)
        if not u["vm_backups"]:
            u.pop("vm_backups", None)
    if u.get("vm_runsize"):
        u["vm_runsize"].pop(str(vmid), None)
        if not u["vm_runsize"]:
            u.pop("vm_runsize", None)
    return vmid   # pour que l'appelant purge aussi les sauvegardes (hors tofu) de ce vmid


def resize_vm(state, uid, name, cpu, ram, disk, baseline):
    """Le client redimensionne SA VM. cpu/ram : hausse OU baisse — prend effet au prochain
    REBOOT (pas de hotplug ; le reconcile ne redémarre pas, cf. modèle alim hors-terraform).
    disk : HAUSSE SEULE (un shrink corrompt ; le client étend ensuite sa partition/FS dans
    la VM). Re-valide les limites EFFECTIVES (max par VM + cumul, VM courante exclue)."""
    t = _tenant_of(state, uid)
    vm = next((v for v in t["vms"] if v["name"] == name), None)
    if not vm:
        raise OpError("VM introuvable")
    try:
        cpu, ram, disk = int(cpu), int(ram), int(disk)
    except (TypeError, ValueError):
        raise OpError("ressources invalides")
    if disk < vm["disk"]:
        raise OpError(f"le disque ne peut qu'augmenter (actuel {vm['disk']} Go)")
    if cpu < 1 or ram < 256 or disk < 5:
        raise OpError("ressources sous le minimum (1 vCPU / 256 Mo / 5 Go)")
    q = effective_limits(state, uid, baseline)["quota"]
    # Ressources ENGAGÉES (facturées) de CETTE VM avant le resize = max(déclaré, plancher).
    run = _runsize(state, uid, vm["vmid"])
    old_cpu = max(vm["cpu"], run.get("cpu", 0))
    old_ram = max(vm["ram"], run.get("ram", 0))
    # Une BAISSE ne libère rien tant que pas de reboot (facturé au plancher) ; une HAUSSE
    # réserve tout de suite. -> nouvelle facturation de la VM = max(demandé, engagé actuel).
    new_cpu, new_ram = max(cpu, old_cpu), max(ram, old_ram)
    use = _usage(state, uid)   # inclut old_cpu/old_ram de cette VM -> on les retire, on remet les neufs
    if use["cpu"] - old_cpu + new_cpu > q["cpu"]:
        raise OpError(f"budget CPU dépassé (max {q['cpu']} vCPU cumulés)")
    if use["ram"] - old_ram + new_ram > q["ram"]:
        raise OpError(f"budget RAM dépassé (max {q['ram']} Mo cumulés)")
    if use["disk"] - vm["disk"] + disk > q["disk"]:
        raise OpError(f"budget disque dépassé (max {q['disk']} Go cumulés)")
    vm["cpu"], vm["ram"], vm["disk"] = cpu, ram, disk
    # Plancher de facturation : si la VM tourne encore plus haut que le déclaré (baisse en
    # attente de reboot), on le mémorise ; sinon (hausse ou égalité) on l'efface. Levé au
    # reboot/start via apply_pending_size.
    floor = {}
    if old_cpu > cpu:
        floor["cpu"] = old_cpu
    if old_ram > ram:
        floor["ram"] = old_ram
    u = state["app"]["users"][uid]
    rs = u.setdefault("vm_runsize", {})
    if floor:
        rs[str(vm["vmid"])] = floor
    else:
        rs.pop(str(vm["vmid"]), None)
    if not rs:
        u.pop("vm_runsize", None)
    return vm


def _own_vm(t, vmid):
    if not any(v["vmid"] == vmid for v in t["vms"]):
        raise OpError("VM inconnue")


# Actions d'alimentation. shutdown = ACPI propre, stop = coupure dure, reboot = ACPI,
# start = démarrage. L'alimentation N'EST PAS un état persisté (ni tenants.yml ni
# terraform) : la WebUI la pilote en IMPÉRATIF sur Proxmox et lit le statut LIVE.
_POWER_ACTIONS = ("start", "shutdown", "stop", "reboot")


def vmid_of(state, uid, name):
    """Résout le vmid d'une VM du tenant (par nom) + valide la PROPRIÉTÉ. Sert au
    relais des actions de puissance vers Proxmox (le back asserte que la VM est bien
    à l'appelant AVANT d'appeler l'API PVE)."""
    t = _tenant_of(state, uid)
    vm = next((v for v in t["vms"] if v["name"] == name), None)
    if not vm:
        raise OpError("VM introuvable")
    return vm["vmid"]


def add_forward(state, uid, vmid, port, proto="tcp", pub_port=None):
    """Ouvre un port public -> port interne d'une VM. pub_port choisi par l'utilisateur
    (validé dans son bloc + libre) ou auto (plus petit libre) si omis."""
    t = _tenant_of(state, uid)
    vmid = int(vmid)
    _own_vm(t, vmid)
    port = int(port)
    if not (1 <= port <= 65535):
        raise OpError("port interne invalide (1-65535)")
    if proto not in ("tcp", "udp"):
        raise OpError("protocole invalide (tcp/udp)")
    try:
        pp = alloc.claim_pub_port(t, int(pub_port)) if pub_port else alloc.allocate_pub_port(t)
    except alloc.AllocError as e:
        raise OpError(str(e))
    fwd = {"vmid": vmid, "pub_port": pp, "port": port, "proto": proto}
    t.setdefault("forwards", []).append(fwd)
    return fwd


def delete_forward(state, uid, pub_port):
    t = _tenant_of(state, uid)
    pub_port = int(pub_port)
    before = len(t.get("forwards", []))
    t["forwards"] = [f for f in t.get("forwards", []) if f["pub_port"] != pub_port]
    if len(t["forwards"]) == before:
        raise OpError("forward introuvable")


def add_proxy(state, uid, vmid, domain, http=False, https=True, http_port=80, https_port=443):
    """Publie un domaine web vers une VM. Deux ports publics INDÉPENDANTS, au choix du
    client, chacun relayé vers un port BACKEND de la VM (par défaut le même) :
    - https -> public 443 en passthrough TLS (SNI) vers la VM:https_port (défaut 443) : la
      VM termine le TLS et gère SON propre certificat (ACME/renouvellement chez elle) ;
    - http  -> public 80 relayé (Host) vers la VM:http_port (défaut 80) : la VM gère ce
      qu'elle veut (défi ACME http-01, redirection vers https…). AUCUNE redirection imposée.
    Domaine GLOBALEMENT unique (le revproxy route dessus). CNAME requis."""
    t = _tenant_of(state, uid)
    vmid = int(vmid)
    _own_vm(t, vmid)
    domain = (domain or "").strip().lower()
    if "." not in domain or not re.fullmatch(r"[a-z0-9.-]{3,253}", domain):
        raise OpError("domaine invalide")
    http, https = bool(http), bool(https)
    if not (http or https):
        raise OpError("choisis au moins un port (HTTP 80 ou HTTPS 443)")
    try:
        http_port, https_port = int(http_port), int(https_port)
    except (TypeError, ValueError):
        raise OpError("port backend invalide")
    if not (1 <= http_port <= 65535 and 1 <= https_port <= 65535):
        raise OpError("port backend hors plage (1-65535)")
    for tn in state["tenants"].values():
        if any(p["domain"] == domain for p in tn.get("proxy", [])):
            raise OpError("domaine déjà utilisé")
    entry = {"domain": domain, "vmid": vmid,
             "http": http, "http_port": http_port,
             "https": https, "https_port": https_port}
    t.setdefault("proxy", []).append(entry)
    return entry


def delete_proxy(state, uid, domain):
    t = _tenant_of(state, uid)
    domain = (domain or "").strip().lower()
    before = len(t.get("proxy", []))
    t["proxy"] = [p for p in t.get("proxy", []) if p["domain"] != domain]
    if len(t["proxy"]) == before:
        raise OpError("route introuvable")
