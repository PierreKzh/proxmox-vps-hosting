# vps-tenants: starter content for the tenants repository

Copy these files to the root of a **new, private** GitHub repository. Do not make it public: it will hold your users' data, and a self-hosted runner is attached to it.

You only create `tenants.yml` (empty) and `.gitignore`. The platform adds the rest:

| File | Written by | Contents |
|---|---|---|
| `tenants.yml` | web UI back end | Desired state: VMs, ports, domains (plain text) |
| `app-data.yml` | web UI back end | Accounts and invites (SOPS-encrypted) |
| `audit-log.yml` | web UI back end | Audit log (SOPS-encrypted) |
| `.sops.yaml` | web UI back end | Encryption rules |
| `.github/workflows/ci.yml` | Ansible (`runner` role) | Starts the runner when `tenants.yml` changes |
| `terraform.tfstate` | runner | OpenTofu state (encrypted) |

The format of `tenants.yml` is documented in [`tenants.example.yml`](../../ansible/roles/runner/files/opentofu/tenants.example.yml).
