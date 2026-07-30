# Déploiement

Mettre en route (ou reconstruire) la plateforme sur un Proxmox vierge. Architecture →
[ARCHITECTURE.md](ARCHITECTURE.md) · exploitation → [EXPLOITATION.md](EXPLOITATION.md).

## Modèle de travail

- **Un seul dossier** : on **édite côté Windows** (`C:\Users\you\Documents\proxmox-vps-hosting`)
  et on **exécute depuis WSL** sur ce même dossier via `/mnt/c/...` — pas de copie ext4,
  édition / git / exécution voient les mêmes fichiers.
- **git sous WSL** : le symlink `ansible/inventory/group_vars/all.yml` (→ `variables/vars.yml`)
  n'est pas indexé par le git Windows ; fais les commits depuis WSL.
- **Deux outils** : **OpenTofu** crée les machines (VM/LXC) et le réseau ; **Ansible** les
  configure. `deploy.sh` enchaîne les deux.
- **Source de vérité** : `variables/vars.yml` (BASE claire, env-agnostique) + l'overlay
  `variables/env/<env>.yml` (valeurs qui varient) et les secrets `variables/env/secrets.<env>.sops.yml`
  (chiffrés SOPS, par env). Vus par les deux outils (OpenTofu via `_shared.tf`, Ansible via
  le symlink `group_vars/all.yml` + `-e @env/<env>.yml`).

---

## Prérequis matériel — BIOS/UEFI du serveur (une fois)

Avant d'installer Proxmox sur le métal :
- **Virtualisation** : activer **VT-x / AMD-V** (+ **VT-d / IOMMU** si passthrough).
- **Wake-on-LAN** : activer le réveil par la carte réseau (pour que le PiKVM rallume le PVE).
- **Pas de pause au boot** : « Halt On → No Errors » (un serveur sans clavier ne doit pas
  rester bloqué sur une erreur POST).
- **Reprise secteur** : « Restore on AC Power Loss → **Power On** » (PAS *Last State* :
  NUT éteint le serveur avant la coupure onduleur, *Last State* le laisserait éteint au
  retour du courant).

---

## Prérequis — poste de contrôle (une fois)

Sous **PowerShell** : `wsl --install -d Ubuntu`. Puis dans **Ubuntu (WSL)** :
```bash
sudo apt update && sudo apt install -y ansible age
# OpenTofu :
curl -fsSL https://get.opentofu.org/install-opentofu.sh | sudo bash -s -- --install-method deb
# SOPS :
curl -fsSL https://github.com/getsops/sops/releases/download/v3.9.4/sops-v3.9.4.linux.amd64 \
  -o /tmp/sops && sudo install /tmp/sops /usr/local/bin/sops
# Collections Ansible (dont community.sops) :
ansible-galaxy collection install -r /mnt/c/Users/you/Documents/proxmox-vps-hosting/ansible/requirements.yml
```

**Clé SSH d'administration** (sans passphrase ; utilisée par Ansible ET le provider
OpenTofu) :
```bash
ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519        # si absente
cat ~/.ssh/id_ed25519.pub   # → variables/vars.yml (admin_ssh_pubkey)
```
> Sauvegarde la clé **privée** dans KeePass.

**Accès git (HTTPS, fine-grained PAT)** — `git push` du state plateforme (proxmox-vps-hosting) et
de la spec tenant (vps-tenants). Token avec *Contents: Read and write* sur les deux repos,
posé dans `~/.netrc` (WSL, chmod 600) :
```bash
printf 'machine github.com login your-github-user password <PAT>\n' > ~/.netrc && chmod 600 ~/.netrc
git remote set-url origin https://github.com/your-github-user/proxmox-vps-hosting.git
```

---

## Dépôt des locataires (`vps-tenants`) — avant le 1er déploiement

La WebUI et le runner lisent et écrivent leurs données dans un **second dépôt privé** :

1. Créer un dépôt GitHub **privé** `vps-tenants` et y pousser le contenu de
   [`examples/vps-tenants/`](../examples/vps-tenants) sur la branche `main`.
2. Générer une clé (`ssh-keygen -t ed25519 -f tenants-deploy -N ''`) : la publique dans
   *Settings > Deploy keys* avec **Allow write access**, la privée dans `tenants_deploy_key`.
3. Créer un PAT limité à ce dépôt (*Administration: Read and write*) → `runner_registration`.
4. Renseigner `runner_github.owner` et `.repo` dans `variables/env/prod.yml`.

Le workflow, les comptes chiffrés et l'état OpenTofu y sont ajoutés automatiquement.

---

## Secrets (SOPS) — avant le 1er déploiement

Les secrets sont **par environnement** : `variables/env/secrets.prod.sops.yml` et
`variables/env/secrets.preprod.sops.yml` (valeurs **100 % distinctes** ; `.sops.yaml`
porte une règle `creation_rules` par chemin). Créer celui de la prod :
```bash
# Clé age (clé PRIVÉE → SAUVEGARDER dans KeePass) :
mkdir -p ~/.config/sops/age && age-keygen -o ~/.config/sops/age/keys.txt
# → mettre la clé PUBLIQUE affichée dans .sops.yaml (racine du repo)
# Remplir puis chiffrer les secrets de PROD :
cd /mnt/c/Users/you/Documents/proxmox-vps-hosting
cp variables/secrets.example.yml variables/env/secrets.prod.sops.yml   # remplir toutes les valeurs
sops -e -i variables/env/secrets.prod.sops.yml                          # chiffre en place
```
Éditer un secret ensuite : `sops variables/env/secrets.prod.sops.yml`. La clé age doit être
présente sur tout poste qui déploie. Pour la **preprod** : même fichier `secrets.preprod.sops.yml`,
**valeurs régénérées** (jamais partagées) — cf. [PREPROD.md](PREPROD.md).

> ⚠️ **Disques ZFS du PVE — DESTRUCTIF.** Le rôle `proxmox` crée les pools sur les disques
> de `roles/proxmox/defaults/main.yml` (`proxmox_pool_vm_disks` / `_backup_disks`, par
> défaut `sda/sdb/sdc`) et **les efface**. Avant le 1er run, sur le PVE :
> `lsblk -o NAME,SIZE,FSTYPE,MOUNTPOINT,SERIAL` — un garde-fou refuse tout disque monté.

---

## Premier déploiement (PVE vierge)

Le PVE n'est pas créé par OpenTofu (c'est l'hôte). L'ordre de **bootstrap** compte : les
VM ont besoin du datastore `vm-storage` (créé par le rôle `proxmox`) **et** des bridges
(créés par OpenTofu). Tout est idempotent → si une étape devance une dépendance, on
relance, ça converge.

1. **Installer Proxmox VE** sur le métal (réseau home, IP `192.168.50.150`).
2. **Premier accès SSH au PVE** : injecter la clé d'admin (mot de passe root, une fois) :
   ```bash
   ssh-copy-id -i ~/.ssh/id_ed25519.pub root@192.168.50.150
   ```
3. **Configurer le PVE** (pools ZFS, datastores, dépôts, templates, tokens) :
   ```bash
   cd /mnt/c/Users/you/Documents/proxmox-vps-hosting/ansible
   ANSIBLE_CONFIG="$PWD/ansible.cfg" ansible-playbook playbooks/proxmox.yml -e @../variables/env/prod.yml
   ```
   > **Seeding des tokens (automatique — plus de copier-coller).** Le rôle proxmox **mint**
   > les tokens Proxmox (provision runner + webui power/backup/console) via `pveum` — tu ne
   > touches PAS l'UI web. Le secret est **écrit automatiquement dans le SOPS de l'env**
   > (`sops set`, en delegate localhost) et **poussé par `deploy.sh`** (comme le state tofu).
   > **En une seule passe** : chaque playbook **recharge SOPS** dans ses `pre_tasks`, et
   > `proxmox` tourne **avant** `runner`/`webui-back` dans `prod.yml` → les consommateurs
   > prennent le token frais dans le même run (pas besoin de relancer). Un token déjà présent
   > n'est **pas re-minté** (secret non récupérable) : pour en régénérer un, `pveum user token
   > remove <user> <id>` puis relance. Le PVE étant partagé, `proxmox` déclare AUSSI le scope
   > + les tokens de la **preprod** (users préfixés `preprod-…@pve`). Cf. [PREPROD.md](PREPROD.md).
4. **Déployer la plateforme** (réseau + VM via OpenTofu, puis configuration Ansible) :
   ```bash
   cd /mnt/c/Users/you/Documents/proxmox-vps-hosting
   bash deploy.sh            # = tofu apply (tout) + ansible prod.yml + push du state chiffré
   ```
   Si le tout premier `tofu apply` échoue sur une dépendance (bridge/datastore pas encore
   là), relance `bash deploy.sh` : OpenTofu et Ansible étant idempotents, le 2ᵉ passage
   converge.
5. **Côté box** : rediriger **UDP 51820** (WireGuard) et **TCP 80/443** vers `fw`
   (`192.168.50.152`). Rien d'autre n'est exposé.

> `pve` et `pikvm` ne sont pas gérés par OpenTofu (réinstallation manuelle). Le `pikvm`
> se configure par `ansible-playbook playbooks/pikvm.yml --ask-pass` au **1er run**
> (mot de passe root du PiKVM, défaut usine `root` ; le rôle dépose ensuite la clé et
> coupe l'auth par mot de passe → runs suivants par clé, sans `--ask-pass`). Le rootfs
> read-only est remonté rw le temps du run par le playbook, et le tmp Ansible pointe
> sur `/tmp` (tmpfs) via `ansible_remote_tmp` (host_vars).

---

## Déploiements suivants — `deploy.sh`

```bash
bash deploy.sh [cible] [actions] [--no-pull] [--no-push]
```

**Cibles** : `all` (défaut) · `fw` `vpn` `ddns` `mail` `runner` `revproxy` `webui-back`
`webui-front`.
**Actions** (défaut si aucune : `--build --configure`) :

| Action | Effet |
|---|---|
| `--build` | `tofu apply` (crée / met à jour) |
| `--configure` | `ansible-playbook` (configure) |
| `--destroy` | `tofu destroy` **+ teardown du scope PVE** (`proxmox_delete.yml` : users/tokens/templates de l'env ; les **VM tenant ne sont JAMAIS détruites** — domaine du tofu runner) |
| `--rebuild` | machine : `tofu -replace` + reconfig · `all` : destroy + apply + configure |
| `--no-pull` / `--no-push` | ne pas `git pull` avant / ne pas pousser le state après |

```bash
bash deploy.sh                        # toute la plateforme (build + configure)
bash deploy.sh webui-front --configure  # rejoue juste la config d'une machine
bash deploy.sh fw --rebuild           # recrée la VM fw puis la reconfigure
bash deploy.sh revproxy               # build + configure du reverse-proxy
```

`deploy.sh` exporte la passphrase du state (SOPS), purge les host keys SSH des machines
(re)créées, attend un SSH stable, lance tofu puis Ansible, et **committe/pousse le state
chiffré**. Aucun prompt (SSH par clé, sudo via `ansible_become_password` lu dans SOPS).

---

## État OpenTofu — chiffré et versionné

`opentofu/terraform.tfstate` est **chiffré au repos** (OpenTofu natif PBKDF2 → AES-GCM,
`_encryption.tf`) → **versionné dans git**. Aucun secret en clair. Un nouveau poste
récupère l'état par `git clone`, rien à transporter.

- **Passphrase** : `variables/env/secrets.<env>.sops.yml` → `tofu_state_passphrase` (une par env). ⚠️ **À
  SAUVEGARDER dans KeePass** : sans elle, l'état est illisible.
- **Homelab solo** : pas de verrou → un seul `apply` à la fois ; un state chiffré ne se
  merge pas → `git pull` avant chaque déploiement (fait par `deploy.sh` sauf `--no-pull`).

À la main : `export TF_VAR_state_passphrase="$(sops -d --extract '["tofu_state_passphrase"]' variables/env/secrets.prod.sops.yml)"` puis `tofu -chdir=opentofu workspace select prod && tofu -chdir=opentofu plan`.

---

## Nouveau poste de contrôle (après `git clone`)

1. Clé **age** en place (`~/.config/sops/age/keys.txt`) — déchiffre les secrets et la
   passphrase du state.
2. `~/.netrc` (PAT) + remote en HTTPS.
3. Le state chiffré est **déjà dans le repo cloné** → `bash deploy.sh` pilote directement.

---

## Pièges connus (retours d'expérience)

Points sur lesquels on a réellement galéré — à garder en tête.

- **`--rebuild` et les hôtes DMZ/tenants.** Un hôte DMZ (`10.130`/`10.131`) ou tenant
  (`10.120`/`10.121`) est **injoignable en SSH tant qu'Ansible n'a pas configuré le fw**
  (sous-interfaces VLAN de zone + reboot `net.ifnames=0` qui renomme `ens*`→`eth2/eth3`).
  Les pré-attendre = **deadlock** puis timeout 10 min (typiquement sur le revproxy).
  `deploy.sh --rebuild` ne pré-attend donc **que le fw + les hôtes infra** ; Ansible
  configure le fw **en premier** (`prod.yml`), puis atteint chaque hôte DMZ/tenant dans sa
  propre play. Si un vieux run bloque : `Ctrl-C` puis `deploy.sh --env <env> --configure`
  (n'attend que le fw).
- **Cert Let's Encrypt du revproxy → 404.** nginx doit **recharger sa conf avant certbot**
  (le rôle fait un `flush_handlers` juste avant l'émission). Sinon nginx sert encore le
  **site apt par défaut** (`/var/www/html`) et le challenge http-01 renvoie 404. ⚠️ Limite
  LE = **5 échecs de validation / heure / domaine** : si tu rebuild en boucle, attends ~1 h.
- **Changer le label (ou le nom) du runner = REBUILD de la VM runner.** Ansible est
  *install-only* : `config.sh` ne se relance pas sur une VM déjà enregistrée (`.runner`
  présent). `deploy.sh runner --env <env> --rebuild` recrée la VM → réenregistrement avec
  les nouveaux labels + republication de `ci.yml`. (Un simple `--configure` ne suffit pas.)
- **Renommer un objet de scope (pool/user, préfixe d'env) = migration.** Les nouveaux
  objets sont créés, mais les VM tenant **existantes** restent dans l'**ancien** pool → les
  tokens (provision/power/backup) ne les voient plus (reconcile en échec, VM « en création »
  dans la WebUI). Remède : déplacer les VM (`pvesh set /pools/<nouveau> --vms <vmids>`) ou
  recréer le scope. Sur un env neuf, aucun souci.
- **Changer `networks.tenants.vmid_base` = renumérote = DÉTRUIT les VM tenant existantes.**
  Leur vmid change → tofu destroy+recreate **vierge** ; les vzdump restent accrochés à
  l'**ancien** vmid (orphelins). Footgun destructif sur un PVE déjà peuplé.
- **Restauration d'une VM** (`qmrestore`) : cf. [WEBUI.md](WEBUI.md) §6 — course avec le
  reconcile (garde `tenant-backup-in-progress`) **et** `qmrestore` **sort la VM du pool**
  (elle repasse « en création » tant qu'elle n'est pas ré-ajoutée : `pvesh set
  /pools/<env>-tenants --vms <vmid>`).
- **Piège mesure disque** : `qemu-img info` affiche `disk size: 0 B` sur un **zvol ZFS**
  (bloc brut, non mesurable) — ce n'est **pas** un signe de disque vide. Fiable :
  `zfs list -o used,referenced <zvol>` (ou la date de création du zvol).

---

## Dépannage rapide

| Symptôme | Cause | Solution |
|---|---|---|
| `tofu` veut tout recréer (« already exists ») | state absent / pas `git pull` | exécuter dans le repo à jour (le state chiffré y est versionné) |
| `tofu` : « Failed to request input … `state_passphrase` » | passphrase non exportée | faite par `deploy.sh` ; sinon exporter `TF_VAR_state_passphrase` (cf. ci-dessus) |
| `qmcreate ... dataset already exists` | disque cloud-init orphelin (create planté avant) | `deploy.sh` purge les datasets orphelins 200-299 sans VM avant l'apply |
| `Missing sudo password` (Ansible) | mdp sudo absent | vérifier `*_password` dans `env/secrets.<env>.sops.yml` (`sops -d`) |
| `... is undefined` (firewall_password…) | clé age absente / secrets non déchiffrés | clé `~/.config/sops/age/keys.txt` présente ; `community.sops` installée |
| `ansible.cfg` ignoré | dossier world-writable (`/mnt/c`) | `export ANSIBLE_CONFIG=.../ansible/ansible.cfg` (fait par `deploy.sh`) |
| Host key SSH changé (ssh manuel) | VM recréée | `ssh-keygen -R <ip>` (fait par `deploy.sh`) |
