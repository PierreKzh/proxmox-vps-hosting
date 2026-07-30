# WebUI — pilotage des tenants

Application web où un utilisateur gère ses VM (créer, allumer/éteindre, ouvrir des
ports, publier un domaine) et où l'admin gère comptes et invitations. La WebUI **écrit
la spec** des tenants dans le repo `vps-tenants` (privé) ;
c'est le **runner** qui applique ensuite (cf. [ARCHITECTURE.md](ARCHITECTURE.md) §7).

## 1. Deux tiers

| Tier | Hôte | Stack | Rôle |
|---|---|---|---|
| **front** | `webui-front` (DMZ, VLAN 31) | Node/Express, server-rendered | Web, OAuth Google, sessions. **Exposé** via le revproxy (HTTPS). |
| **back** | `webui-back` (infra, non exposé) | Python/FastAPI | Données, SOPS, git (vps-tenants), allocations, actions Proxmox bornées. |

Le front ne joint **que** le back (API interne `:8000`) ; le pare-feu n'ouvre que ce
flux. Le back ne fait **aucun** admin Proxmox au-delà de son token de puissance borné.

## 2. Authentification & identité

- **OAuth Google** : le front lance le flux, mais l'**échange du code** (code → email
  vérifié) est fait par le **back** — le `client_secret` Google ne vit pas sur le tier
  exposé, et c'est le back qui établit l'email (`aud`/`iss`/`email_verified` vérifiés).
- **Création de compte** : réservée aux porteurs d'un **invite_token** valide (généré
  par un admin). Connexion d'un compte existant : sans invite.
- **Jeton de session signé back-only** : à la connexion, le back émet un jeton HMAC
  (`base64url({uid, exp}).sig`, clé `webui_session_token_secret` absente du front). Le
  front le présente en en-tête `X-Webui-Token` ; le back **dérive l'utilisateur du jeton
  vérifié** (jamais d'un en-tête de confiance). En plus, chaque appel porte le **secret
  partagé** `WEBUI_API_SECRET` (Authorization: Bearer) → défense en profondeur.
  - Conséquence : une RCE sur le front ne peut pas forger l'identité d'un compte
    arbitraire — au pire elle rejoue les jetons des **sessions actives**.
- **Rôle admin** : un **admin par défaut est codé** (`ops.ADMIN_EMAIL`, défaut
  `admin@example.com`, surchargeable par `WEBUI_ADMIN_EMAIL`) — cet email devient/reste
  admin **à la connexion, sans invite ni seed** (bootstrap garanti). Le role de **tous les
  autres** comptes vit dans `app-data.yml` (onglet Utilisateurs).

## 3. Données (repo vps-tenants)

Le back est le **seul writer**. Il maintient un clone git local et pousse en arrière-plan
(rebase + retry). Trois fichiers :

| Fichier | Chiffré ? | Lu par | Contenu |
|---|---|---|---|
| `tenants.yml` | non (clair) | runner + back | Spec déclarative des VM/forwards/proxy. **Pauvre en données sensibles** (le runner exposé la lit). |
| `app-data.yml` | **SOPS/age** | back uniquement | Comptes (email, role, tenant), invite_tokens. Le runner n'a **pas** la clé. |
| `audit-log.yml` | **SOPS/age** | back uniquement | Journal des actions sensibles (mêmes clés que app-data). |

Le mot de passe d'une VM (optionnel) est stocké **chiffré age** dans `tenants.yml`
(`password_enc`), déchiffrable par le **seul runner** au provisioning → jamais en clair.

## 4. Allocation

À la création d'un compte, le back alloue le **plus petit bloc libre** : un `net_id`
(→ subnet `10.120.<net_id>.0/24` + VLAN `1000+net_id` + `vmid_block` de 100), et un
`port_block` de 100 ports publics. `net_id` ∈ **3-250** (0/1/2 réservés : `10.120.0.0`
= adresse réseau du supernet, 1/2 marge). À la création d'une VM : `vmid` + IP « plus
petits libres » dans les blocs du tenant.

La **limite de ressources** est un **budget cumulé CPU/RAM/disque par tenant** (le
**nombre de VM est libre** — borné naturellement par le budget + le bloc de 100 vmid) ;
s'y ajoute une **rétention de sauvegardes** (nb d'archives conservées par VM). Ces limites,
plus les validations (OS du catalogue, noms/domaines/clés), sont vérifiées **côté serveur**
(jamais le front). Elles suivent **trois couches** : défaut global (env `WEBUI_VM_CONFIG`)
← override **global** éditable par l'admin (stocké dans `app-data`) ← override **par
tenant** (idem). L'admin gère défauts globaux et overrides dans l'onglet **Utilisateurs**
(fiche par compte) ; un client peut **redimensionner** sa VM (vCPU/RAM — appliqué au reboot
décidé par le client, jamais par le runner ; disque en hausse seule) dans la limite de son
budget.

## 5. Exposition & TLS

- Le **revproxy** termine le TLS de la WebUI : `:443` (stream SNI) → terminateur local
  `:8443` → front `:8080`. Cert **Let's Encrypt** (http-01 webroot) émis et renouvelé
  par le rôle `revproxy` (`certbot.timer`).
- Les **domaines tenant** s'exposent sur **80 et/ou 443, indépendamment** (au choix du
  client) : `:443` en **passthrough TLS** (SNI → VM ; le client termine le TLS et gère
  son certificat) ; `:80` en **relais HTTP** (Host → VM). Aucune redirection n'est
  imposée — la VM gère elle-même son défi Let's Encrypt (http-01 sur 80) et son éventuelle
  redirection vers https. Le **port backend** (côté VM) vaut 80/443 par défaut, mais est
  surchargeable (`http_port` / `https_port`) si le service écoute ailleurs.

## 6. Actions live (puissance & sauvegardes)

**Puissance** — allumer / éteindre / redémarrer une VM est **impératif** (effet immédiat) :
le back appelle l'API Proxmox avec son token **`WebuiPower`** (borné : power + audit, jamais
créer/détruire). L'état réel est relu par **polling Proxmox** (le front affiche
`running` / `stopped` / `en cours…`). L'alimentation n'est pas un état persisté.

**Sauvegardes** — même modèle : impératif via un **second token borné `WebuiBackup`**
(`VM.Backup` + `Datastore.Allocate` + `SDN.Use`, scopé pool tenant de l'env + storages +
bridges tenant — `SDN.Use` sert à réattacher la NIC à la restauration), état **relu en
direct** depuis le datastore de dumps — **jamais** de spec de backup dans `tenants.yml`.
- *Créer* : `vzdump` (mode snapshot, zstd) sur le datastore backup, avec purge atomique à
  `keep-last=N` (N = **rétention effective** du tenant, cf. §4). Manuel (bouton) **ou**
  **automatique hebdomadaire par VM** (opt-in : le client choisit *jour + heure* sur la page
  de la VM ; défaut = aucune). Un **timer systemd** réveille le back **chaque heure** et
  appelle l'endpoint interne `/internal/backup-sweep` (secret partagé, pas de jeton de
  session) ; le balayage sauvegarde **en-process** (verrou du store → aucun writer git
  concurrent) les VM dont le planning tombe sur l'heure courante (heure locale Europe/Paris).
  Le planning `{jour, heure}` par VM vit dans **`app-data`** (back-only, chiffré) — pas dans
  `tenants.yml` : c'est un réglage WebUI, pas une entrée de la spec que le runner applique.
- *Restaurer* : **en place** (`qmrestore --force`, même vmid) — rollback **destructif**, la
  VM doit être **arrêtée** et l'archive doit **appartenir** à ce vmid. Deux pièges connus,
  tous deux gérés/à connaître :
  - **Course avec le reconcile** : `qmrestore` détruit/réécrit brièvement la VM ; si le
    reconcile (timer 60 s) lance `tofu apply` pendant ce temps, il voit la VM absente et la
    **re-clone vierge → restauration écrasée**. Le reconcile porte donc une **garde**
    (`tenant-backup-in-progress`) : il **saute** son cycle tant qu'une VM tenant a un `lock`
    PVE de backup/restore ou qu'une tâche `qmrestore` est active.
  - **Appartenance au pool** : `qmrestore --force` réécrit la config de la VM et **la sort
    du pool** ; le token power (scopé au pool) ne la voit alors plus → la WebUI l'affiche
    « en création ». Le reconcile ne la ré-ajoute pas (`ignore_changes = [pool_id]`) → il
    faut **re-mettre la VM dans le pool** : `pvesh set /pools/<env>-tenants --vms <vmid>`.
  Restaurer la **propre** archive d'une VM est sûr : sa config = l'état désiré → au reconcile
  suivant `tofu` ne remplace rien (réaligne juste les tags en place, disque intact).
- *Supprimer* : purge d'une archive donnée (qui doit appartenir au vmid).

## 7. Déploiement & configuration

Rôles Ansible `webui_back` et `webui_front` (cf. [DEPLOIEMENT.md](DEPLOIEMENT.md)) :
```bash
bash deploy.sh webui-back --configure
bash deploy.sh webui-front --configure
```
Secrets (SOPS) : `webui_api_secret` (partagé front/back), `webui_session_secret`
(cookies front), `webui_session_token_secret` (**back-only**, signe les jetons),
`webui_google_client_secret` (**back-only**), `webui_age_key` (back, déchiffre app-data),
`webui_power_token` (back, actions de puissance Proxmox), `webui_backup_token` (back,
sauvegardes/restaurations Proxmox — rôle `WebuiBackup` borné). Le compte admin par défaut est semé à la
main dans `app-data.yml` (compte dormant), puis géré via l'onglet **Utilisateurs**.

## 8. Modules Python du back (`roles/webui_back/files/webui/`)

Découpage en couches (chacune testable seule) : **API** (main) → **métier** (ops) →
**calcul** (alloc) / **I/O** (store) ; + deux clients dédiés (pve, crypto).

| Module | Rôle |
|---|---|
| `main.py` | **API FastAPI** : routes HTTP, auth (bearer partagé + jeton de session signé via `current_uid`), échange OAuth Google (`/oauth/google`), audit des actions. Pas de logique métier (délègue à `ops`). |
| `ops.py` | **Logique métier** sur l'état `{tenants, app}` : login/signup, comptes & rôles, création/suppression/**redimensionnement** de VM, forwards, routes proxy, invites, **limites/quotas + rétention de sauvegardes** (défaut global + override par tenant), cibles du balayage de sauvegarde auto. Porte toutes les **validations** (noms, clés SSH, domaines, quotas) + contrôles de propriété/admin. Fonctions pures appelées dans `store.mutate`. |
| `alloc.py` | **Allocation « plus petit bloc libre »** (pur, sans I/O) : `net_id` + subnet/VLAN/`vmid_block`, `port_block`, `vmid`/IP d'une VM, ports publics. |
| `store.py` | **Persistance** : clone git local de vps-tenants, lecture/écriture YAML, chiffrement **SOPS/age** (app-data + audit-log), commit + **push en arrière-plan** (rebase+retry), verrou in-process, journal d'audit. Le back est le **seul writer**. |
| `pve.py` | **Client API Proxmox borné** : actions de puissance (start/shutdown/stop/reboot) + statut live via `WebuiPower` ; **sauvegardes** (vzdump/qmrestore/list/prune) via `WebuiBackup`. Stdlib seule (urllib). |
| `crypto.py` | **Chiffrement age** du mot de passe VM (recipient public) avant stockage dans `tenants.yml` — déchiffré par le seul runner. |
