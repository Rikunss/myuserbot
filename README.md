# Telegram Mirror Userbot

Download media, mirror files and torrents, and share expiring links from Telegram on Termux for Android, Linux, or Windows.

## Quick start

### Termux on Android

Put the repository in Termux's internal storage, such as `~/userbot`, and run the installer.

```bash
cd ~/userbot
bash scripts/install_termux.sh
```

### Linux (Ubuntu or Debian)

From the project folder, run these commands as a regular user with `sudo` for installing system packages.

```bash
sudo apt update
sudo apt install -y python3 python3-venv aria2 ffmpeg
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

### Windows (PowerShell)

Install Python 3.12 with the Python launcher, aria2, and FFmpeg. Make sure `aria2c.exe`, `ffmpeg.exe`, and `ffprobe.exe` are on `PATH`. Run these commands from the project folder.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### Configure and start

If `.env` does not exist, copy `.env.example` to `.env`. Set `API_ID`, `API_HASH`, and a writable `DOWNLOAD_DIR`. On Linux and Windows, `DOWNLOAD_DIR=./downloads` saves files inside the project folder. Leave `OWNER_ID` blank to use the signed-in account. [Telegram API credentials](https://my.telegram.org) · [Example settings](.env.example)

| Platform | Start command |
| --- | --- |
| Termux or Linux | `.venv/bin/python -m bot` |
| Windows | `.\.venv\Scripts\python.exe -m bot` |

Run the start command from the project folder and sign in when prompted. Send `.ping` in Saved Messages to check the bot or `.menu` for the command reference.

## Common commands

| Command | What it does |
| --- | --- |
| `.yt <url> [resolution]`, `.ytaudio <url> [mp3]` | Download video or audio. |
| `.info <url>` | Preview the title, duration, resolution, and thumbnail. |
| `.mirror <url>` | Mirror an HTTP(S) URL or magnet link. You can also reply to a `.torrent` with `.mirror`. |
| `.grab` | Reply to a message to download a link or attachment. With text commands, use a choice such as `.grab 1 upload` or `.grab file link`. |
| `.batch` | Queue up to 10 URLs. Put each URL on a new line in the same message. |
| `.status`, `.cancel <id>`, `.history`, `.retry <id>` | View, cancel, or retry tasks. |
| `.ls [keyword]`, `.del <filename>` | Browse or delete local downloads. |
| `.upload <filename or folder>` | Upload an existing file or folder from `DOWNLOAD_DIR`. The local copy is kept. |
| `.link <url or filename> [--ttl 2h] [--share]` | Create an expiring link from a file URL, download page, MEGA share, or local file. |
| `.links`, `.unlink <id>` | List or revoke direct links. |
| `.sys`, `.ping`, `.speedtest`, `.logs`, `.restart` | Check or manage the userbot. |
| `.profile` | Show the signed-in account's profile or the profile of a replied-to sender. |

For magnets with text controls, use `.files <id> [folder <number>] [page]` to browse and `.select <id> 1,3-5` or `.select <id> all` to start downloading.

To delete several downloads, open `.menu` → **Files** → **Select multiple**. Mark files or folders across pages, then choose **Delete selected** and confirm.

For an HTTP download page, `.link` checks public file links and embedded media, then tries yt-dlp if the page offers no usable file link. It prefers marked download links when several files are available. For a page that requires browser interaction, supply a direct file URL or link to a file already in `DOWNLOAD_DIR`.

Direct links from shared chats go to the owner's private chat. Use `--share` or **Share here** in `.links` to post a link in the current chat. Set `AUTO_DELETE=false` to keep uploaded files on disk. Append `--reuse` or `--fresh` to a download command when a saved copy is available.

## Delegate access

- Send `.grant 123456789 mirror yt`, or reply to the user's message with `.grant mirror yt`. You can grant `.mirror`, `.yt`, `.ytaudio`, `.info`, and `.ping`.
- Open `.access` or choose **Access** in `.menu` to see names, IDs, and grants. Select a user to remove access.
- Use `.revoke 123456789 yt` to remove one grant or `.revoke 123456789` to remove all grants for that user.

Grants persist across restarts. Users send text commands in a DM or shared chat and can view or cancel their own downloads in the chat where they started them.

## Optional setup

### Inline menus

Create a companion bot with `/newbot` in `@BotFather`, enable inline mode with `/setinline`, and put the token in `MAGNET_MENU_BOT_TOKEN` in `.env`. Restart the userbot.

When an inline menu is the command response, the bot removes the typed message after the menu posts. Chats that restrict inline menus use text responses. The dashboard expires after 30 seconds of inactivity. Menus stay open while a task is active.

Interactive controls in the companion bot:

- The dashboard shows active and queued tasks, the queue state, and a storage bar. Use **Pause queue** and **Resume queue** to hold new tasks.
- In **Files**, open an item to use **Upload to Telegram**, **Info**, **Create direct link**, or **Delete**.
- **Tasks** shows live progress while a task runs. Open a task for its progress card, **Cancel**, **Get link**, **Upload again**, or **Show error**.
- In **History**, failed tasks have **Retry** and **Error**. Completed tasks with a saved file have **Upload** and **Link**.
- Granted users get buttons for their own downloads and magnet file selection.
- Inline search: type `@your_bot file <keyword>` to find files in `DOWNLOAD_DIR`, or `@your_bot yt <keyword>` to search YouTube.

### Custom dashboard photo or GIF

The dashboard can be a photo or GIF with a caption and the buttons below it.

- From Saved Messages on the userbot account, reply to a photo, GIF, or MP4 animation with `.menuimage`. Send `.menuimage clear` to remove it.
- Or set `MENU_MEDIA=/path/to/image.jpg` in `.env`, or place `assets/menu.jpg` or `assets/menu.gif` in the project folder. A file saved with `.menuimage` wins over both.
- The image can be up to 10 MB. If the media fails to send, the dashboard falls back to a text message.
- Buttons on the photo page work as usual. Opening another page sends a new text menu message and removes the photo page. Press **Menu** to return to the photo dashboard.

### Public direct links

With `cloudflared` installed, start a Cloudflare Quick Tunnel in a second terminal. Match the port to `HTTP_PORT`.

```bash
cloudflared tunnel --url http://127.0.0.1:8080
```

Set `PUBLIC_BASE_URL` in `.env` to the printed HTTPS URL and restart the userbot. A quick tunnel gets a new URL each time it starts.

On a VPS, a reverse proxy can also route to `127.0.0.1` on `HTTP_PORT`. Set `PUBLIC_BASE_URL` to the proxy's HTTPS URL.

<details>
<summary>Use a fixed hostname with a named tunnel</summary>

```bash
cloudflared tunnel login
cloudflared tunnel create userbot-dl
cloudflared tunnel route dns userbot-dl dl.example.com
```

Save `~/.cloudflared/config.yml` with your tunnel UUID, hostname, and the full path to the tunnel's credentials file.

```yaml
tunnel: <TUNNEL_UUID>
credentials-file: <PATH_TO_TUNNEL_UUID.json>
ingress:
  - hostname: dl.example.com
    service: http://127.0.0.1:8080
  - service: http_status:404
```

Run `cloudflared tunnel run userbot-dl`, set `PUBLIC_BASE_URL=https://dl.example.com`, and restart the userbot.

</details>

### MEGA shares

Install PyCryptodome in the bot's virtual environment with `.venv/bin/python -m pip install pycryptodome` on Termux or Linux, or `.\.venv\Scripts\python.exe -m pip install pycryptodome` on Windows. On Termux, install `clang` with `pkg install clang` if pip needs to build the package. Restart the bot after installing it.

Send `.link <MEGA-url>` with a complete public file or folder link. For a folder, browse the file list and tap a file to choose its link expiry. With text controls, use `.link <folder-url> --page 2` to browse or `.link <folder-url> --file <file-id> --ttl 2h` to download a file from the list.

### Start on boot with Termux:Boot

After signing in once, install and open **Termux:Boot**. Set Android battery usage to **Unrestricted** for Termux and Termux:Boot.

```bash
bash scripts/start.sh --install-service
```

Reopen Termux and run `sv up userbot`. Use `sv status userbot` to check the service and `sv restart userbot` to reload configuration.

### YouTube cookies

From Saved Messages on the userbot account, send `.cookie NAME=value` or reply with `.cookie` to a Netscape cookie file up to 64 KiB. Use cookies from an account that can play the video. Set `YTDLP_COOKIES_FILE` in `.env` for a fallback file.

## Tests

```bash
.venv/bin/python -m unittest discover -s tests
```

On Windows, run `.\.venv\Scripts\python.exe -m unittest discover -s tests`.
