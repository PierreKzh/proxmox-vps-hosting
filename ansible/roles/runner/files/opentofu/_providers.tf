# ===========================================================================
# Provider Proxmox (bpg) — CLONE les templates en VM tenant. Auth par TOKEN scopé
# (pool tenant de l'env : prod-tenants / preprod-tenants) : PAS root, PAS de SSH. Les valeurs viennent d'un fichier
# credentials.auto.tfvars déposé par Ansible (rôle runner / token.yml), à côté de
# ce code — config en FICHIER, jamais dans le repo tenant.
# ===========================================================================
variable "proxmox_endpoint" {
  description = "Endpoint API du PVE"
  type        = string
  default     = "https://192.168.50.150:8006/"
}

variable "proxmox_api_token" {
  description = "Token API scopé (forme user@realm!tokenid=secret). Fourni par credentials.auto.tfvars."
  type        = string
  sensitive   = true
}

variable "proxmox_insecure" {
  description = "Accepter le certificat auto-signé du PVE"
  type        = bool
  default     = true
}

provider "proxmox" {
  endpoint  = var.proxmox_endpoint
  api_token = var.proxmox_api_token
  insecure  = var.proxmox_insecure
}
