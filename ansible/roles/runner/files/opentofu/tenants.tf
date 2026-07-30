# ===========================================================================
# Génération des VM tenant depuis tenants.yml (fourni par le checkout vps-tenants
# via var.tenants_file). Ajouter / modifier / retirer une VM = create / update /
# destroy. Chaque VM est un CLONE du template de l'OS choisi (catalogue _catalog.tf).
# ===========================================================================
locals {
  tenants = yamldecode(file(var.tenants_file)).tenants

  # net_id par tenant : DÉRIVÉ du subnet (3ᵉ octet). subnet = 10.120.<net_id>.0/24.
  #   - le RÉSEAU tenant (L3) = subnet (IP des VM = cidrhost, passerelle = .1)
  #   - le VLAN (L2)          = vlan_base + net_id (tag 802.1q d'isolation sur vmbr3)
  tenant_net_id = { for tname, t in local.tenants : tname => tonumber(split(".", t.subnet)[2]) }

  # Aplatissement : une entrée par VM, clé stable « tenant-vm ». Ce qui est commun au
  # tenant est AU NIVEAU TENANT (subnet, vmid_block, port_block) ; la VM porte son vmid
  # EXPLICITE, son ip (octet hôte -> cidrhost(subnet, ip)), os/cpu/ram/disk.
  tenant_vms = merge([
    for tname, t in local.tenants : {
      for vm in t.vms : "${tname}-${vm.name}" => {
        tenant   = tname
        name     = vm.name
        net_id   = local.tenant_net_id[tname]
        address  = "${cidrhost(t.subnet, vm.ip)}/${split("/", t.subnet)[1]}" # ex. 10.120.3.10/24
        gateway  = cidrhost(t.subnet, 1)                                     # ex. 10.120.3.1
        vmid     = vm.vmid
        os       = vm.os
        cpu      = vm.cpu
        ram      = vm.ram
        disk     = vm.disk
        user     = try(vm.user, t.user, tname)                    # login par-VM ; fallback tenant puis nom du tenant (anciennes VM)
        ssh_key  = try(vm.ssh_key, t.ssh_key, null)               # clé PAR VM (choix à la création) ; fallback clé tenant (anciennes VM)
        password = try(var.vm_passwords[tostring(vm.vmid)], null) # mot de passe déchiffré par le runner (age) ; JAMAIS en clair dans tenants.yml
      }
    }
  ]...)

  # vmid -> IP. Sert à RÉSOUDRE les forwards : un forward pointe une VM par son VMID
  # (pas de répétition d'IP dans le fichier).
  tenant_vm_ip = merge([
    for tname, t in local.tenants : {
      for vm in t.vms : "${tname}/${vm.vmid}" => cidrhost(t.subnet, vm.ip)
    }
  ]...)

  # Travail des BROKERS du fw (sync déclaratif) :
  #   - une passerelle VLAN par net_id (tenant) ;
  #   - une publication de port par entrée t.forwards, liée à une VM par VMID.
  broker_vlans = sort(distinct([for tname, nid in local.tenant_net_id : nid]))
  broker_forwards = flatten([
    for tname, t in local.tenants : [
      for f in try(t.forwards, []) : {
        pub_ip   = try(f.pub_ip, var.tenant_public_ip)
        pub_port = f.pub_port
        ip       = local.tenant_vm_ip["${tname}/${f.vmid}"] # résolu depuis le vmid
        port     = f.port
      }
    ]
  ])

  # Publication web : un domaine -> une VM (par vmid), sur 80 et/ou 443 INDÉPENDANTS.
  # On APLATIT en une entrée PAR PORT web ouvert. web_port ∈ {80,443} = port PUBLIC (mode :
  # 443 = passthrough SNI, 80 = relais Host) ; backend_port = port cible sur la VM (défaut
  # = web_port, surchargeable via http_port/https_port). Chaque entrée sert à :
  #   - la conf nginx du revproxy (map SNI / vhost Host -> backend:backend_port) ;
  #   - l'ouverture du flux fw « revproxy -> backend:backend_port » (chaîne tenant_proxy).
  # Aucune redirection imposée : la VM gère son cert (443) et son ACME/redirect (80).
  broker_proxies = flatten([
    for tname, t in local.tenants : [
      for p in try(t.proxy, []) : concat(
        try(p.https, false) ? [{ domain = p.domain, ip = local.tenant_vm_ip["${tname}/${p.vmid}"], web_port = 443, backend_port = try(p.https_port, 443) }] : [],
        try(p.http, false) ? [{ domain = p.domain, ip = local.tenant_vm_ip["${tname}/${p.vmid}"], web_port = 80, backend_port = try(p.http_port, 80) }] : [],
      )
    ]
  ])
}

# Validation par tenant : port_block dans la plage globale ; chaque forward dans le
# port_block ET pointant une VM existante ; chaque vmid dérivé dans le vmid_block.
# Échoue à l'apply sinon (le tenant corrige son fichier).
resource "terraform_data" "tenant_check" {
  for_each = local.tenants

  lifecycle {
    precondition {
      condition     = can(cidrhost(each.value.subnet, 1)) && startswith(each.value.subnet, "${var.tenant_subnet_prefix}.") && endswith(each.value.subnet, ".0/24")
      error_message = "Tenant ${each.key} : subnet « ${try(each.value.subnet, "?")} » invalide — attendu ${var.tenant_subnet_prefix}.<1..254>.0/24."
    }
    precondition {
      condition     = each.value.port_block[0] >= var.tenant_pub_port_min && each.value.port_block[1] <= var.tenant_pub_port_max
      error_message = "Tenant ${each.key} : port_block ${jsonencode(each.value.port_block)} hors de la plage publique [${var.tenant_pub_port_min}, ${var.tenant_pub_port_max}]."
    }
    precondition {
      condition = alltrue([
        for f in try(each.value.forwards, []) :
        f.pub_port >= each.value.port_block[0] && f.pub_port <= each.value.port_block[1] && contains([for vm in each.value.vms : vm.vmid], f.vmid)
      ])
      error_message = "Tenant ${each.key} : un forward a un pub_port hors de son port_block ${jsonencode(each.value.port_block)} ou pointe un vmid inconnu."
    }
    precondition {
      condition = alltrue([
        for vm in each.value.vms :
        vm.vmid >= each.value.vmid_block[0] && vm.vmid <= each.value.vmid_block[1]
      ])
      error_message = "Tenant ${each.key} : un vmid est hors du vmid_block ${jsonencode(each.value.vmid_block)}."
    }
    precondition {
      condition = alltrue([
        for p in try(each.value.proxy, []) :
        contains([for vm in each.value.vms : vm.vmid], p.vmid) && can(regex("^[a-zA-Z0-9.-]+$", p.domain)) && (try(p.http, false) || try(p.https, false))
        && try(p.http_port, 80) >= 1 && try(p.http_port, 80) <= 65535 && try(p.https_port, 443) >= 1 && try(p.https_port, 443) <= 65535
      ])
      error_message = "Tenant ${each.key} : une entrée proxy pointe un vmid inconnu, un domaine invalide, un port backend hors [1,65535], ou n'ouvre ni 80 ni 443."
    }
  }
}

resource "proxmox_virtual_environment_vm" "tenant" {
  for_each = local.tenant_vms

  name      = each.value.name # nom PVE = le champ « name » du tenant (vmid reste unique)
  vm_id     = each.value.vmid # EXPLICITE : évite le générateur d'id aléatoire de bpg
  node_name = var.pve_node    # (lock /tmp problématique sur le runner)
  pool_id   = var.tenant_pool
  tags      = ["tenant", each.value.tenant, "managed", var.tenant_env]
  # L'alimentation N'EST PAS un état terraform : la WebUI la pilote en IMPÉRATIF
  # (broker back -> API Proxmox) et lit le statut LIVE depuis le PVE. On pose juste
  # une valeur à la CRÉATION (VM éteinte : le tenant la démarre quand il veut) puis
  # on l'ignore (cf. ignore_changes) -> aucun reconcile ne rallume/coupe une VM.
  started = false # créée éteinte (cloud-init s'exécute au 1er démarrage)
  on_boot = false # créée sans autostart ; la WebUI pose onboot=1 au 1er « Démarrer »
  # (et onboot=0 à l'arrêt) -> l'état SURVIT à un reboot de l'hôte
  # JAMAIS redémarrer une VM tenant pour appliquer un changement (ex. cpu/ram après un
  # resize client) : bpg POSE la conf (pending) et l'applique au prochain reboot DÉCIDÉ
  # PAR LE CLIENT. Cohérent avec le modèle « alimentation hors-terraform ». Le disque, lui,
  # s'agrandit à chaud (pas de reboot requis).
  reboot_after_update = false

  # Clone PLEIN du template de l'OS (disque indépendant de la source).
  clone {
    vm_id = lookup(local.os_templates, each.value.os, 0)
    full  = true
  }

  lifecycle {
    # Le pool est posé à la CRÉATION. On l'ignore ensuite : bpg réémet sinon un
    # « ajout au pool » à chaque update (nom, cpu...) -> Proxmox 500 « already a pool
    # member » (l'ajout au pool n'est pas idempotent côté PVE).
    # user_account (clé SSH / password) : on NE TOUCHE PAS les VM existantes quand le
    # tenant change sa clé -> sinon bpg redémarre la VM (RISQUÉ pour un client, et
    # cloud-init ne ré-applique qu'au 1er boot de toute façon). La nouvelle clé ne
    # vaut donc que pour les NOUVELLES VM ; l'ip_config reste modifiable.
    # started/on_boot : posés à la création puis PILOTÉS hors-terraform (WebUI -> API
    # Proxmox). Les ignorer -> le reconcile ne touche JAMAIS l'alimentation (une VM
    # éteinte le reste, une VM allumée le reste).
    ignore_changes = [pool_id, initialization[0].user_account, started, on_boot]

    precondition {
      condition     = contains(keys(local.os_templates), each.value.os)
      error_message = "OS « ${each.value.os} » absent du catalogue PVE (templates « tmpl-* »). Ajoute-le côté proxmox-vps-hosting puis « bash deploy.sh runner »."
    }
    precondition {
      condition     = each.value.ssh_key != null || each.value.password != null
      error_message = "VM « ${each.key} » : il faut au moins une ssh_key OU un password."
    }
  }

  # Les cloud images n'ont pas forcément l'agent invité -> ne pas attendre l'IP.
  agent {
    enabled = false
  }

  cpu {
    cores = each.value.cpu
    type  = "host"
  }

  memory {
    dedicated = each.value.ram
  }

  disk {
    datastore_id = var.vm_disk_datastore
    interface    = "scsi0"
    size         = each.value.disk
  }

  # NIC sur le bridge VLAN-aware, TAGUÉE du VLAN du tenant (isolation L2). La
  # passerelle (10.120.<net_id>.1) est la sous-interface eth3.<vlan> posée sur le
  # pare-feu par le broker tenant-vlan.
  network_device {
    bridge  = var.tenant_bridge
    vlan_id = var.tenant_vlan_base + each.value.net_id
  }

  initialization {
    datastore_id = var.vm_disk_datastore

    # IP statique dans le subnet du tenant ; passerelle = la sous-interface VLAN du fw.
    ip_config {
      ipv4 {
        address = each.value.address
        gateway = each.value.gateway
      }
    }

    user_account {
      username = each.value.user
      keys     = each.value.ssh_key != null ? [trimspace(each.value.ssh_key)] : null
      password = each.value.password # NULL si absent (compte verrouillé)
    }

    # VM en CLÉ seule (pas de password) -> snippet key-only = PasswordAuthentication off.
    # VM AVEC password -> snippet pwauth = PasswordAuthentication ON (sinon le login par
    # mot de passe ne marcherait pas : les images cloud sont souvent en pwauth off).
    vendor_data_file_id = each.value.password == null ? var.tenant_keyonly_vendor_id : var.tenant_pwauth_vendor_id
  }
}

output "tenants_deployes" {
  description = "VM tenant déployées (clé tenant-vm)"
  value       = sort(keys(proxmox_virtual_environment_vm.tenant))
}

# Travail des brokers du fw, consommé par le réconciliateur (tofu output -json) :
output "broker_vlans" {
  description = "net_id distincts -> le runner appelle « vlan add <net_id> » par valeur"
  value       = local.broker_vlans
}

output "broker_forwards" {
  description = "publications de ports -> « netrules add <pub_ip> <pub_port> <ip> <port> »"
  value       = local.broker_forwards
}

output "broker_proxies" {
  description = "reverse-proxy : domaine -> backend (conf nginx + flux fw revproxy->backend)"
  value       = local.broker_proxies
}

# vmids RÉELLEMENT présents dans le state (= VM créées). Le réconciliateur compare
# au désiré : un vmid désiré absent d'ici = la VM n'a pas pu être créée -> error.
output "tenant_ready_vmids" {
  description = "vmids des VM créées (présentes dans le state)"
  value       = sort([for k, vm in proxmox_virtual_environment_vm.tenant : vm.vm_id])
}
