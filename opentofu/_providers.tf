# Provider Proxmox (bpg).
# Auth API en root@pam par MOT DE PASSE (ticket) et non par token : nécessaire
# pour piloter les feature flags des conteneurs (nesting), interdits au token.
# SSH (snippets, import d'image, création de bridge) par CLÉ PRIVÉE directement
# (pas via l'agent : reproductible, aucun ssh-add manuel). La clé ne doit pas
# avoir de passphrase. Le provider n'utilise pas ~/.ssh/config.
provider "proxmox" {
  endpoint = local.pve_endpoint
  username = "${local.pve_ssh_username}@pam"
  password = local.pve_root_password
  insecure = true # certificat auto-signé du PVE

  ssh {
    agent       = false
    username    = local.pve_ssh_username
    private_key = file(pathexpand(var.pve_ssh_private_key_path))
  }
}
