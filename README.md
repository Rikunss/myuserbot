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

If your network blocks Telegram, set `TELEGRAM_PROXY` in `.env` to a SOCKS5 or HTTP proxy URL, for example `socks5://user:pass@127.0.0.1:1080` or `http://127.0.0.1:8080`. Leave it blank to connect directly. The userbot, the companion bot, and yt-dlp downloads use this proxy. Proxies need the `python-socks` package from `requirements.txt`: run `.venv/bin/python -m pip install -r requirements.txt` after updating.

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
| `.grab`, `.grab all` | Reply to a message to pick a link or attachment. `.grab all` queues up to 10 links from that message. |
| `.compress <file> [crf 18-35]`, `.convert <file> mp3` | Compress a video or extract MP3 audio with ffmpeg through the task queue. |
| `.preview <file\|folder>`, `.thumb <file> [seconds]` | Show a photo/video preview or send a folder album. Save a JPEG thumbnail or a short clip from a video. |
| `.peek`, `.peek <chat> [count]` | Reply to a Telegram media to show its details and saved copy, or list recent media in a chat you can access. |
| `.dupes` | List files in `DOWNLOAD_DIR` with identical content. |
| `.batch` | Queue up to 10 URLs. Put each URL on a new line in the same message. |
| `.status`, `.cancel <id>`, `.history`, `.retry <id>` | View, cancel, or retry tasks. |
| `.ls [keyword]`, `.del <filename>` | Browse or delete local downloads. |
| `.upload <filename or folder>` | Upload an existing file or folder from `DOWNLOAD_DIR`. The local copy is kept. |
| `.link <url or filename> [--ttl 2h] [--share] [--once\|--max N]` | Create an expiring link from a file URL, download page, MEGA share, or local file. Limit its downloads with `--once` or `--max N`. |
| `.links`, `.unlink <id>` | List or revoke direct links. |
| `.update [status]`, `.backup <passphrase>`, `.restore <passphrase>` | Pull updates from git, or back up and restore the state files. |
| `.setlog [off\|status]` | Send detailed bot activity logs to the current chat. Works in any chat. |
| `.pmpermit [on\|off]`, `.approve [id]`, `.disapprove [id]`, `.block [id]`, `.unblock [id]`, `.listapproved` | Protect private messages: approve, block, or list unknown senders. |
| `.schedule <time> <text>`, `.addsnip`, `.addfilter` | Send a message later, or save `$word` snips and per-chat keyword replies. |
| `.purge`, `.ban`, `.unban`, `.kick`, `.mute`, `.unmute`, `.warn`, `.warns`, `.resetwarns`, `.addblacklist`, `.remblacklist`, `.listblacklist` | Basic group moderation for the owner. |
| `.afk [reason\|off\|status]`, `.remind <time> <text>`, `.autodelete <seconds\|off\|status>` | Away replies, reminders, and auto-delete for command messages. |
| `.setwelcome`, `.welcome`, `.setgoodbye`, `.goodbye`, `.antispam`, `.antilink`, `.antiforward`, `.antichannel`, `.antiflood` | Group greetings and anti-spam settings. |
| `.save <name> <text>`, `.get <name>`, `.notes`, `.clear <name>` | Per-chat `#name` notes. |
| `.id`, `.whois`, `.adminlist`, `.promote`, `.demote`, `.pin`, `.unpin`, `.lock`, `.unlock` | Group info and admin actions for the owner. |
| `.trim <file> <start> <end>`, `.screenshot <file> [seconds]`, `.resize <file> <width>x<height>`, `.toaudio <file>`, `.tovideo <file>` | More ffmpeg tools for files in `DOWNLOAD_DIR`. |
| `.ytplay <url> [start-end] [resolution]` | Queue up to 10 videos from a YouTube playlist. |
| `.autoforward`, `.antidelete`, `.autodl` | Mirror new posts, save deleted messages, and auto-queue links from watched chats. |
| `.find <keyword>`, `.export <chat> [limit] [--media]` | Search messages across chats and export a chat to a zip in Saved Messages. |
| `.captcha on\|off\|status`, `.rss add\|list\|del` | Verify new group members and watch RSS/YouTube feeds. |
| `.autobackup`, `.autocompress`, `.speedlimit`, `.nightonly`, `.storage`, `.clean`, `.health` | Scheduled backups, upload compression, speed limits, night mode, cleanup, and health checks. |
| `.azan <tempat>` | Today's prayer schedule for a city or district in Indonesia (for example `.azan tangerang` or `.azan tigaraksa`). |
| `.sys`, `.ping`, `.speedtest`, `.logs`, `.restart` | Check or manage the userbot. |
| `.profile` | Show the signed-in account's profile or the profile of a replied-to sender. |

For magnets with text controls, use `.files <id> [folder <number>] [page]` to browse and `.select <id> 1,3-5` or `.select <id> all` to start downloading.

To delete several downloads, open `.menu` → **Files** → **Select multiple**. Mark files or folders across pages, then choose **Delete selected** and confirm.

For an HTTP download page, `.link` checks public file links, embedded media, JSON-LD data, and inline script URLs, then tries yt-dlp if the page offers no usable file link. It prefers marked download links when several files are available. Google Drive, Dropbox, GitHub blob/raw, and Pixeldrain links are converted to direct file URLs first. If the server returns an HTML page instead of a file, the page is not saved; the task fails with a clear message. Add `--cookie "name=value; other=value"` or `--header "Name: Value"` when a download needs a session cookie, user agent, or other header. For a page that requires browser interaction, supply a direct file URL or link to a file already in `DOWNLOAD_DIR`.

### PM Permit

Send `.pmpermit on` to protect private messages. When an unknown user sends a private message, the bot warns them and sends an approval prompt to the owner with **Approve** and **Block** buttons through the companion bot. If the companion bot is not available, the owner receives a plain prompt and can use `.approve <user_id>` or `.block <user_id>`. Approved users chat normally. Messages from blocked users are deleted. The same warning is sent at most once every 10 minutes per user.

- `.approve [user_id]`, `.disapprove [user_id]`, `.block [user_id]`, `.unblock [user_id]`: use an ID, reply to the user's message, or send the command in the user's private chat. Command messages sent in an unknown user's chat are deleted and the reply goes to Saved Messages.
- `.listapproved`: show approved users.
- `.pmpermit` shows the current status; `.pmpermit off` disables PM Permit.
- Settings, approved users, and blocked users are saved in `state.db` and stay after a restart. Every PM Permit action is sent to the `.setlog` chat.

### Scheduled messages, snips, and filters

Send `.schedule 5m Hello` to post a text later, or reply to a message with `.schedule 2h` to post its text or caption. Time formats are seconds (`90`), `30s`, `5m`, `2h`, `1d`, or combined like `1h30m` (maximum 365 days). Telegram stores scheduled messages on its server, so they stay on schedule even if the userbot restarts.

Snips are global for the owner: reply to a message with `.addsnip hi` (optionally add a file from `DOWNLOAD_DIR`: `.addsnip hi note.txt`), then type `$hi` in any chat to send it. Manage them with `.remsnip <word>` and `.listsnip`. Filters work per chat for messages from other users: `.addfilter welcome`, `.remfilter welcome`, `.listfilter`. Matching messages get the saved reply, including the optional local file.

### Group moderation

All moderation commands are owner-only and work in groups and supergroups where the userbot is an admin. Reply to a user or pass an ID.

- `.purge`: reply to the first message to delete it and the messages after it up to the command (maximum 100).
- `.ban [user_id] [reason]`, `.unban [user_id]`, `.kick [user_id]`, `.mute [user_id]`, `.unmute [user_id]`: use Telethon `edit_permissions`.
- `.warn [user_id] [reason]`, `.warns [user_id]`, `.resetwarns [user_id]`: 3 warnings in the same chat ban the user.
- `.addblacklist <word>`, `.remblacklist <word>`, `.listblacklist`: messages from other users that contain a blacklisted word are deleted and logged to the `.setlog` chat.

### AFK

Send `.afk [reason]` to set an away status; `.afk` alone uses "Away from keyboard". While AFK is on, the bot replies once per private chat, mention, or reply to your messages with the reason and start time. The same chat gets at most one auto-reply every 60 seconds. Send `.afk off` to stop it, or `.afk status` to check it. Any normal message you send clears AFK automatically. All AFK changes and auto-replies go to the `.setlog` chat.

### Group greetings and anti-spam

Greetings work in groups and supergroups through Telegram join and leave events.

- `.setwelcome <text>` and `.setgoodbye <text>` save and enable the messages. Add `off` to disable one. Defaults: `Welcome {mention} to {chat}!` and `Goodbye {name}!`.
- Placeholders: `{name}`, `{mention}`, `{id}`, `{chat}`, and `{count}` (number of users in the event).
- `.welcome on|off|status` and `.goodbye on|off|status` control each message. Both are off by default.
- `.antispam` shows the current anti-spam settings for the chat.
- `.antilink on|off`, `.antiforward on|off`, and `.antichannel on|off` toggle each filter.
- `.antiflood <messages> [seconds]` sets a message limit (1-20 messages per 1-120 seconds, default window 10 seconds). `.antiflood off` disables it.
- All anti-spam filters are off by default. A violation deletes the message and adds a warning; 3 warnings ban the user. Group admins are exempt. Each violation is logged to `.setlog`.

### Per-chat notes

Send `.save <name> <text>`, or reply to a message with `.save <name>`, to save a note for the current chat. Other users get the note when they type `#name` in that chat. Names use 1-32 lowercase letters, numbers, or `_`; a note can hold up to 3500 characters. Use `.get <name>` to show a note, `.notes` to list them, and `.clear <name>` to remove one. Notes are stored in `state.db`.

### Group info and admin actions

All of these commands are owner-only.

- `.id` shows the chat ID, your ID, the message ID, and IDs from a replied-to message.
- `.whois [user_id|@username]` or reply to a message shows a user's name, username, ID, and admin status in the group.
- `.adminlist` lists group admins.
- `.promote` and `.demote` change admin status for a replied user, ID, or `@username`.
- `.pin` and `.unpin` reply to the target message. `.lock` stops members from sending messages; `.unlock` allows them again.
- Admin actions need the userbot to be an admin. Failures return a clear error and go to the `.setlog` chat.

### Reminders, recurring messages, and to-do

Send `.remind <time> <text>`, or reply to a message with `.remind <time>`, to get a reminder in the same chat that mentions the owner and replies to the command message. Time formats match `.schedule` (`30s`, `5m`, `2h`, `1d`, `1h30m`). Reminders last up to 30 days, with at most 50 active at once, and are saved in `state.db`, so they survive a restart. Manage them with `.remind list`, `.remind snooze <id> <time>`, and `.remind del <id>`.

- `.every <time> <text>` (or reply with `.every <time>`) sends the same message again on an interval from 1 minute to 30 days. `.every list` shows them and `.every del <id>` stops one. Up to 20 at once, saved in `state.db`.
- `.todo add <text>`, `.todo list [all]`, `.todo done <id>`, and `.todo del <id>` keep a simple to-do list for the owner. Up to 100 pending items.

### Auto-delete

Send `.autodelete <seconds>` in a chat to delete command messages after 1-300 seconds. Most commands edit the command message into the bot reply, so both disappear together. Use `.autodelete off` to stop, and `.autodelete status` to check the delay. The setting is saved in `state.db` per chat; pending deletes are cancelled when the bot stops.

### Extra ffmpeg tools

These commands work on files in `DOWNLOAD_DIR`, run through the task queue, and keep the original file. FFmpeg must be on `PATH`.

- `.trim <file> <start> <end>` cuts a video or audio file (seconds or `mm:ss`) into `<name>.trim.mp4`.
- `.screenshot <file> [seconds]` saves one JPEG frame as `<name>.screenshot.jpg` (default 1 second).
- `.resize <file> <width>x<height>` scales a video or image (16-4096 pixels) to `<name>.resized.mp4` or `<name>.resized.jpg`/`.png` etc.
- `.toaudio <file>` converts a video or audio file to MP3.
- `.tovideo <file>` converts a video or GIF to MP4 (`.converted.mp4` when the input is already `.mp4`).

### Automation: auto-forward, anti-delete, auto-download

- `.autoforward <source> <target> [copy|forward|upload] [all|media|text] [--keyword word]` copies or forwards every new post from one chat to another. `upload` downloads the media and uploads it again. Use numeric chat IDs, `here`, `me`, or `@username`. `.autoforward list` shows rules; `.autoforward off <source>` removes them. Up to 20 rules.
- `.antidelete on|off|status` in a chat keeps the last 100 messages of up to 30 chats in RAM. When another user deletes a message, the cached text and sender go to the `.setlog` chat or Saved Messages. Small media is downloaded when possible and sent again; large or expired media falls back to a text report. The cache is cleared on restart.
- `.autodl <chat> [resolution]` queues every YouTube, yt-dlp site, magnet, and direct link posted in that chat. Links are deduplicated for 10 minutes and at most 3 links are taken per message. Progress goes to Saved Messages. `.autodl list` and `.autodl off [chat]` manage watchers.

### New member captcha

`.captcha on [seconds]` (30-600 seconds, default 60), `.captcha off`, and `.captcha status` work in groups. A new member is muted and gets a **Verify** button through the companion bot. They stay in the group after tapping it; the new member or an admin can verify. If the time runs out, the bot removes them. Without the companion bot, the member is not muted. `.captcha off` unmutes pending members.

### Search and export

- `.find <keyword> [--chat <id|@name|here>] [--limit N]` searches messages across the 15 most recent chats, or one chosen chat, and shows snippets with message links. The inline query `@your_bot cari <keyword>` returns similar snippets for the owner.
- `.export <chat|here> [limit] [--media]` saves up to 1000 messages as `messages.json` and `messages.html` inside a zip in `DOWNLOAD_DIR`, then sends the zip to Saved Messages. `--media` also saves up to 100 media files (100 MB total).

### Auto-backup, cleanup, and storage guard

- Set `BACKUP_PASSPHRASE` in `.env` (at least 4 characters). `.autobackup <interval> [keep N]` sends an encrypted backup to Saved Messages on a schedule (1 minute to 30 days) and deletes older backups beyond `N` (1-20, default 3). `.autobackup status` and `.autobackup off` manage it.
- `.storage` shows download folder size, free space, temp folder size, database and log size, and the queue state.
- `.clean [--days N] [--dry-run]` removes items in `DATA_DIR/tmp` older than N days (default 1). Active task folders and files in `DOWNLOAD_DIR` are never touched.
- When free space is below `MIN_FREE_GB`, the storage guard pauses the queue and sends one notice. It resumes the queue after space recovers.

### Speed limit and night mode

- `.speedlimit <rate>` (for example `500K` or `2M`) limits aria2 mirrors and yt-dlp downloads. `.speedlimit off` removes the limit; `.speedlimit status` shows it.
- `.nightonly on|off|status` and `.nightonly <start>-<end>` (default `23:00-06:00`) keep the queue running only inside the window. The queue pauses outside it and resumes when the window opens. The setting is saved in `state.db`.

### RSS and YouTube watcher

`.rss add <url> [chat] [--download]` checks the feed first, saves up to 10 feeds, and remembers existing entries so old posts are not sent. New entries go to the target chat every 15 minutes. With `--download`, new YouTube video links are queued as downloads. `.rss list` and `.rss del <id>` manage feeds. Feeds must be valid RSS or Atom XML up to 512 KiB.

### Playlist download and upload compression

- `.ytplay <url> [start-end] [resolution]` queues 1-10 videos from a YouTube playlist, for example `.ytplay <url> 2-6 480`. Each video gets its own task and progress message.
- `.autocompress on|off|status` compresses a video with ffmpeg when it is larger than `UPLOAD_LIMIT_MB`, so it fits in one upload without splitting. If compression fails, the normal split path is used. The temporary compressed copy is removed after upload.

### Health watchdog

`.health` shows RAM, disk free space, battery, and queue state. While running, the bot sends one alert per issue (low RAM, low disk, or battery at 15% or lower and not charging) and repeats at most once per hour.

### Prayer times

Send `.azan <tempat>` to get today's prayer schedule for a city or district in Indonesia. Examples: `.azan tangerang`, `.azan kab tangerang`, `.azan kota bandung`, and `.azan tigaraksa`.

- For cities and regencies, the bot uses official Kemenag RI schedules from the free myQuran API (`api.myquran.com`).
- For districts or places not in the city list (such as Tigaraksa), the bot looks up coordinates with OpenStreetMap Nominatim and calculates times with the Aladhan API using the Kemenag method (method 20). These times are estimates and can differ by a few minutes from the nearest city schedule.
- The reply shows Imsak, Subuh, Terbit, Dhuha (when available), Dzuhur, Ashar, Maghrib, Isya, the date, and the source. Internet access is needed; no API key is required.

### Activity log

Send `.setlog` in any private chat, group, or channel where the userbot can post. Every activity then goes to that chat with the day and time (`Senin, 07-12-2026 14:30:05`), the user name, username, and ID, the role (Owner or delegated user), the chat name, type, and ID, the command text and arguments, the detail, and the status. The log includes commands from allowed users, denied commands, queued tasks, finished, failed, or cancelled tasks, direct-link downloads, and bot start and stop events. The setting is saved in the state database and stays after a restart. Use `.setlog status` to check the target chat, and `.setlog off` to stop the activity log. Only the owner can use `.setlog`. The same events also go to the bot log file.

### Media previews

Use `.preview <file>` or open **Files** → item → **Preview** to see a local file. Photos open as a photo menu with **Upload to Telegram**, **Create direct link**, **Info**, and **Delete** buttons. Videos use a JPEG thumbnail made with ffmpeg. Other files show a text card. `.preview <folder>` sends an album of up to 10 photos and short video clips (3 seconds each). `.thumb <file>` saves a JPEG thumbnail as `<name>.thumb.jpg`, and `.thumb <file> 5` saves a 5-second clip as `<name>.preview.mp4` (1–15 seconds).

Reply to a Telegram photo, video, or file with `.peek` to see its type, size, resolution, duration, and whether a local copy with the same name and size is in `DOWNLOAD_DIR`. This does not download the file. `.peek @chat [count]` lists the latest media in a chat that the userbot account can access, with **Show** buttons that forward a media message to the current chat. Only the owner can use `.preview`, `.peek`, and `.thumb`. Inline `@your_bot file <keyword>` results show photo previews for images and video thumbnails. Video previews and `.thumb` need ffmpeg on `PATH`.

Interrupted tasks are queued again automatically after a restart. Temporary network errors retry with a short delay before the task fails. Owner tasks start before delegated tasks, and `MAX_USER_CONCURRENT` limits how many tasks one delegated user can run at the same time. The queue limits appear in **System**.

When the last direct link for a file expires or reaches `--once` or `--max N`, the local file is deleted. Set `AUTO_DELETE_LINKS=false` to keep files after links end.

When a new download has the same content as an existing file in `DOWNLOAD_DIR` (checked with SHA-256), the new copy is removed and the existing file is used. Run `.dupes` to list duplicate files.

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
- Inline search: type `@your_bot file <keyword>` to find files in `DOWNLOAD_DIR`, or `@your_bot yt <keyword>` to search YouTube. Type `@your_bot cari <keyword>` to search messages across chats.
- The bot reacts with 👀 when a task enters the queue, ✅ when it finishes, and ❌ when it fails.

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

### Backups

Send `.backup <passphrase>` in Saved Messages on the userbot account. The bot sends an encrypted zip file with `state.db` and YouTube cookies to Saved Messages. For scheduled backups, set `BACKUP_PASSPHRASE` in `.env` and use `.autobackup <interval> [keep N]`. Backups need `openssl` on `PATH`.

To restore, reply to the backup file in Saved Messages with `.restore <passphrase>`. The files are decoded and applied on the next restart. Send `.restart` to apply them.

### Updates from Telegram

Send `.update status` to see the current branch and commit. Send `.update` to run `git pull --ff-only`, check that the code compiles, and restart. If the compile check fails, the bot does not restart.

### YouTube cookies

From Saved Messages on the userbot account, send `.cookie NAME=value` or reply with `.cookie` to a Netscape cookie file up to 64 KiB. Use cookies from an account that can play the video. Set `YTDLP_COOKIES_FILE` in `.env` for a fallback file.

## Tests

```bash
.venv/bin/python -m unittest discover -s tests
```

On Windows, run `.\.venv\Scripts\python.exe -m unittest discover -s tests`.
