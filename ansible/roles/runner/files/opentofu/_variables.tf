# ===========================================================================
# Cibles côté PVE (déjà créées par proxmox-vps-hosting) + chemin de la donnée tenant.
# ===========================================================================

# Fourni par le workflow : -var="tenants_file=$GITHUB_WORKSPACE/tenants.yml"
# (le code tofu est dans /opt/tenants, la donnée vient du checkout vps-tenants).
variable "tenants_file" {
  description = "Chemin du tenants.yml (checkout vps-tenants)"
  type        = string
}

# Mots de passe VM DÉCHIFFRÉS (par vmid), fournis par le runner au reconcile : il
# déchiffre tenants.yml.vms[].password_enc (age, clé privée runner) et passe la map
# en -var-file. tofu ne lit JAMAIS de mot de passe en clair depuis tenants.yml.
variable "vm_passwords" {
  description = "map vmid(string) -> mot de passe clair (déchiffré par le runner)"
  type        = map(string)
  default     = {}
  sensitive   = true
}

variable "pve_node" {
  description = "Nœud Proxmox cible"
  type        = string
  default     = "pve"
}

variable "tenant_pool" {
  description = "Pool Proxmox des VM tenant (le token n'a de droits QUE sur ce pool)"
  type        = string
  default     = "prod-tenants"
}

variable "vm_disk_datastore" {
  description = "Datastore des disques de VM tenant"
  type        = string
  default     = "vm-storage"
}

variable "tenant_bridge" {
  description = "Bridge VLAN-aware des VM tenant (1 VLAN par client). Trunk porté par la patte net3 du pare-feu."
  type        = string
  default     = "vmbr3"
}

variable "tenant_vlan_base" {
  description = "Base des VLAN tenant : vlan = base + net_id (cf. networks.tenants.vlan_base)"
  type        = number
  default     = 1000
}

variable "tenant_subnet_prefix" {
  description = "2 premiers octets du supernet tenant (cf. networks.tenants.supernet). Valide les subnets et évite la collision prod/preprod sur le PVE partagé."
  type        = string
  default     = "10.120"
}

variable "tenant_env" {
  description = "Environnement (prod|preprod) — posé en tag Proxmox sur les VM tenant pour les distinguer sur le PVE partagé."
  type        = string
  default     = "prod"
}

variable "tenant_public_ip" {
  description = "IP publique par défaut des publications de ports (DNAT) si non précisée par le forward. = IP home du pare-feu."
  type        = string
  default     = "192.168.50.152"
}

# Snippet cloud-init « key-only » (ssh_pwauth=false), uploadé par le tofu plateforme.
# Référencé (par id) sur les VM tenant SANS mot de passe -> PasswordAuthentication off.
variable "tenant_keyonly_vendor_id" {
  description = "ID du snippet key-only (uploadé côté plateforme)"
  type        = string
  default     = "local:snippets/tenant-keyonly.yaml"
}

# Snippet cloud-init « password » (ssh_pwauth=true), uploadé par le tofu plateforme.
# Référencé sur les VM tenant AVEC mot de passe -> PasswordAuthentication ON (sinon le
# login par mot de passe ne marcherait pas, les images cloud étant souvent en pwauth off).
variable "tenant_pwauth_vendor_id" {
  description = "ID du snippet password-auth (uploadé côté plateforme)"
  type        = string
  default     = "local:snippets/tenant-pwauth.yaml"
}

# --- Plage publique GLOBALE des ports tenant (les blocs par tenant — port_block —
#     sont des intervalles [lo,hi] explicites dans tenants.yml, validés dedans). ----
variable "tenant_pub_port_min" {
  type    = number
  default = 30000
}

variable "tenant_pub_port_max" {
  type    = number
  default = 49151
}
