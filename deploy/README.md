# Tomato Live — Azure Production Deployment Guide (Phase 10)

This directory deploys **two logically isolated Docker Compose stacks** (`eval` and `demo`) behind a single **Caddy** HTTPS reverse proxy on one **Azure for Students Linux VM**, using the Azure public IP DNS label (no purchased domain required). The React/Vite frontend deploys separately to **Vercel**.

## Topology

| Stack | Compose File | Network | Exposed via Caddy |
| :--- | :--- | :--- | :--- |
| Proxy | `deploy/docker-compose.proxy.yml` | `tomato_proxy` (`172.30.0.10`) | Ports `80/tcp`, `443/tcp`, `443/udp` |
| Evaluation | `deploy/docker-compose.eval.yml` | `eval_internal` + `tomato_proxy` | Root `https://<host>/*` (`eval-api:8000`) |
| Demo | `deploy/docker-compose.demo.yml` | `demo_internal` + `tomato_proxy` | Allowlisted `https://<host>/demo/{health,health/ready,api/demo/*}` only |

- Evaluation and Demo each have their own **PostgreSQL 16 volume**, **Redis 7 volume**, **dedicated dispatch worker**, **JWT signing secret**, and **payment webhook secret**.
- Demo internal routes (`/demo/api/eval/*`, `/demo/api/payments/*`, `/demo/api/orders/*`, `/demo/api/riders/*`, `/demo/api/auth/*`) return **`404`** at Caddy. `SimulationEngine` talks to `http://127.0.0.1:8000` inside `demo-api`.
- Public demo runs default to **`DEMO_ALLOWED_PRESETS=quick`** and **`DEMO_MAX_CONCURRENT_RUNS=1`**.
- **PostgreSQL, Redis, and raw Uvicorn port `8000` are never published on the host.**
- **Single-instance constraint:** `DemoController` holds run state in process memory; keep `demo-api` at exactly 1 replica.

---

## 1. Azure Account & Cost Verification (Before Creating Anything)

Verify your **Azure for Students** subscription first via Azure Portal or Azure CLI:

```powershell
# Install Azure CLI (official Windows installer via winget; run only with user approval)
winget install --exact --id Microsoft.AzureCLI

# Authenticate interactively
az login

# Verify active subscription, spending limit, and quota
az account show --output table
az account list --output table
az vm list-usage --location centralindia --output table
```

Check in **Azure Portal → Cost Management + Billing → Subscriptions / Credits**:
1. Subscription offer is **Azure for Students** and status is **Active**.
2. **Spending limit is ON** (prevents any out-of-pocket charges; services suspend when credits run out).
3. Confirm the **exact currency** of your remaining credit balance (e.g. `₹9,291 INR` ≈ `$100 USD`, *not* `$9,291 USD`).
4. Confirm regional availability/quota for `Standard_B2als_v2` and `Standard_B2ls_v2` in `centralindia` (or another economical region):

```powershell
az vm list-skus --location centralindia --size Standard_B2 --output table
```

Do **not** remove the spending limit, upgrade to Pay-As-You-Go, buy reservations, or select Marketplace images with licensing fees.

---

## 2. Provisioning the Azure Linux VM (After Approval)

Replace `<YOUR_PUBLIC_IP>/32` with your current trusted IP for SSH restriction, and choose a globally unique DNS label (e.g., `tomato-live-demo`).

```bash
RG="tomato-live-rg"
LOC="centralindia"
VM="tomato-live-vm"
DNS_LABEL="tomato-live-arrow"
VM_SIZE="Standard_B2als_v2"   # Fallback: Standard_B2ls_v2
ADMIN_USER="azureuser"
SSH_CIDR="<YOUR_PUBLIC_IP>/32"

az group create --name "$RG" --location "$LOC"

az vm create \
  --resource-group "$RG" \
  --name "$VM" \
  --location "$LOC" \
  --image Ubuntu2404 \
  --size "$VM_SIZE" \
  --admin-username "$ADMIN_USER" \
  --generate-ssh-keys \
  --public-ip-sku Standard \
  --public-ip-address-dns-name "$DNS_LABEL" \
  --os-disk-size-gb 32 \
  --storage-sku StandardSSD_LRS \
  --nsg-rule NONE

# NSG rules: allow ONLY 80, 443, and restricted 22
NSG="$(az network nsg list -g "$RG" --query '[0].name' -o tsv)"
az network nsg rule create -g "$RG" --nsg-name "$NSG" -n AllowSSH \
  --priority 1000 --protocol Tcp --destination-port-ranges 22 \
  --source-address-prefixes "$SSH_CIDR" --access Allow
az network nsg rule create -g "$RG" --nsg-name "$NSG" -n AllowHTTP \
  --priority 1010 --protocol Tcp --destination-port-ranges 80 \
  --source-address-prefixes '*' --access Allow
az network nsg rule create -g "$RG" --nsg-name "$NSG" -n AllowHTTPS \
  --priority 1020 --protocol Tcp --destination-port-ranges 443 \
  --source-address-prefixes '*' --access Allow
az network nsg rule create -g "$RG" --nsg-name "$NSG" -n AllowHTTP3 \
  --priority 1030 --protocol Udp --destination-port-ranges 443 \
  --source-address-prefixes '*' --access Allow

az vm show -d -g "$RG" -n "$VM" --query "{publicIp:publicIps, fqdn:fqdns}" -o table
```

Public hostname will be: `https://<DNS_LABEL>.<LOC>.cloudapp.azure.com`.

---

## 3. Server Bootstrap & Secret Configuration

SSH into the VM, clone the repository, and run bootstrap step 1:

```bash
ssh azureuser@<DNS_LABEL>.<LOC>.cloudapp.azure.com
git clone https://github.com/Arrow2520/tomato-live-backend.git
cd tomato-live-backend
chmod +x deploy/*.sh
sudo ./deploy/bootstrap.sh --prepare-only
```

Create the three gitignored env files on the server (never commit them):

```bash
cp deploy/.env.proxy.example deploy/.env.proxy
cp deploy/.env.eval.example  deploy/.env.eval
cp deploy/.env.demo.example  deploy/.env.demo
chmod 600 deploy/.env.proxy deploy/.env.eval deploy/.env.demo
```

Generate independent random secrets directly on the VM:

```bash
# Run once per placeholder — use distinct values for eval vs demo!
openssl rand -hex 24   # POSTGRES_PASSWORD (URL-safe hex)
openssl rand -hex 32   # JWT_SECRET (64 chars)
openssl rand -hex 32   # Demo PAYMENT_WEBHOOK_SECRET (eval keeps whsec_aiopen_r2_test)
```

Edit `deploy/.env.proxy`, `deploy/.env.eval`, and `deploy/.env.demo` to replace every `REPLACE_WITH_*` placeholder, set `SITE_DOMAIN`, `ACME_EMAIL`, and `CORS_ALLOW_ORIGINS` (your exact Vercel origin).

### Entering the Groq API Key Safely (Deferred Until Authorized)

Keep `GROQ_API_KEY=` blank initially so AI support uses its deterministic fallback cleanly. When you explicitly authorize live Groq verification, enter the key **directly on the Azure VM** without echoing it into shell history:

```bash
read -rsp "Enter GROQ_API_KEY for eval stack: " GROQ_KEY && echo
GROQ_KEY="$GROQ_KEY" python3 -c '
import os, pathlib
p = pathlib.Path("deploy/.env.eval")
lines = [l for l in p.read_text().splitlines() if not l.startswith("GROQ_API_KEY=")]
lines.append("GROQ_API_KEY=" + os.environ["GROQ_KEY"])
p.write_text("\n".join(lines) + "\n")
'
unset GROQ_KEY
chmod 600 deploy/.env.eval
docker compose -f deploy/docker-compose.eval.yml --env-file deploy/.env.eval up -d api
```

Never place `GROQ_API_KEY` in Git, Docker build args, Vercel/frontend variables, or logs.

---

## 4. Start & Verify

```bash
sudo ./deploy/bootstrap.sh
./deploy/verify_health.sh https://<DNS_LABEL>.<LOC>.cloudapp.azure.com https://<your-app>.vercel.app
```

Check running status and resource usage:

```bash
docker ps --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"
docker stats --no-stream
```

---

## 5. Updating & Rollback

```bash
cd ~/tomato-live-backend
./deploy/backup_restore.sh backup eval
./deploy/backup_restore.sh backup demo
git pull --ff-only origin main
docker compose -f deploy/docker-compose.eval.yml --env-file deploy/.env.eval up -d --build
docker compose -f deploy/docker-compose.demo.yml --env-file deploy/.env.demo up -d
./deploy/verify_health.sh https://<DNS_LABEL>.<LOC>.cloudapp.azure.com https://<your-app>.vercel.app
```

To roll back, `git checkout <previous-commit>`, rebuild/restart both stacks, and (if a migration must be reversed) restore the matching `.dump` file using `./deploy/backup_restore.sh restore <eval|demo> <file>`.

---

## 6. Vercel Frontend Deployment (After Azure HTTPS Is Live)

Import `https://github.com/Arrow2520/tomato-live-backend` in Vercel:
- **Root Directory:** `frontend`
- **Framework Preset:** `Vite`
- **Build Command:** `npm run build`
- **Output Directory:** `dist`
- **Environment Variable (Production):**
  - `VITE_API_BASE_URL` = `https://<DNS_LABEL>.<LOC>.cloudapp.azure.com/demo`

Never add any secrets as `VITE_*` variables. After Vercel assigns the production URL (`https://<app>.vercel.app`), set that exact origin in `CORS_ALLOW_ORIGINS` inside `deploy/.env.demo` (and `deploy/.env.eval` if desired) and recreate the `api` container.

---

## 7. Backup & Restore

```bash
./deploy/backup_restore.sh backup eval
./deploy/backup_restore.sh backup demo
./deploy/backup_restore.sh restore eval backups/eval-<timestamp>.dump
```

Store off-VM copies of important dumps securely (never commit them). Redis stores ephemeral presence, Pub/Sub, and rate-limit counters; AOF persistence is enabled for clean container restarts.

---

## 8. Cleanup After January 31, 2027

To stop **all** billing (remember Standard Static Public IPv4 bills even while a VM is deallocated):

```powershell
az group delete --name tomato-live-rg --yes --no-wait
```
