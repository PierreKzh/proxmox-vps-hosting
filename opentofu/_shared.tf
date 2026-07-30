# ===========================================================================
# Variables PARTAGÉES avec Ansible : lues depuis variables/ (à la racine du repo).
#   variables/vars.yml            : BASE partagée (env-agnostique, clair)
#   variables/env/<env>.yml       : OVERLAY par env (machines, networks, webui…)
#   variables/secrets[.<env>].sops.yml : secrets (chiffrés SOPS), par env
# L'env est choisi par var.env (défaut prod) ; deploy.sh le fixe + le workspace.
# Voir docs/PREPROD.md.
# ===========================================================================

# Environnement cible : sélectionne l'overlay + le fichier secrets. Le state est
# en plus isolé par WORKSPACE (default=prod, preprod) — cf. deploy.sh.
variable "env" {
  description = "Environnement (prod | preprod). Choisit l'overlay variables/env/<env>.yml + le fichier secrets."
  type        = string
  default     = "prod"
}

# Fichier secrets par env : variables/env/secrets.<env>.sops.yml (une clé age
# distincte par env, cf. .sops.yml à la racine). Valeurs 100 % distinctes.
locals {
  is_prod      = var.env == "prod"
  secrets_file = "env/secrets.${var.env}.sops.yml"
}

# Déchiffrement SOPS (clé age : ~/.config/sops/age/keys.txt ou $SOPS_AGE_KEY_FILE).
data "sops_file" "secrets" {
  source_file = "${path.module}/../variables/${local.secrets_file}"
}

locals {
  # BASE (vars.yml) + OVERLAY (env/<env>.yml) — merge SHALLOW (clés de 1er niveau,
  # l'overlay gagne). Tout le reste du code lit local.shared.* comme avant.
  shared = merge(
    yamldecode(file("${path.module}/../variables/vars.yml")),
    yamldecode(file("${path.module}/../variables/env/${var.env}.yml")),
  )
  secrets = data.sops_file.secrets.data

  # Décalage des VMID par env (prod: 0 ; preprod: 100 -> 300-series).
  vmid_offset = local.shared.vmid_offset

  # Bridges Proxmox (source unique : variables/vars.yml -> bridges).
  bridge_home    = local.shared.bridges.home
  bridge_infra   = local.shared.bridges.infra
  bridge_dmz     = local.shared.bridges.dmz
  bridge_tenants = local.shared.bridges.tenants

  # Masques réseau (partie après le "/") dérivés des sous-réseaux.
  home_mask  = split("/", local.shared.networks.home.subnet)[1]
  infra_mask = split("/", local.shared.networks.infra.subnet)[1]

  # Valeurs dérivées du fichier partagé (utilisées dans les ressources).
  pve_node         = local.shared.machines.pve.node
  pve_endpoint     = "https://${local.shared.machines.pve.host}:8006/"
  fw_home_ip_cidr  = "${local.shared.machines.fw.host}/${local.home_mask}"
  fw_home_gateway  = local.shared.networks.home.gateway
  fw_infra_ip_cidr = "${local.shared.networks.infra.gateway_ip}/${local.infra_mask}"

  # Utilisateur cloud-init / SSH : identique sur fw, vpn et runner ("debian").
  ci_user = local.shared.machines.fw.user

  # Conteneur DDNS (réseau infra, passerelle = la VM pare-feu).
  ddns_ip_cidr = "${local.shared.machines.ddns.host}/${local.infra_mask}"
  ddns_gateway = local.shared.networks.infra.gateway_ip

  # Conteneur relais mail (réseau infra, passerelle = la VM pare-feu).
  mail_ip_cidr = "${local.shared.machines.mail.host}/${local.infra_mask}"
  mail_gateway = local.shared.networks.infra.gateway_ip

  # VM WireGuard (réseau infra, passerelle = la VM pare-feu).
  vpn_ip_cidr = "${local.shared.machines.vpn_infra.host}/${local.infra_mask}"
  vpn_gateway = local.shared.networks.infra.gateway_ip

  # VM runner (réseau infra, passerelle = la VM pare-feu).
  runner_ip_cidr = "${local.shared.machines.runner.host}/${local.infra_mask}"
  runner_gateway = local.shared.networks.infra.gateway_ip

  # VM reverse-proxy (DMZ, passerelle = la VM pare-feu côté DMZ = 10.130.0.1).
  revproxy_ip_cidr = "${local.shared.machines.revproxy.host}/${split("/", local.shared.networks.dmz.zones.revproxy.subnet)[1]}"
  revproxy_gateway = local.shared.networks.dmz.zones.revproxy.gateway_ip
  revproxy_vlan    = local.shared.networks.dmz.zones.revproxy.vlan

  # WebUI back (infra, passerelle = la VM pare-feu côté infra).
  webui_back_ip_cidr = "${local.shared.machines.webui_back.host}/${local.infra_mask}"
  webui_back_gateway = local.shared.networks.infra.gateway_ip

  # WebUI front (DMZ, zone webui VLAN 31, passerelle = eth2.31 = 10.130.1.1).
  webui_front_ip_cidr = "${local.shared.machines.webui_front.host}/${split("/", local.shared.networks.dmz.zones.webui.subnet)[1]}"
  webui_front_gateway = local.shared.networks.dmz.zones.webui.gateway_ip
  webui_front_vlan    = local.shared.networks.dmz.zones.webui.vlan


  # Clé SSH publique d'administration (injectée via cloud-init).
  admin_ssh_pubkey = local.shared.admin_ssh_pubkey

  # User SSH du PVE (non secret) : vient de variables/vars.yml.
  pve_ssh_username = local.shared.machines.pve.user

  # Secrets (variables/env/secrets.<env>.sops.yml).
  pve_root_password = local.secrets.pve_root_password
  firewall_password = local.secrets.firewall_password
  # ddns/vpn/mail : services PROD-only (preprod ne les déploie pas) -> absents de
  # secrets.preprod.sops.yml. try(...) évite « Missing map element » pour un env qui
  # n'a pas ces clés ; les VM correspondantes ne sont de toute façon pas ciblées.
  ddns_password        = try(local.secrets.ddns_password, null)
  vpn_password         = try(local.secrets.vpn_password, null)
  mail_password        = try(local.secrets.mail_password, null)
  runner_password      = local.secrets.runner_password
  revproxy_password    = local.secrets.revproxy_password
  webui_front_password = local.secrets.webui_front_password
  webui_back_password  = local.secrets.webui_back_password
}

# ===========================================================================
# Références FOUNDATION (bridges / image / snippets) — désormais PAR ENV.
# Chaque env crée SA propre foundation (count=1, noms distincts/suffixés) : plus de
# propriété-prod, plus de référence statique. prod et preprod sont indépendants
# (preprod se déploie SANS prod). Le PVE physique reste le seul substrat commun.
# ===========================================================================
locals {
  ref_bridge_infra    = proxmox_virtual_environment_network_linux_bridge.infra[0].name
  ref_bridge_dmz      = proxmox_virtual_environment_network_linux_bridge.dmz[0].name
  ref_bridge_tenants  = proxmox_virtual_environment_network_linux_bridge.tenants[0].name
  ref_debian_image    = proxmox_virtual_environment_download_file.debian_cloud[0].id
  ref_fw_vendor       = proxmox_virtual_environment_file.fw_vendor_data[0].id
  ref_platform_vendor = proxmox_virtual_environment_file.platform_vendor_data[0].id
}
