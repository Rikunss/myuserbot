# Telegram Mirror Userbot for Termux on Android

A personal Telegram userbot built with Python `asyncio` and Telethon. It runs around the clock on Android through Termux without root access.

## Features by Stage

- [x] **Stage 1 — Foundation.** Includes `.env` configuration, Telethon sign-in, the `OWNER_ID` filter, log rotation, `.menu`, `.ping`, `.sys`, and `scripts/install_termux.sh`.
- [x] **Stage 2 — YouTube.** Includes a task queue, progress updates at most once every five seconds, `.yt`, `.ytaudio`, `.status`, `.cancel`, and streamable video uploads.
- [x] **Stage 3 — Mirror.** Includes the `aria2c` daemon, `.mirror`, `.ls`, `.del`, large-file splitting, and the `MIN_FREE_GB` check.
- [x] **Stage 4 — Direct Links.** Includes an `aiohttp` file server with HTTP Range support, per-file tokens with expiration, `.link`, and Cloudflare Tunnel setup.
- [x] **Stage 5 — 24/7 Operation.** Includes automatic startup through Termux:Boot, a `runit` service, and interrupted-task recovery on startup.

## Initial Termux Setup

1. Copy the `userbot/` folder to Termux's internal storage, such as `~/userbot`.
2. Run the installation script.

   ```bash
   cd ~/userbot
   chmod +x scripts/install_termux.sh
   ./scripts/install_termux.sh
   ```

3. Get `API_ID` and `API_HASH` from https://my.telegram.org and put them in `.env`. Set `DOWNLOAD_DIR` to the desired location, such as `~/storage/external-1/dl` for a microSD card.

## Stage 1 Manual Test

1. Start the userbot from the `userbot/` directory.

   ```bash
   source .venv/bin/activate
   python -m bot
   ```

2. Enter your phone number and Telegram verification code on first sign-in. Confirm that the session file appears in `DATA_DIR` (by default, `~/.userbot/userbot.session`).
3. Send these commands from the owner's account, for example in **Saved Messages**.

   - `.menu` opens the dashboard. Tap **Help** to browse command categories. In a chat that restricts inline messages, `.menu` shows the full command list as text.
   - `.ping` edits the message to show `Pong! <number> ms`.
   - `.sys` shows uptime, available internal and SD card storage, RAM usage, the bot's RSS, and battery information when Termux:API is installed.

4. Send `.ping` to the userbot from an account with no grants and confirm the command is ignored.
5. Check `~/.userbot/userbot.log` and confirm that it contains neither the `API_HASH` value nor the session string.

## Grant Command Access

From the owner's Telegram account, send `.grant 123456789 mirror yt` to give that user two commands. You can also reply to the user's message with `.grant mirror yt`.

Send `.access` or choose **Access** in `.menu` to see each user's Telegram display name, username when available, ID, and granted commands. Tap a user to revoke one command or all access, then confirm. Use **Next** or send `.access 2` to open the next page. If Telegram can't resolve a name, you can still select the user by ID.

- Grantable commands are `.mirror`, `.yt`, `.ytaudio`, `.info`, and `.ping`.
- In a chat without inline menus, `.access` shows the roster as text. Send `.revoke 123456789 yt` to remove one command or `.revoke 123456789` to clear that user's grants. In a reply to the user, the ID is optional.
- Grants take effect immediately and are saved in `DATA_DIR/state.db`. Revoking a grant applies to new commands. The owner can cancel jobs that are already queued or running.

Granted users send text commands in a DM to the userbot or in a shared chat. The bot replies with progress and uploads in that chat. `.mirror` accepts HTTP(S) URLs, magnet links, and replies to `.torrent` attachments. Use `.files <id>` and `.select <id> <files|all>` to choose files from a magnet. Users with a download grant can use `.status` and `.cancel <id>` for their own tasks in the chat where they started them. Saved downloads are available for reuse by the original requester in that chat.

## Stage 2 Manual Test

1. Send `.yt <url>` in Saved Messages using a 720p video about 10 minutes long. Choose **720p (default)** if a resolution menu appears.

   - The message shows the filename, percentage, size, speed, and ETA and updates at most once every five seconds.
   - After the upload, Telegram can play the video immediately with the expected duration and resolution.
   - Confirm that FFmpeg remuxes the video with `-c copy`, which preserves the original encoding.

2. Send `.yt <playlist_url>` and confirm the bot reports that playlists are unsupported.
3. Send `.ytaudio <url>` and choose **Original audio** if prompted. Send `.ytaudio <url> mp3` to get an `.mp3` file directly.
4. Submit more than `MAX_CONCURRENT` tasks, then send `.status`. Confirm it shows active and queued tasks with their progress.
5. Send `.cancel <id>` for a running task. Confirm the download stops, the partial files in `~/.userbot/tmp/<id>` are removed, and the progress message disappears three seconds after showing the cancellation.

## Stage 3 Manual Test

1. Confirm that `DOWNLOAD_DIR` points to the microSD card, for example `~/storage/external-1/dl`, and has at least `MIN_FREE_GB` of free space.
2. Send `.mirror <direct_url_to_3gb_file>` and choose **Upload to Telegram** if prompted.

   - `aria2c` starts automatically on `127.0.0.1:6800` with `--file-allocation=none`.
   - The bot downloads the file to the SD card. If it exceeds `UPLOAD_LIMIT_MB`, the bot splits it into `.part001`, `.part002`, and so on in `~/.userbot/tmp/<id>` before uploading the parts to Telegram.

3. Send `.mirror <magnet_link>` and wait for the folder list. Open a folder with `.files <id> folder <number>` and add a page number at the end to browse other pages. Use `.files <id> 2` to open the second page of the root folder. Select files with `.select <id> 1,3-5` or select everything with `.select <id> all`. aria2 starts the download once it receives your selection. Use `.cancel <id>` to cancel while the bot waits for your selection. If `AUTO_DELETE=false`, the bot keeps the files in `DOWNLOAD_DIR/mirror-<id>`.

   - Reply to a message containing a `.torrent` file with `.mirror` to download it. aria2 stops seeding after the download finishes (`--seed-time=0`).

4. Test storage commands.

   - Send `.ls` and confirm it lists the files in `DOWNLOAD_DIR`, their sizes, and the free space.
   - Send `.del <filename>` or `.del all` and confirm the bot deletes the requested files. The bot rejects path traversal such as `../`.
   - Set `MIN_FREE_GB` higher than the available space and submit a mirror download. Confirm that it is rejected before downloading.

## Inline Controls

All inline menus use the companion bot configured in `MAGNET_MENU_BOT_TOKEN`. To set one up, create a bot with `/newbot` in `@BotFather` and put its token in `.env`.

Enable inline mode by sending `/setinline` to `@BotFather`, choosing the companion bot, and entering a prompt such as `Open a userbot menu`. Restart the userbot from Termux with `sv restart userbot` if you use `termux-services`.

Only the userbot owner can use menu buttons. When an inline menu is the command response, the bot removes the typed message after it posts. Follow-up menus for a running mirror or a batch appear alongside the progress or summary. Send the command again if a menu expires. Text responses are available in chats that restrict inline messages.

| Command | Buttons |
| --- | --- |
| `.menu` | Open Tasks, Files, Links, System, Access, and the Help command reference. |
| `.status` or `.history [count]` | Page through active or recent tasks. Confirm cancellation or retry an eligible task with a saved source. Bare `.cancel` and `.retry` also open these menus. |
| `.ls [keyword]` or `.del` | Browse files, sort by name, size, or date, and select an item to create a link or confirm deletion. Type a keyword after `.ls` to filter names. |
| `.links [page]` or `.unlink` | Browse active links, send one privately, or confirm sharing or revocation. |
| `.access [page]` | Browse granted users and revoke their commands. |
| `.sys` | Refresh system status, ping, or start a speed test with progress. The private owner chat also has log-length presets and a restart confirmation. |
| `.logs [count]` | Browse recent logs in the private owner chat. |
| `.yt <url>` or `.ytaudio <url>` | Choose a resolution limit or audio format. An explicit resolution or `mp3` starts the download directly. |
| `.info <url>` | Preview a video, then choose video, audio, or direct-link options. For a standalone preview, type `@your_bot info <url>` in Telegram. |
| `.mirror <url>` | Choose a Telegram upload or a direct link. For a magnet, open folders and select the files to download. |
| `.link [url\|filename]` | Browse local files or choose an expiry for a source. An explicit `--ttl` skips the expiry menu. |
| `.grab` as a reply | Pick a URL or Telegram attachment, then choose an upload or direct link. |

The dashboard and its text fallback disappear after 30 seconds of inactivity. Each valid owner button action restarts the timer when it finishes.

Links created in a shared chat go to the owner's private chat by default. To post one in the current chat, use **Share here** in `.links` or add `--share` at the end of `.link`.

Send `.batch` with one URL per line to queue downloads and open task controls. Reply to a `.torrent` attachment with `.mirror` to queue it, or with `.link` to choose its link expiry. Run `.cookie` in Saved Messages.

In the magnet file picker, use **⬅️** and **➡️** to change pages and **⬆️ Parent folder** to go up one level. Tap the files you want, then **Download selected files**. The text picker uses `.files` and `.select`.

### Download From a Reply

Reply to a message with `.grab` to choose a link or an attached document or photo. For a YouTube link, the menu also offers video quality and audio format. Direct-link results use the same private delivery rules as `.link`.

With text commands, reply to the original message again using `.grab 1 upload`, `.grab 1 link --ttl 2h`, or `.grab file link`. The number comes from the source list. Attachments are saved under `DOWNLOAD_DIR/telegram-<task_id>`. Successful uploads apply `AUTO_DELETE`.

### Repeated Downloads

When a request matches an active URL and download format, the bot opens the existing task. For a completed download that still has a verified copy on disk, choose **Reuse saved file** or **Download again**. Reusing a saved copy preserves it. The bot records files for reuse on new downloads, and retained copies are discoverable while their task records remain in history.

Append `--reuse` or `--fresh` to a URL command to choose through text. New YouTube downloads include the task ID in the filename so separate downloads keep their own versions.

## Cloudflare Tunnel Setup for Direct Links Behind CGNAT

### Option A — Quick Tunnel with a New URL on Each Restart

```bash
cloudflared tunnel --url http://127.0.0.1:8080
```

Copy the `https://xxxx.trycloudflare.com` URL into `PUBLIC_BASE_URL` in `.env`, then restart the bot.

### Option B — Named Tunnel with a Fixed Domain

Use a named tunnel for 24/7 operation.

1. Sign in to Cloudflare with `cloudflared tunnel login`.
2. Create the tunnel with `cloudflared tunnel create userbot-dl`.
3. Set up the DNS route with `cloudflared tunnel route dns userbot-dl dl.example.com`.
4. Create `~/.cloudflared/config.yml`.

   ```yaml
   tunnel: <TUNNEL_UUID>
   credentials-file: /data/data/com.termux/files/home/.cloudflared/<TUNNEL_UUID>.json
   ingress:
     - hostname: dl.example.com
       service: http://127.0.0.1:8080
     - service: http_status:404
   ```

5. Set `PUBLIC_BASE_URL=https://dl.example.com` in `.env`.
6. Start the tunnel with `cloudflared tunnel run userbot-dl`.

## Stage 4 Manual Test

1. Confirm that the file server and `cloudflared` are running and that `PUBLIC_BASE_URL` is set in `.env`.
2. In Saved Messages, send `.link <url>` or `.link <existing_filename>` and choose an expiry if prompted. The bot returns a URL like `https://.../token/filename`.
3. Test downloads and resuming from another network, such as mobile data.

   ```bash
   curl -I "https://dl.example.com/<token>/<filename>"
   curl -C - -O "https://dl.example.com/<token>/<filename>"
   ```

   Confirm the server returns `Accept-Ranges: bytes` and responds with `206 Partial Content` when resuming.

4. Change one character in `<token>` or access `/` and confirm that the server returns HTTP `404`.

## 24/7 Autostart with Termux:Boot and termux-services

1. Install **Termux:Boot** from F-Droid and open it at least once. Set Android battery usage to **Unrestricted** for both **Termux** and **Termux:Boot**.
2. Install the `runit` service and boot script from a regular user session.

   ```bash
   cd ~/userbot
   chmod +x scripts/start.sh
   ./scripts/start.sh --install-service
   ```

3. Close Termux completely and reopen it to start `termux-services`. Run these commands.

   ```bash
   sv up userbot
   sv status userbot
   ```

   If you use a named Cloudflare Tunnel around the clock, you can also create a separate `runit` service for `cloudflared tunnel run userbot-dl`.

## Stage 5 Manual Test

1. Start a large download with `.mirror <url>`, then force-stop the bot process with `kill -9` or close Termux.
2. Start the bot again.

   - Check `~/.userbot/userbot.log` for a message about interrupted-task cleanup.
   - Check `~/.userbot/tmp/` and `DOWNLOAD_DIR`. The bot should have removed the partial files from the interrupted task and kept completed files.

3. Reboot the Android phone without opening Termux manually.

   - Wait about 30 seconds after the phone starts.
   - Send `.ping` and `.sys` in Saved Messages from another phone or a computer. Confirm the bot responds normally.

## Additional Commands

- `.profile` shows the signed-in account. Reply to a person's message with `.profile` to see that sender's name, username, Telegram ID, and any available bio and profile photo.
- `.sys` shows uptime, Python version and architecture, CPU and load average, combined storage usage, RAM and the bot's RSS, battery status and temperature where available, and the status of the task queue, aria2, and file server.
- `.speedtest` measures latency, download speed (10 MB), and upload speed (2 MB) through Cloudflare Speedtest without extra dependencies.
- `.logs [count]` shows up to 50 lines from the end of `DATA_DIR/userbot.log` (20 by default).
- `.restart` closes connections cleanly and restarts the bot process.
- `.history [count]` shows recent tasks from the `tasks` table in `state.db`. The inline menu offers up to 50 entries by default and shows source and error details in the private owner chat. The text command defaults to 10 entries.
- `.retry <id>` reruns a `failed` or `cancelled` task using the source saved in the `retry_cmd` column.
- The bot removes `completed`, `failed`, and `cancelled` tasks from history after `HISTORY_KEEP_DAYS` days. The default is 30. Use `0` to keep all history. Cleanup runs at startup and at most once an hour afterward.

## File Search, Direct Links, and Downloads

- `.ls [keyword] [--sort name|size|date] [--page N]` lists 10 files or folders per page. Searches are case-insensitive. The default order is by name. Use `size` for largest first or `date` for most recently modified first. For example, `.ls movie --sort size --page 2` opens the second page of results for `movie`.
- `.link <url|filename> [--ttl duration] [--share]` creates a direct link with a lifetime such as `30m`, `2h`, or `1d`. Use `.link "vacation video.mp4" --ttl 2h` for a local file, or reply to a message with a `.torrent` attachment with `.link --ttl 1d`. The default lifetime comes from `LINK_TTL_HOURS`.
- `.links [page]` lists active direct links, their IDs, and the time remaining. Use `.unlink <id>` with an ID from the list to revoke a link.
- `.info <url>` shows the title, duration, and resolution before download. The thumbnail appears as a photo reply if Telegram can fetch it. Use the URL of a single video, for example `.info https://youtu.be/aqz-KE-bpKQ`.
- `.batch` queues multiple URLs. Send one URL per line, up to 10 nonempty lines. The bot skips duplicate and invalid URLs. It uses yt-dlp for YouTube URLs and aria2 for other HTTP(S) URLs and magnet links. Each task has its own ID and progress message, and you can manage it with `.status`, `.cancel`, and `.retry`.

Send the following in one Telegram message.

```text
.batch
https://youtu.be/aqz-KE-bpKQ
https://www.w3.org/WAI/ER/tests/xhtml/testfiles/resources/pdf/dummy.pdf
```

## Members-Only YouTube Videos

Run `.cookie` in Saved Messages on the Telegram account that runs the userbot. Use cookies from a YouTube account with a membership to the channel.

- For cookie text, send `.cookie NAME=value; OTHER=value`. You can include the `Cookie:` prefix.
- For a Netscape cookie file, upload it to Saved Messages and reply to the document with `.cookie`. The file size limit is 64 KiB.

The bot replaces the command text with a status message and saves the cookies in `DATA_DIR/youtube-cookies.txt`. The next request uses the new cookies without a restart. Check access with `.info <video_url>`, then download with `.yt <video_url>` or `.ytaudio <video_url>`. The bot also uses the cookies for YouTube URLs in `.batch` and `.link`, including tasks rerun with `.retry`.

If the account session expires, run `.cookie` with fresh cookies.

You can set `YTDLP_COOKIES_FILE` in `.env` to a local Netscape cookie file as a fallback when `.cookie` has saved none. Keep the file outside `DOWNLOAD_DIR` with permissions set to `600`. Restart the bot from Termux after changing the location in `.env`.
