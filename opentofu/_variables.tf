# ===========================================================================
# Variables OpenTofu-only (les valeurs partagées et les secrets sont dans
# _shared.tf, lus depuis ../variables/vars.yml + les secrets.<env>.sops.yml).
# State UNIQUE « platform » : variables de toute la plateforme.
# ===========================================================================

# --- Image cloud Debian -----------------------------------------------------
variable "debian_image_url" {
  description = "URL de l'image cloud Debian 13 (Trixie) generic amd64 qcow2"
  type        = string
  default     = "https://cloud.debian.org/images/cloud/trixie/latest/debian-13-generic-amd64.qcow2"
}

variable "debian_image_file_id" {
  description = "ID de l'image qcow2 importée (réutilisée par le runner sans recréer le download)"
  type        = string
  default     = "local:import/debian-13-generic-amd64.qcow2"
}

variable "image_datastore" {
  description = "Datastore où stocker l'image téléchargée (ISO/snippets)"
  type        = string
  default     = "local"
}

variable "vm_disk_datastore" {
  description = "Datastore où poser le disque de la VM"
  type        = string
  default     = "vm-storage"
}

# --- Accès SSH du provider au PVE -------------------------------------------
variable "pve_ssh_private_key_path" {
  description = "Clé privée SSH (SANS passphrase) du provider pour le SSH vers le PVE (snippets, import d'image, bridge)"
  type        = string
  default     = "~/.ssh/id_ed25519"
}

# NB : les bridges (vmbrX) ne sont PLUS des variables ici. Source unique =
# variables/vars.yml -> bridges, exposés en locals (cf. _shared.tf :
# local.bridge_home / bridge_infra / bridge_dmz / bridge_tenants).

# --- VM pare-feu ------------------------------------------------------------
variable "fw_vm_id" {
  description = "VMID de la VM pare-feu"
  type        = number
  default     = 200
}

variable "fw_vm_name" {
  description = "Nom de la VM pare-feu"
  type        = string
  default     = "firewall"
}

variable "fw_cores" {
  type    = number
  default = 2
}

variable "fw_memory" {
  description = "RAM en Mo (1 Go suffit : ~260 Mo utilisés réels, le reste est du cache)"
  type        = number
  default     = 1024
}

variable "fw_disk_size" {
  description = "Taille disque en Go"
  type        = number
  default     = 10
}

# --- Conteneur LXC dynamic DNS ----------------------------------------------
variable "ddns_ct_id" {
  description = "VMID du conteneur DDNS"
  type        = number
  default     = 201
}

variable "ddns_ct_name" {
  description = "Hostname du conteneur DDNS"
  type        = string
  default     = "ddns"
}

variable "ddns_template_url" {
  description = "URL du template LXC Debian 13 (cf. download.proxmox.com/images/system/)"
  type        = string
  default     = "http://download.proxmox.com/images/system/debian-13-standard_13.1-2_amd64.tar.zst"
}

variable "ddns_cores" {
  type    = number
  default = 1
}

variable "ddns_memory" {
  description = "RAM en Mo"
  type        = number
  default     = 256
}

variable "ddns_disk_size" {
  description = "Taille disque en Go"
  type        = number
  default     = 4
}

# --- Conteneur LXC relais mail ----------------------------------------------
variable "mail_ct_id" {
  description = "VMID du conteneur relais mail"
  type        = number
  default     = 203
}

variable "mail_ct_name" {
  description = "Hostname du conteneur relais mail"
  type        = string
  default     = "mail"
}

variable "mail_cores" {
  type    = number
  default = 1
}

variable "mail_memory" {
  description = "RAM en Mo"
  type        = number
  default     = 256
}

variable "mail_disk_size" {
  description = "Taille disque en Go"
  type        = number
  default     = 4
}

# --- VM WireGuard (serveur VPN d'accès à l'infra) ---------------------------
variable "vpn_vm_id" {
  description = "VMID de la VM WireGuard"
  type        = number
  default     = 202
}

variable "vpn_vm_name" {
  type    = string
  default = "vpn"
}

variable "vpn_cores" {
  type    = number
  default = 2
}

variable "vpn_memory" {
  description = "RAM en Mo"
  type        = number
  default     = 1024
}

variable "vpn_disk_size" {
  description = "Taille disque en Go"
  type        = number
  default     = 10
}

# --- VM runner GitHub Actions -----------------------------------------------
variable "runner_vm_id" {
  type    = number
  default = 204
}

variable "runner_vm_name" {
  type    = string
  default = "runner"
}

variable "runner_cores" {
  type    = number
  default = 2
}

variable "runner_memory" {
  description = "RAM en Mo (runner + tofu + ansible)"
  type        = number
  default     = 2048
}

variable "runner_disk_size" {
  description = "Taille disque en Go (outils + _work du runner)"
  type        = number
  default     = 20
}

# --- VM reverse-proxy (DMZ) -------------------------------------------------
variable "revproxy_vm_id" {
  type    = number
  default = 206
}

variable "revproxy_vm_name" {
  type    = string
  default = "revproxy"
}

variable "revproxy_cores" {
  type    = number
  default = 1
}

variable "revproxy_memory" {
  description = "RAM en Mo"
  type        = number
  default     = 512
}

variable "revproxy_disk_size" {
  description = "Taille disque en Go"
  type        = number
  default     = 10
}

# --- VM WebUI back (infra) --------------------------------------------------
variable "webui_back_vm_id" {
  type    = number
  default = 207
}
variable "webui_back_vm_name" {
  type    = string
  default = "webui-back"
}
variable "webui_back_cores" {
  type    = number
  default = 1
}
variable "webui_back_memory" {
  description = "RAM en Mo"
  type        = number
  default     = 1024
}
variable "webui_back_disk_size" {
  description = "Taille disque en Go"
  type        = number
  default     = 15
}

# --- VM WebUI front (DMZ, VLAN webui) ---------------------------------------
variable "webui_front_vm_id" {
  type    = number
  default = 208
}
variable "webui_front_vm_name" {
  type    = string
  default = "webui-front"
}
variable "webui_front_cores" {
  type    = number
  default = 1
}
variable "webui_front_memory" {
  description = "RAM en Mo"
  type        = number
  default     = 512
}
variable "webui_front_disk_size" {
  description = "Taille disque en Go"
  type        = number
  default     = 10
}
