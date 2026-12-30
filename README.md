# Daily Digest

A configurable news agent: pick the topics you care about and get a morning and night digest (brief on Telegram, in-depth by email with a Markdown attachment). Manage settings from the web UI.

## Local Development (Windows)

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[test]"
.venv\Scripts\python.exe -m pytest
.venv\Scripts\python.exe -m digest serve
```

On first launch, check the terminal for `Daily Digest setup code: ...` and open `http://127.0.0.1:8000`.

## Raspberry Pi 5 (Docker Compose)

### Prerequisites on the Pi
- 64-bit Raspberry Pi OS (`uname -m` -> `aarch64`)
- Docker + Compose plugin:
  ```bash
  curl -fsSL https://get.docker.com | sh
  sudo usermod -aG docker $USER
  ```
  Log out and back in after `usermod`.

### First-Time Setup
1. Clone the repo on the Pi and start the container:
   ```bash
   git clone https://github.com/alexslep04/daily-digest.git
   cd daily-digest
   docker compose up -d --build
   ```
2. Find the one-time setup code in the logs:
   ```bash
   docker compose logs
   ```
   Look for `Daily Digest setup code: ...`, then open `http://<pi-ip>:8000` in your browser to set your password.
3. **ChatGPT Sign-In (from your PC):**
   Open a PowerShell window on your PC to forward the OAuth callback port `1455` over SSH:
   ```powershell
   .\scripts\pi-login.ps1 alex@piserver
   ```
   Then open `http://<pi-ip>:8000/ai` and click **Connect**.
4. Configure your Gmail app password and Telegram bot(s) in the **Delivery** tab.

### Updating
After pushing changes to GitHub, run on the Pi:
```bash
bash scripts/update.sh
```
(Or `git pull --ff-only && docker compose up -d --build`.) Dependencies are cached in Docker layers, so code-only updates rebuild quickly and your `digest-data` volume is preserved.

### Backup
All settings, encrypted secrets, and history live in the `digest-data` Docker volume (`/data/digest.sqlite` and `/data/digest.key`). To back it up:
```bash
docker run --rm -v daily-digest_digest-data:/data -v "$PWD":/backup alpine tar czf /backup/daily-digest-backup.tgz -C /data .
```

### Remote Access (Optional)
Install [Tailscale](https://tailscale.com/) on the Pi to access `http://<tailscale-ip>:8000` away from home without exposing port `8000` to the public internet.
