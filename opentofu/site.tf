# ===========================================================================
# SITE — les machines de la plateforme, dans le state
# unique « platform ». La conf PVE statique dont elles dépendent (bridges,
# images, snippets) est dans platform.tf.
#
#   firewall : VM pare-feu/routeur — 4 pattes (home / infra / DMZ / tenants trunk)
#   vpn      : VM WireGuard d'accès à l'infra
#   ddns     : LXC dynamic DNS
#   mail     : LXC relais Postfix -> Gmail
#   runner   : VM runner GitHub Actions (provisionne les tenants)
# ===========================================================================

# --- VM pare-feu : 4 interfaces (home / infra / DMZ / tenants) -------------
resource "proxmox_virtual_environment_vm" "firewall" {
  name            = var.fw_vm_name
  node_name       = local.pve_node
  vm_id           = var.fw_vm_id + local.vmid_offset
  tags            = ["firewall", "managed", var.env]
  keyboard_layout = "fr" # clavier FR pour la console Proxmox (noVNC)

  # qemu-guest-agent non installé sur l'image (confort, inutile pour un pare-feu).
  # Laisser enabled=false évite le warning "timeout waiting for QEMU agent".
  agent {
    enabled = false
  }

  cpu {
    cores = var.fw_cores
    type  = "host"
  }

  memory {
    dedicated = var.fw_memory
  }

  # Disque système depuis l'image cloud importée.
  disk {
    datastore_id = var.vm_disk_datastore
    import_from  = local.ref_debian_image
    interface    = "scsi0"
    size         = var.fw_disk_size
  }

  scsi_hardware = "virtio-scsi-single"

  # net0 = côté réseau HOME (vmbr0)
  network_device {
    bridge = local.bridge_home
  }

  # net1 = côté réseau infra (bridge dédié à l'env, ex. prod vmbr1 / preprod vmbr4)
  network_device {
    bridge = local.ref_bridge_infra
  }

  # net2 = côté DMZ (vmbr2, isolé) : façades exposées Internet
  network_device {
    bridge = local.ref_bridge_dmz
  }

  # net3 = côté tenants (vmbr3, VLAN-aware) : TRUNK. Pas d'IP sur la patte ; les
  # passerelles par client sont des sous-interfaces (eth3.<vlan>) posées par
  # Ansible/le réconciliateur. NIC en trunk (toutes les VLAN passent).
  network_device {
    bridge = local.ref_bridge_tenants
  }

  # --- cloud-init : IP statiques sur les 2 interfaces + clé SSH ---
  initialization {
    # Disque cloud-init sur le pool ZFS (pas de local-lvm sur ce PVE).
    datastore_id = var.vm_disk_datastore

    # net0 (home) : IP statique + passerelle box
    ip_config {
      ipv4 {
        address = local.fw_home_ip_cidr
        gateway = local.fw_home_gateway
      }
    }
    # net1 (infra) : IP = passerelle du réseau infra, PAS de gateway
    ip_config {
      ipv4 {
        address = local.fw_infra_ip_cidr
      }
    }
    # net2 (DMZ) et net3 (tenants trunk) : NON configurés par cloud-init (la
    # passerelle DMZ + le trunk sont posés par Ansible/le broker, sans rebuild). Le
    # naming eth2/eth3 est garanti par net.ifnames=0 (drop-in GRUB posé par le rôle
    # firewall) -> le noyau nomme les 4 pattes eth0..eth3 par ordre d'énumération.

    user_account {
      username = local.ci_user
      password = local.firewall_password # secours (console Proxmox)
      keys     = [trimspace(local.admin_ssh_pubkey)]
    }

    # Politique cloud-init (cf. fw_vendor_data) : SSH clé only (ssh_pwauth=false)
    # + sudo exigeant le mot de passe (drop-in 99-).
    vendor_data_file_id = local.ref_fw_vendor
  }

  # Démarre EN PREMIER : il porte la passerelle du réseau infra, dont dépendent
  # les autres machines (ddns, vpn).
  startup {
    order = 1
  }
}

# --- VM serveur WireGuard d'accès à l'infra --------------------------------
# 1 seule NIC, dans le réseau infra (vmbr1) : c'est la porte d'entrée du trafic
# WG chiffré. Le réseau VPN (10.109.0.0/24) vit dans l'interface tunnel wg0,
# configurée par Ansible (rôle wireguard_server). Passerelle = la VM pare-feu.
resource "proxmox_virtual_environment_vm" "vpn" {
  name            = var.vpn_vm_name
  node_name       = local.pve_node
  vm_id           = var.vpn_vm_id + local.vmid_offset
  tags            = ["vpn", "managed", var.env]
  keyboard_layout = "fr"

  agent {
    enabled = false
  }

  cpu {
    cores = var.vpn_cores
    type  = "host"
  }

  memory {
    dedicated = var.vpn_memory
  }

  # Disque système depuis l'image cloud Debian (importée par platform.tf).
  disk {
    datastore_id = var.vm_disk_datastore
    import_from  = local.ref_debian_image
    interface    = "scsi0"
    size         = var.vpn_disk_size
  }

  scsi_hardware = "virtio-scsi-single"

  # NIC unique = réseau infra (bridge dédié à l'env).
  network_device {
    bridge = local.ref_bridge_infra
  }

  initialization {
    datastore_id = var.vm_disk_datastore

    # IP dans le réseau infra, passerelle = la VM pare-feu.
    ip_config {
      ipv4 {
        address = local.vpn_ip_cidr
        gateway = local.vpn_gateway
      }
    }

    # Pas de DNS cloud-init : la VM hérite du resolv.conf de l'hôte au 1er boot,
    # puis le rôle Ansible 'dns' force les résolveurs (Quad9/Cloudflare).
    user_account {
      username = local.ci_user
      password = local.vpn_password # secours (console Proxmox)
      keys     = [trimspace(local.admin_ssh_pubkey)]
    }

    # Politique cloud-init partagée (cf. fw_vendor_data) : SSH clé only
    # (ssh_pwauth=false) + sudo exigeant le mot de passe (drop-in 99-).
    vendor_data_file_id = local.ref_fw_vendor
  }

  # Démarre après le pare-feu (qui porte la passerelle du réseau infra).
  startup {
    order = 2
  }
}

# --- Conteneur LXC "ddns" : met à jour le dynamic DNS --------------
# Réseau infra (vmbr1), passerelle = la VM pare-feu. La logique (script + timer)
# est posée par Ansible (rôle dyndns).
resource "proxmox_virtual_environment_container" "ddns" {
  node_name = local.pve_node
  vm_id     = var.ddns_ct_id + local.vmid_offset
  tags      = ["ddns", "managed", var.env]

  # Conteneur non privilégié (plus sûr).
  unprivileged = true

  # nesting : requis pour que systemd (Debian 13 / systemd 257) démarre dans un
  # CT non privilégié. Piloté par OpenTofu grâce à l'auth API root@pam/mot de
  # passe (le token API n'a pas le droit de modifier les feature flags).
  features {
    nesting = true
  }

  cpu {
    cores = var.ddns_cores
  }

  memory {
    dedicated = var.ddns_memory
  }

  disk {
    datastore_id = var.vm_disk_datastore
    size         = var.ddns_disk_size
  }

  operating_system {
    template_file_id = proxmox_virtual_environment_download_file.debian_lxc_template.id
    type             = "debian"
  }

  # Réseau fermé uniquement (bridge infra dédié à l'env).
  network_interface {
    name   = "eth0"
    bridge = local.bridge_infra
  }

  initialization {
    hostname = var.ddns_ct_name

    ip_config {
      ipv4 {
        address = local.ddns_ip_cidr
        gateway = local.ddns_gateway
      }
    }

    # Pas de DNS cloud-init : le CT hérite du resolv.conf de l'hôte, puis le rôle
    # Ansible 'dns' force les résolveurs (Quad9/Cloudflare).
    user_account {
      password = local.ddns_password # secours (console Proxmox)
      keys     = [trimspace(local.admin_ssh_pubkey)]
    }
  }

  startup {
    order = 2 # démarre après le pare-feu (qui porte la passerelle)
  }
}

# --- Conteneur LXC "mail" : relais de notifications (Postfix -> Gmail) ------
# Réseau infra (vmbr1), passerelle = la VM pare-feu. La config (Postfix) est
# posée par Ansible (rôle postfix_relay). Le PVE relaie ses alertes vers ce CT.
resource "proxmox_virtual_environment_container" "mail" {
  node_name = local.pve_node
  vm_id     = var.mail_ct_id + local.vmid_offset
  tags      = ["mail", "managed", var.env]

  unprivileged = true

  # nesting : requis pour systemd dans un CT non privilégié (cf. ddns).
  features {
    nesting = true
  }

  cpu {
    cores = var.mail_cores
  }

  memory {
    dedicated = var.mail_memory
  }

  disk {
    datastore_id = var.vm_disk_datastore
    size         = var.mail_disk_size
  }

  operating_system {
    template_file_id = proxmox_virtual_environment_download_file.debian_lxc_template.id
    type             = "debian"
  }

  # Réseau fermé uniquement (bridge infra dédié à l'env).
  network_interface {
    name   = "eth0"
    bridge = local.bridge_infra
  }

  initialization {
    hostname = var.mail_ct_name

    ip_config {
      ipv4 {
        address = local.mail_ip_cidr
        gateway = local.mail_gateway
      }
    }

    # Pas de DNS cloud-init : hérite de l'hôte, puis le rôle Ansible 'dns' force Quad9.
    user_account {
      password = local.mail_password # secours (console Proxmox)
      keys     = [trimspace(local.admin_ssh_pubkey)]
    }
  }

  startup {
    order = 2 # démarre après le pare-feu (qui porte la passerelle)
  }
}

# --- VM runner GitHub Actions self-hosted (réseau infra) -------------------
# Exécute tofu + ansible pour provisionner les tenants. Sortie 443 uniquement
# (vers GitHub), aucun port entrant. Config (agent runner) posée par Ansible.
resource "proxmox_virtual_environment_vm" "runner" {
  name            = var.runner_vm_name
  node_name       = local.pve_node
  vm_id           = var.runner_vm_id + local.vmid_offset
  tags            = ["runner", "managed", var.env]
  keyboard_layout = "fr"

  agent {
    enabled = false
  }

  cpu {
    cores = var.runner_cores
    type  = "host"
  }

  memory {
    dedicated = var.runner_memory
  }

  disk {
    datastore_id = var.vm_disk_datastore
    import_from  = local.ref_debian_image
    interface    = "scsi0"
    size         = var.runner_disk_size
  }

  scsi_hardware = "virtio-scsi-single"

  # NIC unique = réseau infra (bridge dédié à l'env).
  network_device {
    bridge = local.bridge_infra
  }

  initialization {
    datastore_id = var.vm_disk_datastore

    ip_config {
      ipv4 {
        address = local.runner_ip_cidr
        gateway = local.runner_gateway
      }
    }

    user_account {
      username = local.ci_user
      password = local.runner_password # secours (console Proxmox)
      keys     = [trimspace(local.admin_ssh_pubkey)]
    }

    vendor_data_file_id = local.ref_platform_vendor
  }

  startup {
    order = 3 # après le pare-feu (1) et les services infra (2)
  }
}

# --- VM reverse-proxy (DMZ) : façade HTTP(S) des tenants -------------------
# 1 NIC dans la DMZ (vmbr2). Reçoit 80/443 (DNAT par le fw), route par domaine
# (nginx, passthrough TLS) vers la VM tenant. Isolée de l'infra/home (zone DMZ) ;
# ne parle qu'aux tenants (par domaine, ouvert par broker) + Internet.
resource "proxmox_virtual_environment_vm" "revproxy" {
  name            = var.revproxy_vm_name
  node_name       = local.pve_node
  vm_id           = var.revproxy_vm_id + local.vmid_offset
  tags            = ["revproxy", "managed", var.env]
  keyboard_layout = "fr"

  agent {
    enabled = false
  }

  cpu {
    cores = var.revproxy_cores
    type  = "host"
  }

  memory {
    dedicated = var.revproxy_memory
  }

  disk {
    datastore_id = var.vm_disk_datastore
    import_from  = local.ref_debian_image
    interface    = "scsi0"
    size         = var.revproxy_disk_size
  }

  scsi_hardware = "virtio-scsi-single"

  # NIC unique = DMZ, TAGUÉE du VLAN de la zone revproxy (isolation L2 vs les autres
  # zones DMZ). Passerelle = la sous-interface du fw eth2.<vlan> (10.130.0.1).
  network_device {
    bridge  = local.bridge_dmz
    vlan_id = local.revproxy_vlan
  }

  initialization {
    datastore_id = var.vm_disk_datastore

    ip_config {
      ipv4 {
        address = local.revproxy_ip_cidr
        gateway = local.revproxy_gateway
      }
    }

    user_account {
      username = local.ci_user
      password = local.revproxy_password # secours (console Proxmox)
      keys     = [trimspace(local.admin_ssh_pubkey)]
    }

    vendor_data_file_id = local.ref_platform_vendor
  }

  startup {
    order = 3 # après le pare-feu (1) et les services infra (2)
  }
}

# --- VM WebUI back (infra) : DB + clé SOPS + git, NON exposée ----------------
# 1 NIC dans l'infra. Joignable UNIQUEMENT par le front (API interne) ; le fw n'ouvre
# que ce flux. Sortie git (443) via la passerelle infra.
resource "proxmox_virtual_environment_vm" "webui_back" {
  name            = var.webui_back_vm_name
  node_name       = local.pve_node
  vm_id           = var.webui_back_vm_id + local.vmid_offset
  tags            = ["webui", "managed", var.env]
  keyboard_layout = "fr"

  agent {
    enabled = false
  }

  cpu {
    cores = var.webui_back_cores
    type  = "host"
  }

  memory {
    dedicated = var.webui_back_memory
  }

  disk {
    datastore_id = var.vm_disk_datastore
    import_from  = local.ref_debian_image
    interface    = "scsi0"
    size         = var.webui_back_disk_size
  }

  scsi_hardware = "virtio-scsi-single"

  # NIC unique = réseau infra (bridge dédié à l'env).
  network_device {
    bridge = local.bridge_infra
  }

  initialization {
    datastore_id = var.vm_disk_datastore

    ip_config {
      ipv4 {
        address = local.webui_back_ip_cidr
        gateway = local.webui_back_gateway
      }
    }

    user_account {
      username = local.ci_user
      password = local.webui_back_password # secours (console Proxmox)
      keys     = [trimspace(local.admin_ssh_pubkey)]
    }

    vendor_data_file_id = local.ref_platform_vendor
  }

  startup {
    order = 3
  }
}

# --- VM WebUI front (DMZ, zone webui VLAN 31) : web/OAuth, sans secret -------
# 1 NIC dans la DMZ, TAGUÉE VLAN 31 (isolée du revproxy en VLAN 30). Exposée via le
# revproxy ; ne joint QUE le back (API interne). Passerelle = eth2.31 (10.130.1.1).
resource "proxmox_virtual_environment_vm" "webui_front" {
  name            = var.webui_front_vm_name
  node_name       = local.pve_node
  vm_id           = var.webui_front_vm_id + local.vmid_offset
  tags            = ["webui", "managed", var.env]
  keyboard_layout = "fr"

  agent {
    enabled = false
  }

  cpu {
    cores = var.webui_front_cores
    type  = "host"
  }

  memory {
    dedicated = var.webui_front_memory
  }

  disk {
    datastore_id = var.vm_disk_datastore
    import_from  = local.ref_debian_image
    interface    = "scsi0"
    size         = var.webui_front_disk_size
  }

  scsi_hardware = "virtio-scsi-single"

  network_device {
    bridge  = local.bridge_dmz
    vlan_id = local.webui_front_vlan
  }

  initialization {
    datastore_id = var.vm_disk_datastore

    ip_config {
      ipv4 {
        address = local.webui_front_ip_cidr
        gateway = local.webui_front_gateway
      }
    }

    user_account {
      username = local.ci_user
      password = local.webui_front_password # secours (console Proxmox)
      keys     = [trimspace(local.admin_ssh_pubkey)]
    }

    vendor_data_file_id = local.ref_platform_vendor
  }

  startup {
    order = 3
  }
}

