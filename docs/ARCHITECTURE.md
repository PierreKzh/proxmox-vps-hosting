# Architecture — proxmox-vps-hosting

Plateforme type fournisseur de VPS au-dessus d'un **Proxmox VE** unique : des
utilisateurs déploient des VM à la demande via une WebUI, et s'y connectent pour
héberger leurs applications. Tout est décrit en code (OpenTofu + Ansible).

Pour déployer → [DEPLOIEMENT.md](DEPLOIEMENT.md) · pour exploiter →
[EXPLOITATION.md](EXPLOITATION.md) · la WebUI → [WEBUI.md](WEBUI.md).

---

## 1. Les deux plans

L'infra se lit en **deux plans** aux cycles de vie distincts :

1. **Plateforme** — foundation + machines de service. Déployée et détruite **ensemble**,
   depuis le poste de l'opérateur (`deploy.sh`). Un **seul état OpenTofu** (chiffré,
   versionné dans ce repo).
   - *foundation* : réseau Proxmox (bridges `vmbr*`), pools/stockage ZFS, images et
     snippets cloud-init. Vit sur le PVE, change rarement.
   - *services* : pare-feu, VPN, DNS dynamique, relais mail, runner, reverse-proxy, WebUI.

2. **Tenants** — les VM des **clients**, créées au **runtime** par le runner (CI). État
   distant dédié (repo `vps-tenants` (privé)), cycle
   de vie indépendant, piloté par la WebUI. **Jamais mélangé** au plan plateforme.

> Le PVE physique ne porte **que** de la foundation — aucun applicatif. Il n'est pas
> reconstruit à volonté.

## 2. Machines

| Hôte | VMID | Réseau | Rôle |
|---|---|---|---|
| `pve` | — | home `192.168.50.150` | Hyperviseur Proxmox VE (foundation only) |
| `pikvm` | — | home `192.168.50.151` | PiKVM (Arch Linux ARM) : KVM-sur-IP + VPN de secours + Wake-on-LAN du PVE |
| `fw` | 200 | home/infra/dmz/tenants | Pare-feu / routeur / bastion (nftables), 4 pattes |
| `ddns` | 201 | infra `10.110.0.10` | LXC : DNS dynamique (`cloud.example.com`) |
| `vpn` | 202 | infra `10.110.0.20` | VM WireGuard — accès admin à l'infra (wg0 `10.109.0.1`) |
| `mail` | 203 | infra `10.110.0.30` | LXC : relais Postfix → Gmail (notifications) |
| `runner` | 204 | infra `10.110.0.40` | VM : runner GitHub Actions, provisionne les tenants |
| `revproxy` | 206 | dmz `10.130.0.2` | nginx : façade HTTP(S) tenants + terminaison TLS WebUI |
| `webui-back` | 207 | infra `10.110.0.50` | API WebUI (FastAPI) : données + SOPS + git + allocations |
| `webui-front` | 208 | dmz `10.130.1.2` | Front WebUI (Node/Express) : web, OAuth, sessions |

## 3. Réseaux

| Zone | Plage | Bridge | Détail |
|---|---|---|---|
| `home` | `192.168.50.0/24` | vmbr0 | LAN derrière la box (`.1`). Seule zone avec NIC physique. |
| `infra` | `10.110.0.0/24` | vmbr1 | Réseau **privé fermé**, passerelle `.1` = `fw`. |
| `dmz` | `10.130.0.0/16` | vmbr2 (VLAN-aware) | Services **exposés**, **segmentés par VLAN** : zone `revproxy` (VLAN 30, `10.130.0.0/24`) et zone `webui` (VLAN 31, `10.130.1.0/24`), isolées entre elles. |
| `tenants` | `10.120.0.0/16` | vmbr3 (VLAN-aware) | Réseaux clients : un `/24` par tenant (`10.120.<net_id>.0/24`, `net_id` 3-250), VLAN = `1000 + net_id`. |
| `vpn_infra` | `10.109.0.0/24` | — | Tunnel WireGuard d'accès admin (sur `vpn`, UDP 51820). |
| `vpn_pikvm` | `10.108.0.0/24` | — | Tunnel WireGuard de secours (sur le PiKVM). |

Les bridges DMZ/tenants sont des **trunks VLAN-aware** : chaque zone/tenant est une
sous-interface du pare-feu (`eth2.<vlan>`, `eth3.<vlan>`). Un VLAN « existe » du seul
fait qu'une VM est taguée — pas de reconfiguration d'hôte.

## 4. Le pare-feu : composition statique + extension tenant dynamique

Le fw **compose** son ruleset (il ne reçoit jamais de règle de l'extérieur — modèle
**pull**) et l'applique en dernière étape de chaque déploiement. `nft -f` est atomique
→ les connexions `established` survivent (le VPN ne tombe pas).

- **`table inet site`** (statique) : rendue depuis les `exposed_flows` / `exposed_nat`
  déclarés par chaque machine dans ses `host_vars`. Chaîne `forward` en **policy drop** :
  isolation par défaut entre home / infra / dmz / tenants, **et entre tenants** et **entre
  zones DMZ** (drop vers les supernets). Seuls les flux déclarés passent.
- **`table inet tenants`** (structure statique, données runtime) : la map `@forwards`
  (DNAT publics → VM tenant) est peuplée au runtime par le **runner via les brokers**.
  Le fichier rendu ne fait **jamais `flush ruleset`** (sinon il effacerait cette table).

Exposition Internet (DNAT box → fw) : **UDP WireGuard** (51820) + **TCP 80/443**
(→ revproxy). Le reste tombe en `drop`. Le SSH n'est **jamais** exposé.

Garde-fous : `nft -c -f` (validation) avant tout `nft -f` ; anti-flood per-IP sur 80/443 ;
rate-limit anti-brute-force sur le SSH tenant (post-DNAT).

## 5. Sécurité du runtime tenant (capacités bornées)

Le runner est exposé (CI) → il ne peut **jamais** réécrire le fw ni reconfigurer le PVE.
Il ne consomme que des **capacités bornées** :

- **Création de VM tenant** : **token API Proxmox** au rôle `TenantProvision` scopé au
  pool tenant de l'env (`prod-tenants` / `preprod-tenants`) — clone + cycle de vie
  VM + disque + NIC sur le bridge tenants uniquement. Pas d'accès hôte, ni stockage
  hors-pool, ni réseau hôte. Le user porte le préfixe d'env (`prod-tenants@pve`).
- **Réseau tenant** : via des **brokers** sur le fw et le revproxy — wrappers appelés en
  SSH **forced-command** + `sudo` ultra-scopé, qui **valident** la donnée (backend dans
  le subnet tenants, ports bornés, domaine `[a-z0-9.-]`) avant de poser une règle nft /
  un vhost nginx. Le runner ne pose jamais de règle arbitraire.
  - `tenant-vlan` (fw) : crée/retire les passerelles VLAN `10.120.<net_id>.1`.
  - `tenant-netrules` (fw) : map `@forwards` (DNAT) + chaîne `tenant_proxy` (revproxy→backend).
  - `revproxy-sync` (revproxy) : vhosts `:80` + map SNI `:443`.
  - dispatchers `tenant-broker` / `revproxy-broker` (forced-command) : seul point d'entrée.

## 6. Secrets & chiffrement

- **SOPS + age** : secrets **par env** `variables/env/secrets.{prod,preprod}.sops.yml`
  (chiffrés, versionnés, valeurs 100 % distinctes). La clé age privée reste hors dépôt
  (`~/.config/sops/age/keys.txt`, sauvegardée dans KeePass).
- **État OpenTofu plateforme** : chiffré nativement (PBKDF2 → AES-GCM, `_encryption.tf`)
  → **versionné dans git**. Passphrase dans SOPS (`tofu_state_passphrase`).
- **Mot de passe SSH des VM tenant** : chiffrement **asymétrique age** — la WebUI back
  chiffre avec un recipient public, seul le **runner** déchiffre (clé privée déposée sur
  lui). Aucun mot de passe en clair dans `tenants.yml`.
- **Tokens Proxmox scopés** : `TenantProvision` (runner) et `WebuiPower` (WebUI back,
  allumer/éteindre uniquement). Distincts du compte root.

## 7. Provisioning tenant (runtime)

```
WebUI back ──écrit──▶ vps-tenants (tenants.yml + app-data.yml chiffré) ──push──▶ GitHub
                                                                                   │
                            GitHub Actions (self-hosted, VM runner) ◀──────────────┘
                                     │  tenant-reconcile :
                                     ├─ tofu apply (état tenant chiffré, repo vps-tenants)
                                     ├─ brokers fw (VLAN + forwards)  ──┐ capacités
                                     └─ broker revproxy (vhosts/SNI)  ──┘ bornées
```

Modèle **asynchrone** : la WebUI écrit la spec et **observe** l'état réel (polling
Proxmox), elle n'attend pas. Détails WebUI → [WEBUI.md](WEBUI.md).

## 8. Organisation du dépôt

```
deploy.sh                  # déploiement plateforme (tofu + ansible), lancé depuis WSL
variables/
  ├─ vars.yml              # BASE partagée env-agnostique (topologie, réglages) — clair
  ├─ env/
  │   ├─ prod.yml / preprod.yml           # overlay par env (valeurs qui varient)
  │   └─ secrets.{prod,preprod}.sops.yml  # secrets chiffrés SOPS, par env (versionnés)
  └─ secrets.example.yml   # gabarit des secrets
.sops.yaml                 # règle de chiffrement SOPS (clé age publique)
opentofu/                  # ÉTAT UNIQUE plateforme (chiffré, versionné)
  ├─ foundation.tf         #   bridges, pools/stockage, images + snippets cloud-init
  ├─ site.tf               #   VM/CT de la plateforme
  └─ _shared.tf …          #   lecture de vars.yml + secrets, providers, chiffrement
ansible/
  ├─ ansible.cfg
  ├─ inventory/
  │   ├─ hosts.yml
  │   ├─ host_vars/        #   conf + exposed_flows par machine (lus par le fw)
  │   └─ group_vars/all.yml  # symlink → ../../variables/vars.yml
  ├─ playbooks/            #   prod.yml / preprod.yml (par env), virtual.yml (VM/CT), un playbook par machine
  └─ roles/                #   base, dns, updates, ssh, firewall, wireguard, wol, dyndns,
                           #   proxmox, nut, postfix_relay, mail_client, supervision,
                           #   runner, revproxy, webui_back, webui_front
docs/                      # ARCHITECTURE · DEPLOIEMENT · EXPLOITATION · WEBUI · PREPROD
```

> Le **code OpenTofu des tenants** vit ici (`ansible/roles/runner/files/opentofu/`) et
> est déposé sur le runner par Ansible — le repo `vps-tenants` ne contient que la donnée
> et l'état (un tenant ne peut donc pas éditer le tofu qui tourne avec le token Proxmox).

## 9. Invariants (à ne jamais enfreindre)

1. Le fw **ne s'écrit jamais de l'extérieur** ; il compose et se recompose en dernier.
2. **Personne ne pousse dans une autre machine** ; le fw tire (lit l'inventaire).
3. **PVE = foundation only.**
4. **Jamais `flush ruleset`** : ne (re)définir que `table inet site`, jamais `tenants`.
5. **Runner = capacités bornées** (token Proxmox scopé + brokers). Le privilège d'écriture
   au déploiement appartient à l'opérateur, pas au runner.
6. `nft -c -f` avant tout `nft -f` ; opérations réseau hôte **out-of-band**.
7. **État tenant séparé et distant** ; état plateforme unique et local (chiffré, versionné).
