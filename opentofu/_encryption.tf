# ===========================================================================
# Chiffrement natif du state OpenTofu (fonctionnalité native >= 1.7).
#
# Le terraform.tfstate (et les fichiers de plan) sont chiffrés AU REPOS avec une
# clé dérivée d'une passphrase (PBKDF2 -> AES-GCM). OpenTofu chiffre AVANT
# d'écrire sur le disque : aucun plaintext n'y atterrit jamais. Le state chiffré
# peut donc être versionné et poussé sur GitHub sans fuite de secrets.
#
# State UNIQUE « platform » (toute la plateforme d'un bloc) : on déploie et on
# détruit la plateforme d'un bloc. Le state des TENANTS reste séparé et distant
# (CI GitHub Actions), piloté par le runner — cf. docs/ARCHITECTURE.md.
#
# IMPORTANT : la passphrase NE peut PAS venir du data source SOPS (_shared.tf) :
# le bloc encryption est évalué trop tôt (avant le graphe). Elle est fournie en
# VARIABLE D'ENTRÉE via l'env TF_VAR_state_passphrase, injectée depuis
# variables/env/secrets.<env>.sops.yml (clé tofu_state_passphrase) par deploy.sh —
# ou exportée à la main.
#
# Limites assumées (homelab solo) : pas de verrouillage (ne pas lancer deux
# apply en parallèle) ; un state chiffré ne se merge pas (committer depuis un
# seul poste à la fois, git pull avant apply). La passphrase = joyau : la perdre
# rend le state illisible -> SAUVEGARDE dans KeePass (comme la clé age).
# ===========================================================================

variable "state_passphrase" {
  description = "Passphrase de chiffrement du state (PBKDF2, min. 16 car.). Source : variables/env/secrets.<env>.sops.yml -> tofu_state_passphrase, via TF_VAR_state_passphrase."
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
