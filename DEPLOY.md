# CAD Studio — Simple Deployment & Update Guide (Design Department)

This guide is for deploying **CAD Studio** to **~8 designers on Windows PCs**, where **SolidWorks** is the primary CAD engine and **SolidCraft** is the backup engine.

> **Why no Docker?**  
> SolidWorks runs natively on each designer's Windows PC and cannot run inside Docker. Distributing the standalone Windows `CadStudio` folder (`.zip`) is simpler, safer, and works directly with each designer's licensed SolidWorks.

---

## 1. Before You Package (Admin Checklist on Your PC)

1. Make sure you are on **`main`** and everything is clean:
   ```powershell
   git checkout main
   git pull origin main
   ```
2. Verify your Appwrite database schema is healthy:
   ```powershell
   python scripts/setup_appwrite_db.py --check
   ```
   You should see `Schema check PASSED.`
3. Run all unit tests (or check the green ✅ on GitHub Actions):
   ```powershell
   python -m unittest discover -s tests -p "test_*.py"
   ```
4. **Never put `.env` in Git or inside the shared `.zip`.**  
   `build-cad-studio.ps1` only copies the empty `.env.example` template.

---

## 2. Build the Windows App Folder (`CadStudio`)

Run this once on a Windows build PC (PowerShell, from the repo root):

```powershell
powershell -ExecutionPolicy Bypass -File .\build-cad-studio.ps1
```

What it creates:
- `dist\CadStudio\CadStudio.exe` (standalone app with custom CAD Studio icon — designers do **not** need Python!)
- `dist\CadStudio\cad-studio.ico` (custom multi-size Violet Velvet & Python Green icon)
- `dist\CadStudio\Setup-Designer-PC.ps1` (1-click setup: installs **Node.js LTS + `codex-acp@2.13.0`** if missing, checks SolidWorks / SolidCraft backup / `.env`, creates the Desktop shortcut)
- `dist\CadStudio\Start-CadStudio.ps1` (smart launcher: auto-updates from `CAD_STUDIO_UPDATE_DIR` if set, detects if already running, opens Chrome/Edge `--app` window, warns if `.env` is missing)
- `dist\CadStudio\version.txt` (current app version, written via `-Version "1.0.1"`)
- `dist\CadStudio\Create-Desktop-Shortcut.ps1` (creates the **CAD Studio** icon on each designer's Desktop)
- `dist\CadStudio\.env.example` (blank config template — **no real secrets**)

Zip the `dist\CadStudio` folder (for example, `CadStudio-v1.0.0-internal.zip`) and put it on your **private company shared drive** or a **private GitHub Release**.

> **Tip (smaller ZIP for 8 PCs):** Build from a clean Python virtual environment containing only `requirements-win.txt` (pass `-SkipInstall -Python <venv>\Scripts\python.exe`) so PyInstaller does not pull in unrelated global libraries like `torch` or `pandas`.

---

## 3. First-Time Setup on Each Designer's PC (Pilot 1 PC First!)

1. **Unzip** `CadStudio-v1.0.0-internal.zip` to a simple folder, e.g. `C:\CadStudio\`.
2. **Copy `.env` separately** (do **not** email keys publicly — copy securely from IT / password manager) into `C:\CadStudio\.env`.
   - Minimum required keys in `.env`:
     - `APPWRITE_ENDPOINT`
     - `APPWRITE_PROJECT_ID`
     - `APPWRITE_API_KEY`
     - `APPWRITE_DATABASE_ID`
     - `API_KEY` / `API_BASE_URL` / `API_MODEL` (if using the API engine)
     - Optional: `CAD_BACKEND=solidworks` (makes SolidWorks the default kernel)
3. **Run the 1-click PC setup script (one time):**
   ```powershell
   powershell -ExecutionPolicy Bypass -File C:\CadStudio\Setup-Designer-PC.ps1
   ```
   This automatically checks/installs **Node.js LTS** and **`@agentclientprotocol/codex-acp@2.13.0`** (for the **Codex ACP** engine), checks **SolidWorks**, **SolidCraft CLI (backup)**, and `.env`, and creates the **`CAD Studio`** icon on the Desktop.
   - Designers use their existing **Codex account** signed in on their PC (note: on the very first Codex ACP run, make sure they are signed in to Codex if prompted).
   - **SolidWorks** (primary): must already be installed & licensed on the PC.
   - **SolidCraft CLI** (backup): install SolidCraft separately if they want the backup engine (`solidcraft-cli` on `PATH` or `C:\Program Files\SolidCraft\solidcraft-cli.exe`).
4. **Launch & Sign Up:**
   Double-click **`CAD Studio`** on the Desktop (opens in a clean app window; double-clicking again while open just brings the window back).
5. The designer clicks **Sign Up** to create their own account.
   - You (as **Admin**) can see all 8 designers' sessions, token usage, and work records at **`http://127.0.0.1:8080/admin`**.
6. Quick health check in browser (optional):
   - `http://127.0.0.1:8080/healthz` → `{"ok": true, "status": "alive"}`
   - `http://127.0.0.1:8080/readyz` → `"status": "ready"` when storage, Appwrite config, and `solidcraft-cli` are all detected.

> **Important Security Note (For Trusted Internal Team):**  
> Because `.env` sits on each designer's PC, treat this distribution as **internal company PCs only**. As a **Week 2+ improvement**, plan to move `APPWRITE_API_KEY` and `API_KEY` onto one central office server so secret keys never live on the 8 laptops.

---

## 4. Daily Workflow — Pushing Improvements & Updating All 8 PCs

### A. On your dev PC (never edit `main` directly!)
1. Create a small working branch:
   ```powershell
   git checkout -b fix/my-improvement
   ```
2. Edit code, test locally, then commit and push:
   ```powershell
   git add <changed-files>
   git commit -m "Describe your fix clearly"
   git push origin fix/my-improvement
   ```
3. Open a **Pull Request** to `main` on GitHub.
4. Wait for the **green ✅ `CI Checks`** result.
5. Click **Merge** into `main`.

### B. Ship an update to all 8 designers (Automatic!)
1. Bookmark the new working version with a tag:
   ```powershell
   git checkout main
   git pull origin main
   git tag -a v1.0.1 -m "Short summary of what improved"
   git push origin v1.0.1
   ```
2. Rebuild `dist\CadStudio` with the new version number:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\build-cad-studio.ps1 -Version "1.0.1"
   ```
3. **If using an office shared folder (`CAD_STUDIO_UPDATE_DIR` in each designer's `.env`):**
   - Copy the contents of `dist\CadStudio\` into your shared folder (e.g., `\\SERVER\CadStudioRelease\`) — **never put `.env` there!**
   - **Designers do NOT extract anything!** Next time they double-click **`CAD Studio`** on their Desktop, `Start-CadStudio.ps1` checks `version.txt`, automatically updates their app files (strictly keeping their `.env` and `output\` folder intact!), and launches `v1.0.1`.
   - If the shared folder is offline (e.g., WFH), it skips the check within 4 seconds and opens their current version cleanly.
4. **If NOT using a shared folder:** Zip `dist\CadStudio` as `CadStudio-v1.0.1.zip` and ask designers to stop CAD Studio, keep `.env` and `output\`, replace the other files, and relaunch.

---

## 5. How to Roll Back a Bad Update (If Something Breaks)

- **With auto-updater (`CAD_STUDIO_UPDATE_DIR`):** Copy the previous working build (with its lower `version.txt`, e.g., `1.0.0`) back into the shared folder — next time designers double-click **`CAD Studio`**, it automatically rolls back!
- **Without shared folder:** Unzip the previous working zip (e.g. `CadStudio-v1.0.0-internal.zip`) back over the app files, keeping `.env` and `output/`.
- **In Git:** Jump back to your last known good bookmark tag anytime:
  ```powershell
  git checkout v1.0.0-internal
  ```
  Current first clean production baseline tag: **`v1.0.0-internal`**.

---

## 6. Quick Backup Habits

- **Appwrite TablesDB:** Back up your Appwrite project data regularly from the Appwrite Console (or a scheduled export).
- **Local CAD outputs:** Designers' generated `.sldprt` / `.sldasm` / `.sc` / `.step` files live in `C:\CadStudio\output\`. Back up important approved models to your company PDM / network drive.
- **Licensing check:** Confirm **PyMuPDF (AGPL-3.0)** usage with your company's IT/legal lead if this tool is ever shared *outside* the company or offered as a hosted external service.

---

## 7. Nice Upgrades for Later (No Rush!)

1. **Auto-build `CadStudio.zip` on GitHub Actions** when you push a `v*` tag (so you don't even have to run PyInstaller manually on your PC).
2. **Central key proxy server** so `APPWRITE_API_KEY` and `API_KEY` never sit on the 8 designer PCs.
3. **Second Appwrite test database** so your experiments never mix with the design team's real work records.
4. **Simple `Start-CadStudio.ps1` polish** (auto-open browser + friendly warning if `.env` is missing).
