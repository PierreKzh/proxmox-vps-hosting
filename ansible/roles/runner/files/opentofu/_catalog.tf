# ===========================================================================
# Catalogue d'OS — DÉCOUVERT depuis le PVE (zéro duplication). Source UNIQUE =
# variables/vars.yml (tenant_templates), qui construit des templates nommés
# « tmpl-<env>-<os> » (env dans le nom pour distinguer prod/preprod sur le PVE
# partagé). Ici on les interroge et on déduit la map « os -> vmid ».
#   => Ajouter un OS = l'ajouter au catalogue homelab + « bash deploy.sh runner ».
# ===========================================================================
data "proxmox_virtual_environment_vms" "templates" {
  # Sans filtre : tous les VM visibles par le token (templates + VM tenant). On
  # ne garde que les « tmpl-<env>-* » ci-dessous. (Le token ne voit pas les VM homelab.)
}

locals {
  # Le préfixe embarque l'ENV (var.tenant_env) : « tmpl-prod-debian-13 » (vmid 9000)
  # -> { "debian-13" = 9000 }. On le retire pour retrouver l'os TEL QU'ÉCRIT dans
  # tenants.yml (« debian-13 »), et le filtre « tmpl-<env>- » ne garde QUE les
  # templates de cet env (jamais ceux de l'autre env, même si le token les voyait).
  os_templates = {
    for vm in data.proxmox_virtual_environment_vms.templates.vms :
    replace(vm.name, "tmpl-${var.tenant_env}-", "") => vm.vm_id
    if startswith(vm.name, "tmpl-${var.tenant_env}-")
  }
}
