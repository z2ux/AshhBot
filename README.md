# ASHH BOT — Discord Media Downloader Bot

**ASHH BOT** is a production-ready, single-file (`main.py`) Python Discord bot built for automated media downloading inside a dedicated server channel, optimized for **Render's free tier** with **UptimeRobot** health-check monitoring.

---

## Features

- **Slash Commands Only (`/setup` and `/help`)**:
  - `/setup` *(Administrator only)*: Interactive channel selector embed to set and persist the official downloader channel.
  - `/help`: Displays setup instructions, usage guide, supported platforms, and limitations.
- **Automated Downloader Channel**:
  - Monitors the configured channel for supported media URLs.
  - Deletes ordinary non-URL text messages from regular members to keep the channel clean (preserves bot messages and administrator messages).
  - Processes multiple users concurrently without blocking.
  - Prevents duplicate downloads and enforces per-user rate limiting.
  - Deletes the original URL message after processing and mentions the requester with the downloaded media.
- **Genuine Open-Source Extraction**:
  - Powered by `yt-dlp`, `gallery-dl`, `aiohttp`, and `imageio-ffmpeg` (bundled FFmpeg binary).
  - No paid third-party downloader APIs or fake responses.
- **Smart Upload Handling**:
  - Automatically checks your server's exact Discord upload limit (`guild.filesize_limit`).
  - Uploads videos, images, and audio directly when within limits, or provides a direct download link when oversized.
- **Render + UptimeRobot Ready**:
  - Built-in `aiohttp` HTTP health-check server on `/` and `/health` returning HTTP `200 OK`.

---

## Supported Platforms

| Platform | Supported Content | Notes |
| --- | --- | --- |
| **TikTok** | Videos & Slideshows | Best available quality |
| **YouTube** | Videos & Shorts | Merged MP4 via FFmpeg |
| **YouTube Music** | Audio | Extracted MP3/audio |
| **Instagram** | Reels, Videos & Posts | Public posts only; login-gated/private posts cannot be accessed |
| **Douyin** | Videos | Public links |
| **Pinterest** | Videos & Images | Public pins |
| **Pexels** | Videos & Photos | High-resolution media |
| **Spotify** | Track Metadata & 30s Previews | Full streams are DRM-protected and are **not** bypassed |
| **Other Sites** | X (Twitter), Reddit, SoundCloud, Vimeo, etc. | Supported via `yt-dlp` / `gallery-dl` extractors |

---

## Project Structure

```text
AshhBot/
├── main.py             # Complete Discord bot + HTTP health server
├── requirements.txt    # Python dependencies
├── render.yaml         # Render Blueprint configuration (free tier)
├── .env.example        # Environment variable template
├── .gitignore          # Excludes secrets, .env, .venv, temp files
└── README.md           # Documentation & deployment guide
```

---

## Discord Bot Setup (Discord Developer Portal)

1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) and create a **New Application**.
2. Open the **Bot** tab:
   - Click **Reset Token** and copy your bot token (keep it secret).
   - Under **Privileged Gateway Intents**, enable **Message Content Intent** *(required so the bot can read URLs in the downloader channel)*.
3. Open **OAuth2 → URL Generator**:
   - Scopes: `bot`, `applications.commands`
   - Bot Permissions:
     - `View Channels`
     - `Send Messages`
     - `Manage Messages` *(required to clean up URLs & non-URL messages)*
     - `Attach Files`
     - `Embed Links`
     - `Read Message History`
4. Use the generated URL to invite the bot to your Discord server.

---

## Environment Variables

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `DISCORD_TOKEN` | **Yes** | — | Your Discord bot token from the Developer Portal. |
| `PORT` | No | `10000` | Port for the HTTP health-check server (set automatically by Render). |
| `ASHH_CONFIG_PATH` | No | `config.json` | Local JSON file path used to persist `/setup` channel configuration. |
| `ASHH_CHANNEL_CONFIG` | No | — | Optional JSON mapping `{"GUILD_ID": CHANNEL_ID}` to persist `/setup` across Render free-tier redeploys. |
| `ASHH_MAX_CONCURRENT` | No | `3` | Maximum concurrent downloads. |
| `ASHH_DOWNLOAD_TIMEOUT` | No | `120` | Download timeout in seconds. |

> **Note on Render Free Tier Persistence:** Render's free tier uses an ephemeral filesystem, which resets when a new deploy occurs. Setting `ASHH_CHANNEL_CONFIG` in Render's Environment Variables (e.g. `{"123456789012345678": 987654321098765432}`) ensures your channel configuration survives full redeployments without needing a paid disk or database.

---

## Local Testing

```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS/Linux:
source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
# Add your DISCORD_TOKEN to .env, then run:
python main.py
```

---

## Pushing to GitHub

```bash
git add .
git commit -m "Implement ASHH BOT Discord downloader"
git push -u origin main
```

---

## Deploying to Render (Free Tier)

1. Push this repository to GitHub.
2. Log in to [Render](https://render.com/) and click **New + → Web Service** (or **Blueprint** to use `render.yaml` automatically).
3. Connect your GitHub repository (`z2ux/AshhBot`).
4. Confirm the settings:
   - **Runtime:** `Python 3`
   - **Build Command:** `pip install --upgrade pip && pip install -r requirements.txt`
   - **Start Command:** `python main.py`
   - **Instance Type:** `Free`
5. Go to **Environment** and add:
   - Key: `DISCORD_TOKEN` | Value: `<your_bot_token>`
6. Click **Deploy Web Service**. Once live, copy your Render service URL (e.g. `https://ashh-bot.onrender.com`).

---

## UptimeRobot Integration

1. Sign in to [UptimeRobot](https://uptimerobot.com/) and click **+ Add New Monitor**.
2. Configure the monitor:
   - **Monitor Type:** `HTTP(s)`
   - **Friendly Name:** `ASHH BOT`
   - **URL (or IP):** `https://your-render-service.onrender.com/`
   - **Monitoring Interval:** `5 minutes` *(the shortest interval supported on UptimeRobot's free plan)*.
3. Click **Create Monitor**.

> **Important Note:** While periodic HTTP pings help keep the web service responsive during active periods, UptimeRobot cannot guarantee 100% uninterrupted uptime or override Render's free-tier platform policies (such as monthly free-instance hour limits or platform maintenance restarts).

---

## Important Limitations

- **Discord Upload Limits:** Files larger than your server's Discord attachment limit cannot be uploaded directly; ASHH BOT will provide a direct link when available.
- **DRM & Authentication:** DRM-protected streams (like full Spotify tracks), private accounts, age-restricted/login-gated posts, and deleted content cannot be downloaded.
- **Temporary Files:** All downloaded media is stored in temporary directories and deleted immediately after Discord delivery.
