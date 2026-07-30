# ===========================================================================
# Chiffrement natif du state OpenTofu (PBKDF2 -> AES-GCM). Le terraform.tfstate
# est chiffré AU REPOS : il est versionné dans vps-tenants et re-committé par le
# runner après chaque apply (state passé via -state au workflow). Résultat : un
# rebuild du runner repart du clone (état + passphrase) comme si de rien n'était.
#
# Passphrase = var.state_passphrase, fournie par credentials.auto.tfvars (déposé
# par Ansible, rôle runner / token.yml) — comme le token. Plus de SOPS dans le repo
# tenant. ⚠️ Passphrase = joyau : sans elle le state est illisible -> SAUVEGARDE
# (KeePass) ; source : proxmox-vps-hosting variables/env/secrets.<env>.sops.yml.
# ===========================================================================
variable "state_passphrase" {
  description = "Passphrase de chiffrement du state (PBKDF2, min. 16 car.). Via TF_VAR_state_passphrase."
  type        = string
  sensitive   = true
}

terraform {
  encryption {
    key_provider "pbkdf2" "main" {
      passphrase = var.state_passphrase
    }

    method "aes_gcm" "main" {
      keys = key_provider.pbkdf2.main
    }

    state {
      method = method.aes_gcm.main
    }

    plan {
      method = method.aes_gcm.main
    }
  }
}
