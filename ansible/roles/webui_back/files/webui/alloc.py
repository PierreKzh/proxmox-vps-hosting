"""Allocation « plus petit bloc libre » pour la WebUI (logique PURE, sans I/O).

Vérité au repos = les fichiers YAML (tenants.yml en clair, app-data.yml chiffré). Pas
de base SQL : la sûreté d'allocation vient du flock côté back (sérialise) + du scan
« plus petit libre » ci-dessous (pas de doublon car on lit l'état courant avant d'allouer).

Ce module ne fait QUE calculer la prochaine allocation à partir de l'état courant fourni
en argument. La lecture/écriture des YAML, SOPS, git et le flock sont à part (persistance).

Dérivations (toutes à partir du net_id, 3ᵉ octet du subnet tenant) :
    subnet     = 10.120.<net_id>.0/24
    vlan       = VLAN_BASE + net_id
    vmid_block = [VMID_BASE + net_id*BLOCK , +BLOCK-1]
Le port_block est alloué INDÉPENDAMMENT (plus petit bloc libre) : la plage de ports
contient moins de blocs que de net_id possibles, on ne peut donc pas le dériver du net_id.
"""

import os

# --- Plages -----------------------------------------------------------------
NET_ID_MIN, NET_ID_MAX = 3, 250        # 3ᵉ octet du /24 tenant (0/1/2 réservés)
IP_MIN, IP_MAX = 10, 250               # hôte dans le /24 (.1 = passerelle)
PORT_MIN, PORT_MAX = 30000, 49151      # ports publics tenant (well-known/infra hors plage)
BLOCK = 100                            # taille d'un vmid_block et d'un port_block

# Profil réseau tenant PAR ENV (source : networks.tenants, injecté via webui.env).
# Défauts = PROD -> un run local/test sans env reste sur 10.120/1000/10000. Distinct
# par env pour que prod et preprod ne collisionnent pas sur le PVE partagé.
SUBNET_PREFIX = os.environ.get("WEBUI_TENANT_SUBNET_PREFIX", "10.120")  # 2 premiers octets
VMID_BASE = int(os.environ.get("WEBUI_TENANT_VMID_BASE", "10000"))     # vmid_block = VMID_BASE + net_id*BLOCK
VLAN_BASE = int(os.environ.get("WEBUI_TENANT_VLAN_BASE", "1000"))      # vlan = VLAN_BASE + net_id


class AllocError(Exception):
    """Erreur d'allocation (plus de place, hors bloc, déjà pris...)."""


# --- Outils internes --------------------------------------------------------
def _smallest_free(used, lo, hi):
    """Plus petit entier de [lo, hi] absent de `used`."""
    taken = set(used)
    for n in range(lo, hi + 1):
        if n not in taken:
            return n
    raise AllocError(f"plus aucun emplacement libre dans [{lo}, {hi}]")


def _smallest_free_block(used_starts, lo, hi, size):
    """Plus petit début de bloc de taille `size` libre dans [lo, hi] (blocs contigus)."""
    taken = set(used_starts)
    n = lo
    while n + size - 1 <= hi:
        if n not in taken:
            return n
        n += size
    raise AllocError(f"plus aucun bloc de {size} libre dans [{lo}, {hi}]")


def net_id_of(subnet):
    """'10.120.3.0/24' -> 3."""
    return int(subnet.split(".")[2])


def vlan_of(net_id):
    return VLAN_BASE + net_id


# --- Allocations ------------------------------------------------------------
def allocate_tenant(tenants):
    """Alloue un nouveau tenant. `tenants` = {tid: {subnet, port_block, ...}}.

    Retourne (tid, champs) : net_id + port_block « plus petits libres ». subnet, vlan
    et vmid_block sont dérivés du net_id. L'appelant insère le résultat dans tenants.yml.
    """
    net_id = _smallest_free(
        (net_id_of(t["subnet"]) for t in tenants.values()), NET_ID_MIN, NET_ID_MAX
    )
    port_start = _smallest_free_block(
        (t["port_block"][0] for t in tenants.values()), PORT_MIN, PORT_MAX, BLOCK
    )
    vmid_start = VMID_BASE + net_id * BLOCK
    tid = f"t{net_id}"
    fields = {
        "subnet": f"{SUBNET_PREFIX}.{net_id}.0/24",
        "vmid_block": [vmid_start, vmid_start + BLOCK - 1],
        "port_block": [port_start, port_start + BLOCK - 1],
        "user": "debian",          # login cloud-init des VM (jamais root)
        "vms": [],
        "forwards": [],
        "proxy": [],
    }
    return tid, fields


def allocate_vm(tenant):
    """Alloue (vmid, ip) « plus petits libres » pour une nouvelle VM du tenant.

    Le vmid est pris dans le vmid_block du tenant ; l'ip est le plus petit hôte libre du
    /24. L'appelant complète name/os/cpu/ram/disk/password_hash et insère dans vms.
    """
    vmid = _smallest_free(
        (vm["vmid"] for vm in tenant["vms"]), tenant["vmid_block"][0], tenant["vmid_block"][1]
    )
    ip = _smallest_free((vm["ip"] for vm in tenant["vms"]), IP_MIN, IP_MAX)
    return {"vmid": vmid, "ip": ip}


def claim_pub_port(tenant, pub_port):
    """L'utilisateur CHOISIT pub_port ; on valide qu'il est dans son bloc et libre.

    Retourne pub_port si valide, sinon lève AllocError.
    """
    lo, hi = tenant["port_block"]
    if not (lo <= pub_port <= hi):
        raise AllocError(f"port {pub_port} hors du bloc du tenant [{lo}, {hi}]")
    if any(f["pub_port"] == pub_port for f in tenant.get("forwards", [])):
        raise AllocError(f"port {pub_port} déjà utilisé par ce tenant")
    return pub_port


def allocate_pub_port(tenant):
    """Plus petit pub_port libre du bloc du tenant (si l'utilisateur n'en choisit pas)."""
    used = [f["pub_port"] for f in tenant.get("forwards", [])]
    return _smallest_free(used, tenant["port_block"][0], tenant["port_block"][1])
