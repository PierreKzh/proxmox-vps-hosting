# vps-tenants : contenu de départ du dépôt des locataires

Copiez ces fichiers à la racine d'un **nouveau dépôt GitHub privé**. Ne le rendez pas public : il contiendra les données de vos utilisateurs, et un runner auto-hébergé y est branché.

Vous ne créez que `tenants.yml` (vide) et `.gitignore`. La plateforme ajoute le reste :

| Fichier | Écrit par | Contenu |
|---|---|---|
| `tenants.yml` | back de la WebUI | État désiré : VM, ports, domaines (en clair) |
| `app-data.yml` | back de la WebUI | Comptes et invitations (chiffrés avec SOPS) |
| `audit-log.yml` | back de la WebUI | Journal d'audit (chiffré avec SOPS) |
| `.sops.yaml` | back de la WebUI | Règles de chiffrement |
| `.github/workflows/ci.yml` | Ansible (rôle `runner`) | Lance le runner quand `tenants.yml` change |
| `terraform.tfstate` | runner | État OpenTofu (chiffré) |

Le format de `tenants.yml` est documenté dans [`tenants.example.yml`](../../ansible/roles/runner/files/opentofu/tenants.example.yml).
