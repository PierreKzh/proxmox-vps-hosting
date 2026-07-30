# proxmox-vps-hosting: self-hosted VPS platform on Proxmox

*[Version française plus bas](#français)*

## English

A small VPS-provider-style platform running on a single **Proxmox VE** host. Users create VMs on demand from a **web UI**, then connect to them to host their applications. Everything is described as code: **OpenTofu** for machines and networks, **Ansible** for configuration, both driven by `deploy.sh`.

> **This is a sanitized showcase copy.** Domains, IP addresses, emails, public keys and MAC addresses are examples, and the encrypted secrets and OpenTofu state are not included. It will not deploy as is: see [Running it yourself](#running-it-yourself).
>
> If you reuse it, keep your own copy **private**: it is designed to commit its encrypted state and secrets, and the tenants repository uses self-hosted GitHub Actions runners, which should not be attached to a public repository.

### Highlights

- **Firewall-centred network**: an nftables VM routes four zones (home, infra, DMZ, tenants) with a default drop policy. SSH is never exposed to the internet.
- **One VLAN and one /24 per tenant**, isolated from each other by default.
- **Two-tier web UI**: a Node/Express front end in the DMZ and a FastAPI back end in the private network, with Google sign-in.
- **GitOps provisioning**: the web UI writes the desired state to a Git repository, and a self-hosted runner applies it with OpenTofu.
- **Limited privileges**: scoped Proxmox tokens, and forced-command brokers for network changes.
- **Secrets encrypted with SOPS/age**, and an encrypted OpenTofu state.
- **Operations**: WireGuard access, Wake-on-LAN and a rescue VPN through a PiKVM, UPS handling, mail alerts, automatic security updates.
- **Two environments**, production and preproduction, on the same host.

### Screenshots

The interface is in French. These screenshots come from a local demo with made-up data.

| Virtual machines | One VM |
|---|---|
| ![List of VMs and creation form](docs/images/webui-vms.png) | ![VM page: details, power and resources](docs/images/webui-vm.png) |
| **Account and quotas** | **Users (admin)** |
| ![Account page with quotas](docs/images/webui-account.png) | ![User list and default quotas](docs/images/webui-users.png) |

<details>
<summary>SSH access, public ports and web domains</summary>

![SSH access, port forwarding and domain settings of a VM](docs/images/webui-network.png)

</details>

### Architecture

![Architecture: a firewall routes four isolated zones, and numbered arrows show how a VM is provisioned](docs/images/architecture.svg)

### Running it yourself

The platform uses **two repositories**, and both of yours must be **private**:

| Repository | Role |
|---|---|
| your copy of this one | All the code: machines, network, configuration, web UI |
| `vps-tenants` | Data only: the VMs users asked for, their accounts, and the encrypted state |

The second one is not published because it holds real user data. You create your own, starting from [`examples/vps-tenants`](examples/vps-tenants); the web UI and the runner then fill it in.

You need a dedicated Proxmox VE host, a domain name, a router where you can forward ports, a GitHub account and a Google OAuth client.

1. Put a copy of this repository in a new private repository. `deploy.sh` pulls from it and pushes the encrypted state to it.
2. Create a private `vps-tenants` repository from `examples/vps-tenants`, on the `main` branch. Give it a deploy key with write access, and create a token that can register a runner on it.
3. Replace the example values in `variables/env/prod.yml` and `variables/vars.yml`: IP addresses, domain, admin email, public keys, GitHub owner. Set your DNS provider's URLs in `ansible/roles/dyndns/defaults/main.yml`; the script expects a dyndns2-style API with a token.
4. Put your age public key in `.sops.yaml`, then create `variables/env/secrets.prod.sops.yml` from `variables/secrets.example.yml` and encrypt it.
5. **Check the disk list in `ansible/roles/proxmox/defaults/main.yml`: these disks are erased** to create the ZFS pools.
6. Run the Proxmox playbook, then `bash deploy.sh`, and forward UDP 51820 and TCP 80/443 to the firewall VM.

The detailed steps are in [docs/DEPLOIEMENT.md](docs/DEPLOIEMENT.md) (in French). The PiKVM, UPS and mail relay parts match the author's hardware: adapt or remove them if you do not have the same. This sanitized copy has not been deployed from scratch, so expect some adjustments.

The administrator is the address set in `admin_email`. Everyone else needs an invite created in the web UI. Only give accounts to people you trust: this is a homelab project, not a hardened public hosting service.

### Repository layout

| Path | Contents |
|---|---|
| `deploy.sh` | Entry point: OpenTofu, then Ansible |
| `opentofu/` | Bridges, images, VMs and containers |
| `ansible/` | Inventory, playbooks and roles |
| `variables/` | Shared and per-environment settings, plus a secrets template |
| `examples/vps-tenants/` | Starter content for the tenants repository |
| `docs/` | Architecture, deployment, operations, web UI, preproduction (in French) |

### License

[MIT](LICENSE), except for the bundled noVNC file: see [THIRD_PARTY.md](THIRD_PARTY.md).

---

## Français

> **Copie vitrine nettoyée.** Les domaines, adresses IP, emails, clés publiques et adresses MAC sont des exemples. Les secrets chiffrés et l'état OpenTofu ne sont pas inclus : elle ne se déploie pas telle quelle, voir [Lancer la plateforme chez vous](#lancer-la-plateforme-chez-vous).
>
> Si vous la réutilisez, gardez votre copie **privée** : elle est prévue pour versionner ses secrets et son état chiffrés, et le dépôt des locataires utilise des runners GitHub Actions auto-hébergés, à ne pas brancher sur un dépôt public.

Petite plateforme type fournisseur de VPS au-dessus d'un **Proxmox VE** unique : des
utilisateurs déploient des VM à la demande via une **WebUI**, et s'y connectent pour
héberger leurs applications. Toute l'infra est décrite en code — **OpenTofu** (machines
+ réseau) et **Ansible** (configuration), pilotés par `deploy.sh`.

> 📚 **Docs** : [architecture](docs/ARCHITECTURE.md) · [déploiement](docs/DEPLOIEMENT.md)
> · [exploitation](docs/EXPLOITATION.md) · [WebUI](docs/WEBUI.md).
> Données des locataires & pipeline → repo `vps-tenants` (privé, à créer : [modèle](examples/vps-tenants)).

```
                         Internet
                            │  (box : DNAT WireGuard + 80/443 → fw)
                       ┌────┴────┐
                       │   fw    │  pare-feu / routeur / bastion (nftables, 4 pattes)
                       └─┬──┬──┬─┘  policy drop par défaut, modèle « pull »
        home ───────────┘  │  │  └──────────── tenants (vmbr3, VLAN/client)
  pve · pikvm · PC admin   │  └──── dmz (vmbr2, VLAN) : revproxy · webui-front
                     infra (vmbr1, privé fermé) : vpn · ddns · mail · runner · webui-back
```

### Machines

| Hôte | Réseau | Rôle |
|---|---|---|
| `pve` | `192.168.50.150` | Hyperviseur **Proxmox VE** (foundation : réseau, pools ZFS, images) |
| `pikvm` | `192.168.50.151` | **PiKVM** (Arch Linux ARM) : KVM-sur-IP du serveur + **VPN de secours** + **Wake-on-LAN** du PVE |
| `fw` | home/infra/dmz/tenants | **Pare-feu / routeur / bastion** nftables (4 pattes) |
| `vpn` | `10.110.0.20` | **WireGuard** : accès admin à l'infra |
| `ddns` | `10.110.0.10` | LXC : **DNS dynamique** (`cloud.example.com`) |
| `mail` | `10.110.0.30` | LXC : **relais mail** Postfix → Gmail (notifications) |
| `runner` | `10.110.0.40` | VM : **runner GitHub Actions** — provisionne les VM tenant |
| `revproxy` | `10.130.0.2` | nginx : **façade HTTP(S) tenants** + terminaison TLS de la WebUI |
| `webui-back` | `10.110.0.50` | **API WebUI** (FastAPI) : données, SOPS, git, allocations — non exposé |
| `webui-front` | `10.130.1.2` | **Front WebUI** (Node/Express) : web, OAuth Google, sessions |

### Réseaux

| Zone | Plage | Détail |
|---|---|---|
| `home` | `192.168.50.0/24` | LAN derrière la box |
| `infra` | `10.110.0.0/24` | Réseau privé **fermé**, passerelle = `fw` |
| `dmz` | `10.130.0.0/16` | Services exposés, **segmentés par VLAN** (revproxy = VLAN 30, webui = VLAN 31) |
| `tenants` | `10.120.0.0/16` | Un `/24` + un VLAN **par client** (`10.120.<net_id>.0/24`) |
| `vpn_infra` | `10.109.0.0/24` | Tunnel WireGuard d'accès admin (UDP 51820) |
| `vpn_pikvm` | `10.108.0.0/24` | Tunnel WireGuard de secours (sur le PiKVM) |

### Sécurité (résumé)

- **Exposition Internet minimale** : seuls WireGuard (UDP) et 80/443 (→ revproxy) sont
  joignables ; tout le reste tombe en `policy drop`. **SSH jamais exposé.**
- **Segmentation** : home / infra / dmz / tenants isolés au pare-feu ; isolation
  **inter-tenant** et **inter-zone DMZ** par défaut (drop), flux ouverts à la demande.
- **Capacités bornées** : le runner (exposé) ne peut que cloner des VM via un **token
  Proxmox scopé** et poser des règles réseau via des **brokers** (forced-command + sudo
  scopé, données validées) — jamais d'accès root au fw/PVE.
- **Secrets SOPS/age** ; **état OpenTofu chiffré** et versionné ; mot de passe VM
  chiffré en asymétrique (déchiffrable par le seul runner).
- **WebUI 2-tiers** : front (DMZ) ↔ back (infra) via secret partagé + **jeton de session
  signé back-only** ; le back établit l'identité (OAuth côté back), termine le TLS via
  Let's Encrypt sur le revproxy. Détails → [docs/WEBUI.md](docs/WEBUI.md).
- **SSH par clé** partout ; **sudo par mot de passe** (SOPS) ; accès infra par **rebond**
  via le bastion `fw` (ProxyJump).

### Lancer la plateforme chez vous

Il faut **deux dépôts privés** : votre copie de celui-ci (tout le code), et `vps-tenants`, qui ne contient que des données (VM demandées, comptes, état chiffré). Le second n'est pas publié, car il contient de vraies données d'utilisateurs. Créez le vôtre à partir de [`examples/vps-tenants`](examples/vps-tenants) ; la WebUI et le runner le remplissent ensuite.

1. Mettre une copie de ce dépôt dans un nouveau dépôt privé.
2. Créer le dépôt privé `vps-tenants` (branche `main`), avec une deploy key en écriture et un token pouvant y enregistrer un runner.
3. Remplacer les valeurs d'exemple dans `variables/env/prod.yml` et `variables/vars.yml`, et les URL du fournisseur DNS dans `ansible/roles/dyndns/defaults/main.yml`.
4. Mettre sa clé publique age dans `.sops.yaml`, puis créer et chiffrer `variables/env/secrets.prod.sops.yml`.
5. **Vérifier les disques listés dans `ansible/roles/proxmox/defaults/main.yml` : ils sont effacés.**
6. Lancer le playbook Proxmox, puis `bash deploy.sh`, et rediriger UDP 51820 et TCP 80/443 vers le pare-feu.

Détails : [docs/DEPLOIEMENT.md](docs/DEPLOIEMENT.md). Le PiKVM, l'onduleur et le relais mail correspondent au matériel de l'auteur : à adapter ou retirer. Cette copie nettoyée n'a pas été redéployée de zéro, des ajustements sont à prévoir. Ne donnez des comptes qu'à des personnes de confiance.

### Organisation du dépôt

```
deploy.sh            # déploiement plateforme (tofu + ansible), lancé depuis WSL ; --env prod|preprod
variables/           # vars.yml (BASE claire) + env/<env>.yml (overlay) + env/secrets.<env>.sops.yml (chiffrés)
.sops.yaml           # règles de chiffrement SOPS (par env)
opentofu/            # état plateforme par workspace d'env (chiffré, versionné) : foundation.tf + site.tf
ansible/             # ansible.cfg, inventory/, playbooks/ (prod.yml/preprod.yml), roles/
examples/vps-tenants/ # contenu de départ du dépôt des locataires
docs/                # ARCHITECTURE · DEPLOIEMENT · EXPLOITATION · WEBUI · PREPROD
```

Architecture détaillée, modèle réseau et invariants → **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.

### Licence

[MIT](LICENSE), sauf le fichier noVNC inclus : voir [THIRD_PARTY.md](THIRD_PARTY.md).
