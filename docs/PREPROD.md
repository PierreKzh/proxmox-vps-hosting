# Préproduction — environnement de staging complet

Environnement **preprod** pour développer/corriger la plateforme **sans toucher à la prod**
(clients réels). Preprod = **toutes les briques applicatives** (webui front/back, runner,
revproxy, pare-feu), **VM à l'identique** de la prod (même nombre, même code). **Pas** de
mail / dns / vpn (inutiles au dev applicatif). Preprod est **éphémère** : `deploy.sh --env
preprod` pour la monter, `--destroy` pour la rendre — pas une flotte parallèle 24/7.

Preprod **partage le PVE physique** avec la prod ; l'isolation vient des **valeurs**
(réseaux, pools, VLAN, vmid) et des **mécanismes** (workspace tofu, branche vps-tenants,
secrets par env), **jamais** d'un dossier de code dupliqué. Architecture prod →
[ARCHITECTURE.md](ARCHITECTURE.md) · déploiement → [DEPLOIEMENT.md](DEPLOIEMENT.md).

---

## 1. Principe directeur — un seul code, l'env est une **donnée**

**On ne duplique jamais l'arbre de code** (ni `ansible/`, ni `opentofu/`). Les rôles,
playbooks, `.tf`, la logique des `host_vars` sont **identiques** entre env (c'est ce qu'on
veut tester : le même code). Seule la **donnée qui varie** est externalisée ; l'**isolation
d'état** se fait par mécanisme, pas par dossier. La variation vit à **quatre** endroits :

| Ce qui varie | Où | Mécanisme |
|---|---|---|
| **Valeurs** (IP, subnets, VLAN, vmid, `public_host`, label runner, pool…) | `variables/env/{prod,preprod}.yml` | overlay mergé (shallow) |
| **État OpenTofu** | même dossier `opentofu/` | **workspace par env** (`prod`/`preprod`) — state chiffré sous `terraform.tfstate.d/<env>/` |
| **Données tenant** | même repo `vps-tenants` | **branche** `preprod` (`WEBUI_BRANCH` / `tenants_branch`) |
| **Secrets** | `variables/env/secrets.preprod.sops.yml` | fichier séparé, **valeurs 100 % distinctes**, clé age dédiée |

> Le merge (Tofu `merge()` + Ansible extra-vars) est **shallow** : il remplace les clés de
> 1er niveau, il ne fusionne pas en profondeur. Donc **tout bloc top-level qui a le moindre
> enfant variable part ENTIER dans l'overlay** (ses enfants partagés y sont redupliqués —
> coût minime). Ex. `machines`, `networks`, `webui` sont des blocs entiers dans l'overlay.

## 2. Ce qui est BASE (partagé) vs OVERLAY (par env)

- **BASE** (`variables/vars.yml`, env-agnostique) : `bridges`, `admin_ssh_pubkey`,
  `tenant_token_role`, `tenant_token_disk_datastore`, `tenant_token_bridges`,
  `tenant_templates_clone_role`, `tenant_templates` (catalogue d'OS), `tenant_scopes`
  (énumère prod + preprod : `prefix`/`pool`/`secrets_file` par env).
- **OVERLAY** (`variables/env/<env>.yml`) : `env`, `vmid_offset`, `expose_public`,
  `tenants_branch`, `secrets_file`, `machines`/`networks`/`webui` (blocs entiers),
  `runner_github` (label diffère), `runner_broker_pubkey`, **`tenant_token_pool`**
  (`prod-tenants` / `preprod-tenants`), **`tenant_token_user`** (`prod-tenants@pve` /
  `preprod-tenants@pve`), `password_age_recipient`.
- **Ansible identique** : tous les `roles/` et `playbooks/`, la logique des `host_vars`
  (les `exposed_flows`/`exposed_nat` en `{{ networks.* }}`/`{{ machines.* }}` se résolvent
  seuls sur les IP preprod), `group_vars/all.yml` (symlink → base). **Un seul inventaire.**
  Membership : preprod ne déploie que **5 hôtes** (fw, runner, revproxy, webui_front/back) —
  `playbooks/preprod.yml` (sans `proxmox.yml` ni vpn/ddns/mail/pikvm).

## 3. Secrets — fichier séparé, clé age propre

`variables/env/secrets.preprod.sops.yml` (versionné, chiffré) : **aucune valeur partagée**
avec la prod (api/session/token secrets, power/backup/console tokens, broker keys,
`tofu_state_passphrase`, mots de passe cloud-init…) → tous régénérés. `webui_age_key` est
elle-même une clé age : preprod a **sa propre paire** → la branche `preprod` de vps-tenants
chiffre son `app-data`/`audit-log` vers le **recipient preprod** (fuite preprod ⇏ prod).
`.sops.yaml` porte une règle `creation_rules` par chemin. `deploy.sh --env preprod` charge
ce fichier (Tofu + passphrase de state).

## 4. Plan des réseaux preprod (offsets)

Preprod **crée SON bridge** par zone (isolation L2 native, pas de VLAN inter-env requis) et
ride les mêmes rôles. Sous-interfaces du fw preprod retirées au `--destroy`.

| Zone | Prod | Preprod |
|---|---|---|
| fw côté home | `192.168.50.152` | `192.168.50.153` |
| infra | `10.110.0.0/24` (vmbr1) | `10.111.0.0/24` (vmbr4) |
| dmz revproxy | VLAN 30, `10.130.0.0/24` (vmbr2) | VLAN 40, `10.131.0.0/24` (vmbr5) |
| dmz webui | VLAN 31, `10.130.1.0/24` | VLAN 41, `10.131.1.0/24` |
| tenants | `vlan_base 1000`, `10.120.0.0/16` (vmbr3) | `vlan_base 2000`, `10.121.0.0/16` (vmbr6) |
| VMID plateforme | 200-208 | +100 → 300-308 (`vmid_offset: 100`) |
| tenants `vmid_base` | 10000 | 20000 |

Ex. tenant preprod `net_id=3` → `10.121.3.0/24` / VLAN 2003 / vmid **20300** / pool
`preprod-tenants` (vs prod `10.120.3.0/24` / VLAN 1003 / 10300 / pool `prod-tenants`).

## 5. Scope PVE — déclaré par le rôle `proxmox`, per-env

Le PVE étant partagé, sa conf de scope est de la **foundation** : le **rôle proxmox**
(prod-run, sur le PVE, sans delegate) **boucle sur `tenant_scopes`** et déclare **côte à
côte**, pour chaque env : pool + user + ACL + **tous les tokens** (provision runner + webui
power/backup/console) + **templates**. Tout est **suffixé/préfixé par l'env** pour distinguer
prod et preprod sur le PVE partagé :

- Pool : `preprod-tenants` · users : `preprod-tenants@pve`, `preprod-webui-{power,backup,console}@pve`.
- Templates : `tmpl-preprod-debian-13` (vmid **9100**), `tmpl-preprod-ubuntu-2404` (**9101**)
  — distincts des prod `tmpl-prod-*` (9000/9001). Le tofu du runner découvre l'os par
  `replace(name, "tmpl-${env}-", "")` (`_catalog.tf`) → `os: debian-13` résout au bon vmid.
- Tokens : **mint + écriture auto dans SOPS** (delegate localhost), poussés par `deploy.sh`.
  Users préfixés → aucune collision de token entre env.

## 6. Accès à la preprod — **le point qui piège**

Preprod n'est **PAS exposée sur Internet** (`expose_public: false`) : le fw preprod prend une
IP **sur le home** (`192.168.50.153`), et **il n'y a pas de VM VPN preprod**. L'accès se fait
donc **depuis le réseau home**, en direct :

- **Nom** : `preprod.cloud.example.com` doit résoudre vers **`192.168.50.153`**
  (enregistrement **DNS** `A 192.168.50.153`, une fois). Un nom est **inévitable** (OAuth
  refuse une IP brute + le cert a un CN).
- **Certificat AUTO-SIGNÉ** (pas de Let's Encrypt sans exposition publique) : `issuer =
  subject = preprod.cloud.example.com`. Le navigateur affiche un **avertissement de
  sécurité** → il faut **l'accepter** (Avancé → Continuer). *C'est la cause n°1 du « pas
  d'app web ».*
- **DNS rebinding** : certains résolveurs/box **filtrent** un nom public qui pointe une IP
  privée. Si ton navigateur n'atteint pas `.153`, repli : entrée `hosts`
  (`192.168.50.153  preprod.cloud.example.com`) ou DNS local.
- **SSH admin** : depuis le home tu joins `192.168.50.153` en direct puis **rebondis**
  (ProxyJump) vers les hôtes infra/DMZ preprod. Rien à ajouter côté prod.
- **Login Google** : le client OAuth **preprod** doit déclarer l'URI de redirection
  `https://preprod.cloud.example.com/auth/google/callback`, sinon la page `/login`
  s'affiche mais la connexion est refusée.

## 7. Déployer / détruire

```bash
bash deploy.sh --env preprod              # apply + configure des 5 briques app
bash deploy.sh webui-back --env preprod --configure   # une brique
bash deploy.sh --env preprod --destroy    # rend la preprod (VM + sous-interfaces fw)
```
Le rôle `proxmox` n'est **pas** joué par `preprod.yml` (le scope preprod est déclaré au run
prod du rôle proxmox, cf. §5). Un `--destroy` preprod fait aussi le teardown du scope preprod
(users/tokens/templates preprod) via `proxmox_delete.yml` — **jamais** les VM tenant.

## 8. Garde-fous

1. **Pools ZFS / datastores = foundation PARTAGÉE** (créés au run prod du rôle proxmox) :
   preprod ne les crée/efface jamais. Preprod crée en revanche SES **bridges** (vmbr4/5/6)
   via tofu (isolation L2 native, pas de VLAN inter-env requis).
2. `deploy.sh --env preprod` **saute** `proxmox.yml`.
3. `prune_orphan_disks` : preprod purge la plage **300-399** (pas 200-299).
4. Merge **shallow** : blocs entiers dans l'overlay (§1).

## 9. Pièges connus (preprod)

- **« Pas d'app web »** = presque toujours le **cert auto-signé à accepter** (§6) ou le
  **DNS rebinding**. Vérifie d'abord que le stack répond : `curl -k --resolve
  preprod.cloud.example.com:443:192.168.50.153 https://preprod.cloud.example.com/` doit
  renvoyer `302 → /login`.
- **`cloud.example.com` (sans `preprod.`) = la PROD.** Preprod = `preprod.cloud.example.com`
  en direct sur `192.168.50.153`.
- **Changer `vmid_base` renumérote = DÉTRUIT les VM tenant existantes** (cf.
  [DEPLOIEMENT.md](DEPLOIEMENT.md) § Pièges) : à ne faire que sur un env vide.
- **Restauration** : mêmes pièges qu'en prod (course reconcile + sortie de pool) — cf.
  [WEBUI.md](WEBUI.md) §6.

## 10. Setup one-time (hors repo, à faire une fois)

1. **`variables/env/secrets.preprod.sops.yml`** : tous secrets régénérés (§3) — dont les
   paires age/broker preprod, avec les **pubkeys** reportées dans `preprod.yml`.
2. **vps-tenants** : branche `preprod` (jeu de tenants vide) + **deploy key preprod** ajoutée
   (Settings → Deploy keys, write access).
3. **DNS** : `preprod.cloud.example.com A 192.168.50.153` (§6).
4. **OAuth** : client preprod + URI `https://preprod.cloud.example.com/auth/google/callback`
   → `google_client_id` (overlay) + `webui_google_client_secret` (secrets preprod).

## 11. Ce que ça NE duplique jamais
PVE · les deux repos GitHub · `roles/` · `playbooks/` · `*.tf` · `host_vars` · `group_vars` ·
foundation · l'inventaire.
