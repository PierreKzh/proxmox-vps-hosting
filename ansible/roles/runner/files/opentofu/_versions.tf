# ===========================================================================
# Code OpenTofu des TENANTS — vit côté proxmox-vps-hosting (déposé sur le runner par le
# rôle runner). vps-tenants ne contient que tenants.yml + le state chiffré.
# Le provider bpg/proxmox clone les templates (cloud images) en VM tenant.
# ===========================================================================
terraform {
  required_version = ">= 1.8"

  required_providers {
    proxmox = {
      source  = "bpg/proxmox"
      version = ">= 0.66.0"
    }
  }
}
