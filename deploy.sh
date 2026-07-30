#!/usr/bin/env bash
# ===========================================================================
# Déploiement de la PLATEFORME (state OpenTofu UNIQUE + Ansible) — à lancer
# depuis WSL (le repo s'exécute sur /mnt/c ; git sous WSL).
#
#   bash deploy.sh [cible] [--env prod|preprod] [--build] [--destroy] [--configure] [--rebuild] [--no-pull]
#
#   Autour de tofu, le state chiffré (opentofu/terraform.tfstate.d/<env>/) est
#   synchronisé avec git : « git pull --ff-only » AVANT, commit + push du state APRÈS.
#   --no-pull / --no-push pour désactiver l'un ou l'autre.
#
#   --env (défaut: prod) : choisit l'overlay variables/env/<env>.yml (machines,
#     networks, webui…), le fichier secrets, le WORKSPACE tofu et le fichier de
#     state. preprod = staging éphémère (5 briques app ; pas vpn/ddns/mail). Le
#     rôle proxmox y pose SON scope PVE (create) sans re-poser le node fixe (idempotent) ;
#     le teardown du scope (proxmox_delete.yml) tourne au --destroy. Voir docs/PREPROD.md.
#
#   cible (défaut: all) :
#     all                      toute la plateforme (preprod : les 5 briques app)
#     fw | vpn | ddns | mail | runner | revproxy   une seule machine
#
#   actions (défaut si aucune : --build --configure) :
#     --build       tofu apply (crée/met à jour)
#     --destroy     tofu destroy (supprime)
#     --configure   ansible (configure)
#     --rebuild     = --destroy --build --configure (machine : -replace ; recréée + reconfigurée)
#
#   Exemples :
#     bash deploy.sh                      # build + configure, tout
#     bash deploy.sh mail                 # build + configure du relais mail
#     bash deploy.sh fw --rebuild         # recrée le pare-feu + reconfigure
#     bash deploy.sh --destroy            # détruit toute la plateforme
#     bash deploy.sh runner --build       # tofu seul pour le runner
#
# Un SEUL state OpenTofu (opentofu/, chiffré). pve/pikvm ne sont pas gérés par tofu.
# ===========================================================================
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TOFU_DIR="$REPO/opentofu"
# Environnement (prod|preprod, --env). Fixe l'overlay variables/env/<env>.yml
# (où vivent machines/networks/…), le fichier secrets, le workspace et le state.
# Défaut prod ; ENV_FILE recalculé après le parsing des arguments.
ENV=prod
ENV_FILE="$REPO/variables/env/$ENV.yml"

# Cible deploy -> ressource tofu / clé machine (vars.yml) / playbook.
declare -A ADDR MKEY PB
ADDR[fw]='proxmox_virtual_environment_vm.firewall';      MKEY[fw]=fw;        PB[fw]=firewall.yml
ADDR[vpn]='proxmox_virtual_environment_vm.vpn';          MKEY[vpn]=vpn_infra; PB[vpn]=vpn_infra.yml
ADDR[ddns]='proxmox_virtual_environment_container.ddns'; MKEY[ddns]=ddns;    PB[ddns]=ddns.yml
ADDR[mail]='proxmox_virtual_environment_container.mail'; MKEY[mail]=mail;    PB[mail]=mail.yml
ADDR[runner]='proxmox_virtual_environment_vm.runner';    MKEY[runner]=runner; PB[runner]=runner.yml
ADDR[revproxy]='proxmox_virtual_environment_vm.revproxy'; MKEY[revproxy]=revproxy; PB[revproxy]=revproxy.yml
ADDR[webui-back]='proxmox_virtual_environment_vm.webui_back'; MKEY[webui-back]=webui_back; PB[webui-back]=webui_back.yml
ADDR[webui-front]='proxmox_virtual_environment_vm.webui_front'; MKEY[webui-front]=webui_front; PB[webui-front]=webui_front.yml

# IP / user d'une machine, lus depuis l'overlay d'env (où vit la clé 'machines').
machine_ip()   { python3 -c "import yaml,sys; print(yaml.safe_load(open('$ENV_FILE'))['machines'][sys.argv[1]]['host'])" "$1"; }
machine_user() { python3 -c "import yaml,sys; print(yaml.safe_load(open('$ENV_FILE'))['machines'][sys.argv[1]]['user'])" "$1"; }

TARGET=all
DO_BUILD=0; DO_DESTROY=0; DO_CONFIGURE=0; REBUILD=0; EXPLICIT=0; NO_PULL=0; NO_PUSH=0
while [ $# -gt 0 ]; do
  case "$1" in
    --build)     DO_BUILD=1; EXPLICIT=1 ;;
    --destroy)   DO_DESTROY=1; EXPLICIT=1 ;;
    --configure) DO_CONFIGURE=1; EXPLICIT=1 ;;
    --rebuild)   DO_DESTROY=1; DO_BUILD=1; DO_CONFIGURE=1; REBUILD=1; EXPLICIT=1 ;;
    --no-pull)   NO_PULL=1 ;;
    --no-push)   NO_PUSH=1 ;;
    --env)       shift; ENV="${1:?--env attend une valeur : prod|preprod}" ;;
    --env=*)     ENV="${1#--env=}" ;;
    all|fw|vpn|ddns|mail|runner|revproxy|webui-back|webui-front) TARGET="$1" ;;
    *) echo "argument inconnu : $1" >&2
       echo "cibles : all | fw | vpn | ddns | mail | runner | revproxy | webui-back | webui-front" >&2
       echo "actions : --build --destroy --configure --rebuild   (--env prod|preprod --no-pull --no-push)" >&2
       exit 2 ;;
  esac
  shift
done
# Défaut (aucune action explicite) : build + configure.
[ "$EXPLICIT" = 0 ] && { DO_BUILD=1; DO_CONFIGURE=1; }

# --- Résolution de l'environnement ------------------------------------------
case "$ENV" in prod|preprod) ;; *) echo "env inconnu : $ENV (attendu : prod|preprod)" >&2; exit 2 ;; esac
ENV_FILE="$REPO/variables/env/$ENV.yml"
[ -f "$ENV_FILE" ] || { echo "overlay manquant : $ENV_FILE" >&2; exit 2; }
# Secrets par env : variables/env/secrets.<env>.sops.yml (une clé age distincte par env, cf. .sops.yml).
SECRETS_FILE="$REPO/variables/env/secrets.$ENV.sops.yml"
# Workspace tofu = NOM DE L'ENV (prod, preprod) -> states isolés et SYMÉTRIQUES, chacun
# sous terraform.tfstate.d/<env>/. Chiffré par _encryption.tf. Le workspace « default »
# de tofu n'est plus utilisé (prod a son propre workspace « prod »).
WORKSPACE="$ENV"
STATE_PATH="opentofu/terraform.tfstate.d/$WORKSPACE/terraform.tfstate"
# var.env pour tofu (choisit l'overlay + le fichier secrets côté _shared.tf).
export TF_VAR_env="$ENV"
# Hôtes de la cible « all » : prod = toute la plateforme ; preprod = 5 briques app
# (vpn/ddns/mail sont prod-only). Ordre = ordre de démarrage / d'attente SSH.
ALL_HOSTS=(fw vpn ddns mail runner revproxy webui-back webui-front)
APP_HOSTS=(fw runner revproxy webui-back webui-front)
HOSTS=("${ALL_HOSTS[@]}"); [ "$ENV" != prod ] && HOSTS=("${APP_HOSTS[@]}")
# Playbook « all » par env : <env>.yml (prod.yml = plateforme complète ; preprod.yml
# = sous-ensemble app). Un seul schéma de nommage, symétrique.
SITE_PB="$ENV.yml"
echo "==> environnement : $ENV (workspace=$WORKSPACE, overlay=${ENV_FILE##*/}, secrets=${SECRETS_FILE##*/})"

load_passphrase() {
  export TF_VAR_state_passphrase="$(sops -d --extract '["tofu_state_passphrase"]' "$SECRETS_FILE")"
}
# Après un (re)build, la clé d'hôte SSH change -> on purge l'entrée known_hosts pour
# éviter le « REMOTE HOST IDENTIFICATION HAS CHANGED » à la reconnexion. On nettoie
# CÔTÉ WSL *et* côté Windows (on se reconnecte souvent depuis Windows, known_hosts
# distinct), déduit du chemin du repo (/mnt/<x>/Users/<user>/...).
KNOWN_HOSTS=("$HOME/.ssh/known_hosts")
case "$REPO" in
  /mnt/[a-z]/Users/*)
    KNOWN_HOSTS+=("$(printf '%s\n' "$REPO" | sed -E 's@(/mnt/[a-z]/Users/[^/]+)/.*@\1@')/.ssh/known_hosts") ;;
esac
purge_key() {
  for f in "${KNOWN_HOSTS[@]}"; do
    [ -f "$f" ] && ssh-keygen -f "$f" -R "$1" >/dev/null 2>&1 || true
  done
}

# Commit + push du SEUL state chiffré (artefact généré) après une opération tofu.
# Ne touche pas au code .tf (à committer délibérément). Rien à faire si inchangé.
git_push_state() {
  [ "$NO_PUSH" = 1 ] && { echo "==> --no-push : pense à committer/pousser $STATE_PATH"; return 0; }
  # -f : le state (terraform.tfstate.d/<env>/) est capté par le motif *.tfstate.* de
  # .gitignore. Il est chiffré (_encryption.tf) -> versionnable malgré l'ignore.
  git -C "$REPO" add -f "$STATE_PATH"
  if git -C "$REPO" diff --cached --quiet -- "$STATE_PATH"; then
    echo "==> state inchangé, rien à pousser."
  else
    git -C "$REPO" commit -q -m "state: deploy $ENV/$TARGET ($(date +%F_%H:%M)) [skip ci]" -- "$STATE_PATH"
    git -C "$REPO" push -q
    echo "==> state chiffré commité + poussé ($STATE_PATH)."
  fi
}
# Commit + push du fichier SOPS de l'env s'il a changé. Le rôle proxmox réécrit les
# tokens (re)mintés directement dans variables/env/secrets.<env>.sops.yml (via `sops set`,
# côté machine de contrôle) -> après un rebuild, plus de re-seed manuel. Même logique que
# git_push_state, mais le SOPS est un fichier SUIVI normalement (chiffré -> versionnable,
# pas besoin de -f). No-op si aucun token n'a été régénéré (fichier inchangé).
git_push_secrets() {
  [ "$NO_PUSH" = 1 ] && { echo "==> --no-push : pense à committer/pousser $SECRETS_FILE"; return 0; }
  git -C "$REPO" add "$SECRETS_FILE"
  if git -C "$REPO" diff --cached --quiet -- "$SECRETS_FILE"; then
    echo "==> SOPS inchangé, rien à pousser."
  else
    git -C "$REPO" commit -q -m "secrets: token(s) (re)mint $ENV ($(date +%F_%H:%M)) [skip ci]" -- "$SECRETS_FILE"
    git -C "$REPO" push -q
    echo "==> SOPS chiffré commité + poussé ($SECRETS_FILE)."
  fi
}
tofu_() { tofu -chdir="$TOFU_DIR" "$@"; }
# init + workspace de l'env (prod|preprod, le crée au besoin).
# TF_WORKSPACE force le workspace pour TOUTES les commandes tofu (init COMPRIS) : sinon
# `tofu init` opère sur le workspace laissé par un run précédent (p.ex. prod ou preprod) et
# tente de déchiffrer SON state avec la passphrase de l'env courant -> « message
# authentication failed ». Avec TF_WORKSPACE, init/plan/apply visent le bon state d'emblée.
tofu_init_ws() {
  export TF_WORKSPACE="$WORKSPACE"
  tofu_ init -input=false >/dev/null
  # TF_WORKSPACE ne CRÉE pas le workspace : le créer s'il manque (no-op s'il existe déjà).
  tofu_ workspace new "$WORKSPACE" >/dev/null 2>&1 || true
}
# Ansible : l'overlay d'env est passé en extra-vars (précédence max) -> il apporte
# machines/networks/webui/… par-dessus la base (group_vars/all.yml -> vars.yml).
ansible_run() { cd "$REPO/ansible"; ANSIBLE_CONFIG="$REPO/ansible/ansible.cfg" ansible-playbook -e "@$ENV_FILE" "playbooks/$1"; }

# Avant un apply : purge les disques ZFS ORPHELINS des VM de plateforme (IDs 200-299).
# bpg/proxmox laisse parfois le volume « vm-<id>-cloudinit » (et « -disk-N ») sur le
# pool quand un create échoue en cours de route, ou après un destroy hors-tofu -> au
# recreate, qmcreate plante (« zfs error: dataset already exists »). On ne supprime QUE
# les datasets d'un id 200-299 SANS guest (ni « qm config » ni « pct config ») : jamais
# une VM/CT vivante, jamais un tenant (10000+) ni un template (9000+). Idempotent et
# best-effort (PVE injoignable -> on continue, l'apply lèvera l'erreur le cas échéant).
prune_orphan_disks() {
  local pve_ip pve_user offset lo hi
  pve_ip="$(machine_ip pve)"; pve_user="$(machine_user pve)"
  # Plage d'IDs de l'env courant : base 200-299 + vmid_offset (prod 0 ; preprod 100
  # -> 300-399). On ne purge QUE la plage de l'env -> jamais les VM de l'autre env.
  offset="$(python3 -c "import yaml; print(yaml.safe_load(open('$ENV_FILE')).get('vmid_offset', 0))")"
  lo=$((200 + offset)); hi=$((299 + offset))
  echo "==> purge des disques ZFS orphelins ($ENV, IDs $lo-$hi) sur $pve_ip"
  ssh -i "$HOME/.ssh/id_ed25519" -o BatchMode=yes -o ConnectTimeout=8 \
      -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=/dev/null \
      "$pve_user@$pve_ip" "LO=$lo HI=$hi bash -s" <<'REMOTE' || echo "    (purge ignorée : PVE injoignable)"
set -u
ZPOOL=pool-vm   # dataset ZFS adossé à la storage Proxmox « vm-storage »
for ds in $(zfs list -H -o name | grep -E "^${ZPOOL}/vm-[0-9]+-" || true); do
  id=$(echo "$ds" | sed -E "s@^${ZPOOL}/vm-([0-9]+)-.*@\1@")
  [ "$id" -ge "$LO" ] && [ "$id" -le "$HI" ] || continue
  qm config "$id" >/dev/null 2>&1 && continue
  pct config "$id" >/dev/null 2>&1 && continue
  echo "    orphelin : $ds (VM $id absente) -> zfs destroy"
  zfs destroy "$ds"
done
REMOTE
}

# Sonde SSH RÉELLE en boucle (PAS wait_for_connection : il peut réutiliser un socket
# ControlMaster périmé après un rebuild et rester bloqué). On boucle des « ssh ... true »
# jusqu'à 2 SUCCÈS CONSÉCUTIFS — si cloud-init coupe le réseau juste après le 1er, on
# le détecte et on continue d'attendre. Timeout global ~10 min, puis on rend la main.
#   $1 = clé machine (vars.yml). Les hôtes du réseau infra (10.x) passent par le fw.
# Options de la sonde (tableau -> quoting sûr) : accept-new + known_hosts JETABLE pour ne
# jamais bloquer après un (re)build (clé d'hôte neuve), BatchMode pour ne JAMAIS demander.
SSH_PROBE_OPTS=(-i "$HOME/.ssh/id_ed25519" -o BatchMode=yes -o ConnectTimeout=5
  -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=/dev/null
  -o ControlMaster=no -o ControlPath=none)
wait_ssh() {
  local key="$1" ip user ok=0
  ip="$(machine_ip "$key")"; user="$(machine_user "$key")"
  # Hôtes internes (10.x) : saut par le fw. ATTENTION : le ProxyJump « -J » N'HÉRITE PAS
  # des options -o ci-dessus -> après un rebuild du fw (clé d'hôte neuve) ssh REDEMANDE la
  # confiance en interactif (et BatchMode ne s'y applique pas non plus). On passe donc un
  # ProxyCommand EXPLICITE qui rejoue accept-new + /dev/null + BatchMode sur le saut aussi.
  local -a jump=()
  case "$ip" in
    10.*) jump=(-o "ProxyCommand=ssh -i $HOME/.ssh/id_ed25519 -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=/dev/null -W %h:%p $(machine_user fw)@$(machine_ip fw)") ;;
  esac
  echo "==> attente SSH ($key $ip)"
  for i in $(seq 1 120); do        # 120 * 5s = 10 min max
    if ssh "${jump[@]}" "${SSH_PROBE_OPTS[@]}" "$user@$ip" true 2>/dev/null; then
      ok=$((ok + 1))
      [ "$ok" -ge 2 ] && { echo "    SSH stable."; return 0; }
    else
      ok=0
    fi
    sleep 5
  done
  echo "    timeout : $key ($ip) injoignable en SSH après 10 min." >&2
  exit 1
}

# Avant toute opération tofu : récupérer le DERNIER state chiffré (+ le code) depuis
# git. Le state ne se merge pas -> --ff-only : échoue si l'arbre a divergé ou est sale
# (= un state non poussé / un conflit à résoudre à la main avant de continuer).
if { [ "$DO_BUILD" = 1 ] || [ "$DO_DESTROY" = 1 ]; } && [ "$NO_PULL" = 0 ]; then
  echo "==> git pull --ff-only (state + code à jour)"
  git -C "$REPO" pull --ff-only
fi

# ---------------------------------------------------------------------------
# Cible = MACHINE
# ---------------------------------------------------------------------------
if [ "$TARGET" != all ]; then
  # preprod = 5 briques app : vpn/ddns/mail sont prod-only (garde-fou).
  if [ "$ENV" != prod ]; then
    case " ${APP_HOSTS[*]} " in *" $TARGET "*) ;; *) echo "cible '$TARGET' non déployée en $ENV (app: ${APP_HOSTS[*]})" >&2; exit 2 ;; esac
  fi
  addr="${ADDR[$TARGET]}"; mkey="${MKEY[$TARGET]}"; pb="${PB[$TARGET]}"; ip="$(machine_ip "$mkey")"
  if [ "$DO_DESTROY" = 1 ] || [ "$DO_BUILD" = 1 ]; then load_passphrase; tofu_init_ws; fi
  [ "$DO_BUILD" = 1 ] && prune_orphan_disks
  if [ "$REBUILD" = 1 ]; then
    # -target EN PLUS de -replace : sinon « apply » réconcilie TOUT le state et
    # recrée une machine détruite par ailleurs (p.ex. runner). On ne touche QUE la cible.
    echo "==> tofu apply -replace=$addr -target=$addr ($TARGET)"
    tofu_ apply -auto-approve -replace="$addr" -target="$addr"; purge_key "$ip"
  else
    [ "$DO_DESTROY" = 1 ] && { echo "==> tofu destroy -target=$addr"; tofu_ destroy -auto-approve -target="$addr"; }
    [ "$DO_BUILD" = 1 ]   && { echo "==> tofu apply -target=$addr"; tofu_ apply -auto-approve -target="$addr"; }
  fi
  if [ "$DO_DESTROY" = 1 ] || [ "$DO_BUILD" = 1 ]; then git_push_state; fi
  if [ "$DO_CONFIGURE" = 1 ]; then
    wait_ssh "$mkey"   # toujours : on ne lance Ansible que sur un SSH stable
    echo "==> ansible : playbooks/$pb"; ansible_run "$pb"
    git_push_secrets   # push le SOPS si un token a été (re)minté (no-op sinon)
  fi
  echo "==> Terminé."
  exit 0
fi

# ---------------------------------------------------------------------------
# Cible = all
# ---------------------------------------------------------------------------
if [ "$DO_DESTROY" = 1 ] || [ "$DO_BUILD" = 1 ]; then
  load_passphrase
  for k in "${HOSTS[@]}"; do purge_key "$(machine_ip "${MKEY[$k]}")"; done
  tofu_init_ws
  # prod : apply/destroy TOUT le state. preprod : ne cibler QUE les 5 briques app
  # (-target) -> vpn/ddns/mail (prod-only, dans site.tf) ne sont jamais créés en preprod.
  tgt=()
  if [ "$ENV" != prod ]; then
    for k in "${HOSTS[@]}"; do tgt+=("-target=${ADDR[$k]}"); done
    # Snippets cloud-init TENANT : AUCUNE VM app n'en dépend -> le -target les raterait, et
    # le tofu tenant (runner) échouerait « volume 'local:snippets/tenant-*-<env>.yaml' does
    # not exist » à la 1re VM tenant. On les cible donc explicitement (foundation.tf les crée).
    tgt+=("-target=proxmox_virtual_environment_file.tenant_keyonly_vendor_data" \
          "-target=proxmox_virtual_environment_file.tenant_pwauth_vendor_data")
  fi
  [ "$DO_DESTROY" = 1 ] && { echo "==> tofu destroy ($ENV)"; tofu_ destroy -auto-approve "${tgt[@]}"; }
  # Teardown du scope PVE (pool/users/tokens/templates de l'env) : fait partie du DESTROY,
  # donc AUSSI de la phase destroy d'un rebuild (rebuild = destroy + build, pas de court-
  # circuit). Après le tofu destroy, AVANT le build -> un rebuild recrée ensuite le scope
  # via <env>.yml (configure). TOUT env, prod inclus (« si on destroy, on delete, point
  # barre ») ; le NODE (ZFS/datastores/repos) reste intact. Recrée les tokens (provision/
  # webui) au scope suivant -> ré-écrits + poussés automatiquement dans SOPS (git_push_secrets).
  if [ "$DO_DESTROY" = 1 ]; then
    echo "==> ansible : playbooks/proxmox_delete.yml (teardown scope $ENV)"
    ansible_run proxmox_delete.yml
  fi
  [ "$DO_BUILD" = 1 ]   && prune_orphan_disks
  [ "$DO_BUILD" = 1 ]   && { echo "==> tofu apply ($ENV)"; tofu_ apply -auto-approve "${tgt[@]}"; }
  git_push_state
fi
if [ "$DO_CONFIGURE" = 1 ]; then
  if [ "$REBUILD" = 1 ]; then
    # Machines recréées : on attend le SSH stable de chacune AVANT Ansible. MAIS les hôtes
    # DMZ (10.130.x) et tenants (10.120.x) sont INJOIGNABLES tant que le fw n'a pas configuré
    # leurs passerelles de zone (sous-interfaces VLAN eth2.<vlan> posées par le rôle firewall,
    # après un reboot net.ifnames=0). Les pré-attendre ici = deadlock (chicken-and-egg) puis
    # timeout 10 min. On ne pré-attend donc QUE le fw + les hôtes infra (10.110.x, joignables
    # via l'eth1 cloud-init du fw) ; Ansible configure le fw EN PREMIER (prod.yml) -> la DMZ
    # devient routée, et chaque hôte DMZ/tenants est joignable quand sa propre play s'exécute.
    for k in "${HOSTS[@]}"; do
      case "$(machine_ip "${MKEY[$k]}")" in
        10.130.*|10.120.*) continue ;;
      esac
      wait_ssh "${MKEY[$k]}"
    done
  else
    wait_ssh fw   # fw (jump host) joignable avant le ProxyJump des autres
  fi
  echo "==> ansible : playbooks/$SITE_PB"; ansible_run "$SITE_PB"
  git_push_secrets   # push le SOPS si un token a été (re)minté par le rôle proxmox (no-op sinon)
fi
echo "==> Terminé."
