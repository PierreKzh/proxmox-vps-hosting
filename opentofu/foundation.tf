# ===========================================================================
# FOUNDATION / conf PVE STATIQUE — ce qui ne dépend d'aucune VM et survit aux
# (re)builds des machines : bridges réseau (zones), images/templates importés,
# snippets cloud-init. Les machines elles-mêmes sont dans site.tf.
# ===========================================================================

# --- Zones réseau : bridges sans NIC physique (sortie via la VM pare-feu) ----

# Bridge interne du réseau infra (privé) : AUCUNE interface physique attachée
# => réseau isolé, dont la seule sortie est la VM pare-feu (net1). PAR ENV : chaque
# env crée SON bridge (prod vmbr1, preprod vmbr4) -> isolation L2 native entre envs,
# pas de VLAN nécessaire. count=1 dans chaque state (noms distincts = pas de collision).
resource "proxmox_virtual_environment_network_linux_bridge" "infra" {
  count     = 1
  node_name = local.pve_node
  name      = local.bridge_infra
  comment   = "[${var.env}] Reseau infra prive (OpenTofu) - sortie via VM firewall"

  # Pas de 'ports' = bridge sans NIC physique.
  # Pas d'adresse IP sur l'hôte : c'est la VM pare-feu qui porte la passerelle.
}

# Bridge DMZ VLAN-AWARE : une zone par VLAN (revproxy, webui... isolées en L2). Les
# passerelles de zone sont des sous-interfaces du pare-feu (net2 en trunk eth2.<vlan>).
resource "proxmox_virtual_environment_network_linux_bridge" "dmz" {
  count      = 1 # par env : chaque env crée SON bridge DMZ (prod vmbr2, preprod vmbr5)
  node_name  = local.pve_node
  name       = local.bridge_dmz
  comment    = "[${var.env}] Reseau DMZ VLAN-aware (OpenTofu) - 1 VLAN par zone exposee"
  vlan_aware = true

  # SÉRIALISATION des bridges : chaque bridge déclenche un reload réseau sur le nœud.
  # Créés en parallèle -> reloads concurrents -> Proxmox échoue à spawner le worker
  # (« got no worker upid - start worker failed », HTTP 500). depends_on chaîne les
  # créations (infra -> dmz -> tenants) pour que les reloads soient séquentiels.
  depends_on = [proxmox_virtual_environment_network_linux_bridge.infra]
}

# Bridge tenants VLAN-AWARE : un VLAN par client (isolation L2). Les passerelles
# sont des sous-interfaces du pare-feu (net3 en trunk). Sortie via la VM pare-feu.
resource "proxmox_virtual_environment_network_linux_bridge" "tenants" {
  count      = 1 # par env : chaque env crée SON bridge tenants (prod vmbr3, preprod vmbr6)
  node_name  = local.pve_node
  name       = local.bridge_tenants
  comment    = "[${var.env}] Reseau tenants VLAN-aware (OpenTofu) - 1 VLAN par client"
  vlan_aware = true

  # Sérialisation des reloads réseau (cf. bridge dmz) : tenants après dmz.
  depends_on = [proxmox_virtual_environment_network_linux_bridge.dmz]
}

# --- Images / templates importés dans le datastore --------------------------

# Image cloud Debian (qcow2) : disque système des VM (fw, vpn, runner).
resource "proxmox_virtual_environment_download_file" "debian_cloud" {
  count        = 1 # par env : chaque env télécharge SON image (nom suffixé par env, cf. file_name)
  content_type = "import"
  datastore_id = var.image_datastore
  node_name    = local.pve_node
  url          = var.debian_image_url
  # Nom suffixé par env (sauf prod, inchangé) pour éviter la collision sur le PVE partagé.
  file_name = "debian-13-generic-amd64${local.is_prod ? "" : "-${var.env}"}.qcow2"
  overwrite = false
}

# Template LXC Debian : rootfs des conteneurs (ddns, mail).
resource "proxmox_virtual_environment_download_file" "debian_lxc_template" {
  content_type = "vztmpl"
  datastore_id = var.image_datastore
  node_name    = local.pve_node
  url          = var.ddns_template_url
  overwrite    = false
}

# --- Snippets cloud-init (politique SSH au 1er boot) ------------------------
# Auth par CLÉ uniquement dès le boot (cohérent avec le rôle Ansible 'ssh'). La
# clé admin est injectée via user_account.keys ; le mot de passe ne sert qu'en
# console Proxmox (user_account.password), pas en SSH.
#
# Clavier : NE PAS configurer ici (le module 'keyboard' de cloud-init plante sur
# l'image cloud Debian — console-setup.service absent — et fait échouer tout le
# cloud-init). Le clavier FR de la console noVNC est géré côté Proxmox via
# keyboard_layout sur la VM. En SSH, c'est le clavier du client.
#
# Sudo : on EXIGE le mot de passe. Le drop-in 99- est lu APRÈS le NOPASSWD que
# cloud-init pose par défaut sur l'user → il l'annule (dernier match l'emporte).
# Ansible fournit ensuite le mot de passe via ansible_become_password.
resource "proxmox_virtual_environment_file" "fw_vendor_data" {
  count        = 1 # par env : snippet propre à l'env (nom suffixé, cf. file_name)
  content_type = "snippets"
  datastore_id = var.image_datastore
  node_name    = local.pve_node

  source_raw {
    data = "#cloud-config\n${yamlencode({
      ssh_pwauth = false
      write_files = [{
        path        = "/etc/sudoers.d/99-${local.ci_user}-passwd"
        owner       = "root:root"
        permissions = "0440"
        content     = "${local.ci_user} ALL=(ALL:ALL) ALL\n"
      }]
    })}"
    file_name = "firewall-vendor${local.is_prod ? "" : "-${var.env}"}.yaml"
  }
}

# Snippet « key-only » pour les VM TENANT sans mot de passe : désactive
# PasswordAuthentication (ssh_pwauth=false). Uploadé ICI (root@pam, le token tenant
# n'a pas le droit d'uploader de snippet) ; le tofu tenant le RÉFÉRENCE par son id
# (local:snippets/tenant-keyonly.yaml) quand la VM est en clé SSH seule.
resource "proxmox_virtual_environment_file" "tenant_keyonly_vendor_data" {
  content_type = "snippets"
  datastore_id = var.image_datastore
  node_name    = local.pve_node

  source_raw {
    data      = "#cloud-config\n${yamlencode({ ssh_pwauth = false })}"
    file_name = "tenant-keyonly${local.is_prod ? "" : "-${var.env}"}.yaml"
  }
}

# Snippet « password » pour les VM TENANT créées AVEC un mot de passe : ACTIVE
# explicitement PasswordAuthentication (ssh_pwauth=true), sinon le login par mot de
# passe ne fonctionnerait pas (les images cloud sont souvent en pwauth off). Le tofu
# tenant le RÉFÉRENCE (local:snippets/tenant-pwauth.yaml) quand la VM a un mot de passe.
resource "proxmox_virtual_environment_file" "tenant_pwauth_vendor_data" {
  content_type = "snippets"
  datastore_id = var.image_datastore
  node_name    = local.pve_node

  source_raw {
    data      = "#cloud-config\n${yamlencode({ ssh_pwauth = true })}"
    file_name = "tenant-pwauth${local.is_prod ? "" : "-${var.env}"}.yaml"
  }
}

# Même politique, snippet propre au runner. Contenu identique au fw_vendor_data
# (user "debian") mais ressource distincte = nom de fichier dédié.
resource "proxmox_virtual_environment_file" "platform_vendor_data" {
  count        = 1 # par env : snippet propre à l'env (nom suffixé, cf. file_name)
  content_type = "snippets"
  datastore_id = var.image_datastore
  node_name    = local.pve_node

  source_raw {
    data = "#cloud-config\n${yamlencode({
      ssh_pwauth = false
      write_files = [{
        path        = "/etc/sudoers.d/99-${local.ci_user}-passwd"
        owner       = "root:root"
        permissions = "0440"
        content     = "${local.ci_user} ALL=(ALL:ALL) ALL\n"
      }]
    })}"
    file_name = "platform-vendor${local.is_prod ? "" : "-${var.env}"}.yaml"
  }
}
