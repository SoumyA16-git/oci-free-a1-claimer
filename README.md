# OCI Always Free Ampere A1 Automatic Capacity Claimer

A safe, production-ready Python application for Windows 11 that automatically retries launching an Oracle Cloud Infrastructure (OCI) **Always Free** Ampere A1 (`VM.Standard.A1.Flex`) compute instance using the official OCI Python SDK and sends real-time Telegram notifications.

## Safety Guarantees

- **Only `VM.Standard.A1.Flex` (ARM / Ampere A1)** is ever allowed.
- **Never** launches `VM.Standard.E2.1.Micro`, `A2`, `A4`, Intel/AMD shapes, GPU instances, or paid resources.
- **Home region only**: verifies your configured region matches your tenancy's actual home region before attempting anything.
- **Always Free quota guard**: inspects existing non-terminated A1 instances and block/boot volumes across accessible compartments before every launch attempt (`2 OCPU / 12 GB RAM` default cap, `200 GB` max block storage).
- **Stops immediately after success**: once OCI accepts a creation request (`PROVISIONING`), it stops launching, monitors until `RUNNING`, fetches IPs, and notifies Telegram.
- **Dry-run by default**: `--dry-run` never calls OCI's `launch_instance` API.

---

## 1. Install Python (Windows 11)

1. Download **Python 3.11 or newer** from [python.org/downloads](https://www.python.org/downloads/).
2. Run the installer and **check "Add python.exe to PATH"**.
3. Verify in PowerShell:

```powershell
python --version
```

---

## 2. Project Setup

Open PowerShell in this project folder and run:

```powershell
.\scripts\setup.ps1
```

This creates `.venv`, installs dependencies (`oci`, `PyYAML`, `python-dotenv`, `requests`, `pytest`), and creates `config.yaml` and `.env` if they do not exist.

---

## 3. Create an OCI API Signing Key & Config File

1. Sign in to the **Oracle Cloud Console**.
2. Click your **Profile icon** (top-right) -> **My profile** (or **User Settings**).
3. Under **Resources**, click **API keys** -> **Add API key**.
4. Choose **Generate API key pair**:
   - Click **Download Private Key** (save it safely outside this project, e.g., `C:\Users\<YourName>\.oci\oci_api_key.pem`).
   - Optionally download the public key too.
   - Click **Add**.
5. Oracle displays a **Configuration File Preview**. Copy all lines (`[DEFAULT]`, `user=...`, `fingerprint=...`, `tenancy=...`, `region=...`, `key_file=...`).
6. Create the folder and file `%USERPROFILE%\.oci\config`:

```ini
[DEFAULT]
user=ocid1.user.oc1..aaaaaaa...
fingerprint=aa:bb:cc:dd:...
tenancy=ocid1.tenancy.oc1..aaaaaaa...
region=ap-mumbai-1
key_file=C:\Users\<YourName>\.oci\oci_api_key.pem
```

> **Important:**
> - Make sure `key_file` points to the exact `.pem` file path on your Windows PC.
> - Make sure `region` is your **home region** (for example `ap-mumbai-1`, `ap-hyderabad-1`, `us-ashburn-1`, etc.).
> - **Never** copy your `.pem` private key into this project folder.

---

## 4. Create a Telegram Bot & Get Your Chat ID

### Create the Bot
1. Open Telegram and search for **@BotFather**.
2. Send `/newbot`.
3. Follow the prompts to pick a name and username ending in `bot`.
4. Copy the **Bot Token** BotFather gives you (looks like `123456789:ABCdef...`).

### Get Your Chat ID
1. Open your new bot in Telegram and click **Start** (or send it `hello`).
2. Search for **@userinfobot** (or visit `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` in a browser after messaging your bot) to get your numeric **Chat ID**.

### Add Credentials to `.env`
Open `.env` in this project folder and fill in:

```env
TELEGRAM_BOT_TOKEN=123456789:ABCdef...
TELEGRAM_CHAT_ID=987654321
```

### Test Telegram

```powershell
.\.venv\Scripts\python.exe main.py --test-telegram
```

---

## 5. Create or Verify an Existing VCN, Subnet, and SSH Key

1. **VCN & Subnet**: In Oracle Cloud Console -> **Networking** -> **Virtual Cloud Networks**, ensure you already have a VCN and a Subnet (a **Public Subnet** if you plan to set `assign_public_ip: true`).
2. **SSH Public Key (`.pub`)**: If you do not already have an SSH key pair, generate one in PowerShell:

```powershell
ssh-keygen -t ed25519 -f "$env:USERPROFILE\.ssh\oci_a1"
```

Your **public** key is at `%USERPROFILE%\.ssh\oci_a1.pub`. Only point `config.yaml` to the `.pub` file—never the private key.

---

## 6. Discover OCI Resources & Configure `config.yaml`

Run the interactive discovery wizard to verify OCI authentication, home region, availability domains, compatible ARM64 Ubuntu/Oracle Linux images, and existing VCNs/Subnets:

```powershell
.\.venv\Scripts\python.exe main.py --discover
```

The wizard lets you choose:
- Target compartment (defaults to Tenancy Root if left blank)
- **Ubuntu ARM64** or **Oracle Linux ARM64** image OCID
- Existing **Subnet OCID**
- Your SSH `.pub` key path

It can automatically save your selections into `config.yaml`.

### Validate Configuration

```powershell
.\.venv\Scripts\python.exe main.py --check-config
```

---

## 7. Running the Claimer

### Dry-Run Simulation (Safe Default)

Simulates the retry loop and quota checks without calling OCI `launch_instance`:

```powershell
.\.venv\Scripts\python.exe main.py --dry-run --once
```

Or using the PowerShell helper:

```powershell
.\scripts\start.ps1
```

### Single Live Attempt

Makes **at most one** real `launch_instance` request:

```powershell
.\.venv\Scripts\python.exe main.py --live --once
```

### Continuous Automatic Retry (Every 120 Seconds)

```powershell
.\scripts\start.ps1 -Live
```

Or directly:

```powershell
.\.venv\Scripts\python.exe main.py --live
```

Press `Ctrl+C` at any time to stop safely, or run from another PowerShell window:

```powershell
.\scripts\stop.ps1
```

### Check Status

```powershell
.\.venv\Scripts\python.exe main.py --status
```

---

## 8. Automatic Startup on Windows Login (Optional)

To register a Windows Task Scheduler job that launches the claimer automatically when you log into Windows (no Administrator privileges required):

```powershell
.\scripts\install-task.ps1
```

To remove the scheduled task later:

```powershell
.\scripts\uninstall-task.ps1
```

---

## 9. Running Automated Tests

All tests use mocked OCI and Telegram responses and never make real cloud launch requests:

```powershell
.\scripts\test.ps1
```
