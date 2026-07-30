# proxmox-vps-hosting : plateforme de VPS auto-hébergée sur Proxmox

Petite plateforme type fournisseur de VPS au-dessus d'un **Proxmox VE** unique : des
utilisateurs déploient des VM à la demande via une **WebUI**, et s'y connectent pour
héberger leurs applications. Toute l'infra est décrite en code — **OpenTofu** (machines
+ réseau) et **Ansible** (configuration), pilotés par `deploy.sh`.

> 📚 **Docs** : [architecture](docs/ARCHITECTURE.md) · [déploiement](docs/DEPLOIEMENT.md)
> · [exploitation](docs/EXPLOITATION.md) · [WebUI](docs/WEBUI.md).
> Données des locataires & pipeline → repo `vps-tenants` (privé, à créer : [modèle](examples/vps-tenants)).

> **Copie vitrine nettoyée.** Les domaines, adresses IP, emails, clés publiques et adresses MAC sont des exemples. Les secrets chiffrés et l'état OpenTofu ne sont pas inclus : elle ne se déploie pas telle quelle, voir [Lancer la plateforme chez vous](#lancer-la-plateforme-chez-vous).

## Points forts

- **Réseau centré sur le pare-feu** : une VM nftables relie quatre zones (home, infra, DMZ, tenants), tout est bloqué par défaut.
- **Un VLAN et un /24 par client**, isolés les uns des autres.
- **WebUI en deux parties** : un front Node/Express en DMZ et un back FastAPI dans le réseau privé, avec connexion Google.
- **Provisionnement GitOps** : la WebUI écrit l'état désiré dans un dépôt Git, un runner auto-hébergé l'applique avec OpenTofu.
- **Droits limités** : tokens Proxmox restreints, et brokers à commande imposée pour le réseau.
- **Secrets chiffrés** avec SOPS/age, état OpenTofu chiffré.
- **Exploitation** : accès WireGuard, Wake-on-LAN et VPN de secours via un PiKVM, onduleur, alertes mail, mises à jour de sécurité automatiques.
- **Deux environnements**, production et préproduction, sur le même hôte.

## Architecture

![Architecture : un pare-feu relie quatre zones isolées, les flèches numérotées montrent la création d'une VM](docs/images/architecture.svg)

## Captures d'écran

Prises sur une démo locale, avec des données inventées.

**Mes VM : liste et création**

![Liste des VM et formulaire de création](docs/images/webui-vms.png)

**Gestion d'une VM : toutes les options**

| Alimentation, console, ressources, sauvegardes | SSH, ports, domaines, suppression |
|---|---|
| ![Détails, alimentation, console, ressources et sauvegardes d'une VM](docs/images/webui-vm-1.png) | ![Accès SSH, ports publics, domaines web et suppression d'une VM](docs/images/webui-vm-2.png) |

**Compte et administration**

| Mon compte et quotas | Utilisateurs (admin) |
|---|---|
| ![Page de compte avec les quotas](docs/images/webui-account.png) | ![Liste des utilisateurs et quotas par défaut](docs/images/webui-users.png) |

## Machines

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

## Réseaux

| Zone | Plage | Détail |
|---|---|---|
| `home` | `192.168.50.0/24` | LAN derrière la box |
| `infra` | `10.110.0.0/24` | Réseau privé **fermé**, passerelle = `fw` |
| `dmz` | `10.130.0.0/16` | Services exposés, **segmentés par VLAN** (revproxy = VLAN 30, webui = VLAN 31) |
| `tenants` | `10.120.0.0/16` | Un `/24` + un VLAN **par client** (`10.120.<net_id>.0/24`) |
| `vpn_infra` | `10.109.0.0/24` | Tunnel WireGuard d'accès admin (UDP 51820) |
| `vpn_pikvm` | `10.108.0.0/24` | Tunnel WireGuard de secours (sur le PiKVM) |

## Sécurité (résumé)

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

## Lancer la plateforme chez vous

La plateforme utilise **deux dépôts**, et les vôtres doivent être **privés** : ils versionnent des secrets et un état chiffrés, et un runner GitHub Actions auto-hébergé ne doit pas être branché sur un dépôt public.

| Dépôt | Rôle |
|---|---|
| votre copie de celui-ci | Tout le code : machines, réseau, configuration, WebUI |
| `vps-tenants` | Seulement des données : VM demandées, comptes, état chiffré |

Le second n'est pas publié, car il contient de vraies données d'utilisateurs. Créez le vôtre à partir de [`examples/vps-tenants`](examples/vps-tenants) ; la WebUI et le runner le remplissent ensuite.

Il faut un hôte Proxmox VE dédié, un nom de domaine, une box où rediriger des ports, un compte GitHub et un client OAuth Google.

1. Mettre une copie de ce dépôt dans un nouveau dépôt privé : `deploy.sh` y récupère le code et y pousse l'état chiffré.
2. Créer le dépôt privé `vps-tenants` (branche `main`), avec une deploy key en écriture et un token pouvant y enregistrer un runner.
3. Remplacer les valeurs d'exemple dans `variables/env/prod.yml` et `variables/vars.yml` (IP, domaine, email admin, clés publiques, compte GitHub), et les URL du fournisseur DNS dans `ansible/roles/dyndns/defaults/main.yml` (API de type dyndns2 avec token).
4. Mettre sa clé publique age dans `.sops.yaml`, puis créer `variables/env/secrets.prod.sops.yml` à partir de `variables/secrets.example.yml` et le chiffrer.
5. **Vérifier les disques listés dans `ansible/roles/proxmox/defaults/main.yml` : ils sont effacés** pour créer les pools ZFS.
6. Lancer le playbook Proxmox, puis `bash deploy.sh`, et rediriger UDP 51820 et TCP 80/443 vers le pare-feu.

Étapes détaillées : [docs/DEPLOIEMENT.md](docs/DEPLOIEMENT.md). Le PiKVM, l'onduleur et le relais mail correspondent au matériel de l'auteur : à adapter ou retirer. Cette copie nettoyée n'a pas été redéployée de zéro, des ajustements sont à prévoir.

L'administrateur est l'adresse mise dans `admin_email`. Les autres ont besoin d'une invitation créée dans la WebUI. Ne donnez des comptes qu'à des personnes de confiance : c'est un projet de homelab, pas un service d'hébergement public durci.

## Organisation du dépôt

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

## Licence

[MIT](LICENSE), sauf le fichier noVNC inclus : voir [THIRD_PARTY.md](THIRD_PARTY.md).
