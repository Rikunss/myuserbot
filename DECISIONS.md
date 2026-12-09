# Technical Decision Log (`DECISIONS.md`)

This document records implementation decisions the PRD leaves open. It prioritizes simplicity, low memory use (under 300 MB), and full compatibility with Termux on unrooted Android devices.

## Stage 1 — Foundation

1. **Project layout under `userbot/`**

   The project keeps modules in `userbot/bot/` and scripts in `userbot/scripts/`, following the architecture diagram in the PRD.
2. **Root checks and secret redaction in logs**

   - `ensure_not_root()` checks `os.geteuid() == 0` on POSIX and exits if the process is running as root.
   - `RotatingFileHandler` (5 MB with three backups) uses `_SecretRedactingFilter` to redact `API_HASH` and `ARIA2_RPC_SECRET`, even if they appear in error messages.

3. **Optional `cryptg` dependency in `requirements.txt`**

   `cryptg` often needs a Rust or C compiler on ARM devices running Termux. Telethon works with pure-Python `pyaes`, so `install_termux.sh` skips `cryptg`.
4. **Lightweight `aiohttp` installation on Termux**

   `install_termux.sh` tries `pip install --prefer-binary` first and falls back to `AIOHTTP_NO_EXTENSIONS=1` if a wheel or compiler is unavailable.
5. **Cross-platform `.sys` information and Termux:API**

   - The bot reads `/proc/meminfo` (`MemTotal` and `MemAvailable`) and `/proc/self/status` (`VmRSS`) directly. This avoids the native build dependency that `psutil` would introduce.
   - The bot calls `termux-battery-status` through `asyncio.create_subprocess_exec` when the binary is available. Otherwise, it reports that Termux:API is unavailable.

6. **Automatic `ARIA2_RPC_SECRET` storage**

   If `ARIA2_RPC_SECRET` is blank in `.env`, the bot generates a random secret once and stores it in `DATA_DIR/aria2.secret` with permissions set to `600`.

## Stage 2 — YouTube and the Task Queue

7. **Running `yt-dlp` through `asyncio.create_subprocess_exec`**

   A subprocess keeps the bot entirely in `asyncio`, isolates memory use, and allows `.cancel` to stop the download immediately with `SIGTERM` or `SIGKILL`.
8. **Internal temporary directory and a separate output directory**

   `yt-dlp` uses `--paths temp:<DATA_DIR>/tmp/<task_id>` and `--paths home:<DOWNLOAD_DIR>`. Partial files and temporary streams stay on internal storage, and the final file moves to `DOWNLOAD_DIR` on the SD card. `.cancel` removes the task's entire temporary directory.
9. **Format selection that preserves video encoding**

   `.yt` uses `--merge-output-format mp4/mkv` and prefers `avc1+mp4a` or `mp4+m4a` up to the resolution limit (720p by default). `.ytaudio` uses `bestaudio` and converts to MP3 only when requested.
10. **Playlist checks before downloading**

    The bot checks URL patterns such as `/playlist`, `/@`, `/channel/`, and `list=` without `v=`. It also checks metadata with `yt-dlp --flat-playlist --dump-single-json --no-playlist`.
11. **SQLite task queue database at `DATA_DIR/state.db`**

    Python's built-in SQLite support keeps storage lightweight and allows recovery of interrupted tasks at startup. The table records the `queued`, `download`, `selecting`, `processing`, `upload`, `completed`, `failed`, and `cancelled` statuses. The bot converts legacy Indonesian statuses to their English equivalents when it initializes the database.

## Stage 3 — Mirroring, Storage, and File Splitting

12. **Large files split into byte chunks (`.part001`, `.part002`, and so on)**

    The bot splits files that exceed `UPLOAD_LIMIT_MB` with a 4 MB I/O buffer. Calling `await asyncio.sleep(0)` between chunks keeps the event loop responsive without threads. For limits of at least 100 MB, the bot uses 95% of the limit (1900 MiB for 2000 and 3800 MiB for 4000) to stay below Telegram's binary and decimal limits. The same method works for formats such as `.iso`, `.zip`, and `.mkv` and preserves the original encoding.
13. **Managing the `aria2c` daemon**

    The bot tries to connect to RPC at `127.0.0.1:<ARIA2_RPC_PORT>`. If the daemon is down and the binary is available, the bot starts it with `scripts/aria2.conf`, `--file-allocation=none`, `--seed-time=0`, `--rpc-listen-all=false`, and a local secret.
14. **Free-space check with `MIN_FREE_GB`**

    Before starting `.yt`, `.ytaudio`, or `.mirror`, the bot checks the free space in `DOWNLOAD_DIR` and rejects the download with an explanation if space falls below `MIN_FREE_GB`.

## Stage 4 — Direct Links and the File Server

15. **Link tokens stored in SQLite (`file_links` in `state.db`)**

    SQLite stores a token and `expires_at` value for each file so shared links survive a bot restart until they expire. `LINK_TTL_HOURS` sets the default lifetime.
16. **Low-memory `aiohttp` streaming with 256 KB chunks**

    `FileServer` listens on `127.0.0.1:HTTP_PORT` and serves files through `StreamResponse`. It supports `GET`, `HEAD`, and `Range` (`206 Partial Content` or `416`). It returns `404` for invalid or expired tokens, requests to the root path, or path traversal.
17. **Routing `.link <url>`**

    The bot links directly to an existing file in `DOWNLOAD_DIR`. It downloads YouTube URLs with `yt-dlp` and uses aria2 for HTTP URLs, magnet links, and replies to `.torrent` attachments. The resulting files remain on disk for direct access.

## Stage 5 — 24/7 Operation and Recovery

18. **Interrupted-task recovery through SQLite `partial_paths`**

    Each task saves its `temp_dir` and `partial_paths` list in `state.db`. Partial paths include `.aria2` control files and fragments in `DOWNLOAD_DIR`. On startup, `TaskQueue.recover_interrupted()` marks leftover `queued`, `download`, `selecting`, `processing`, and `upload` tasks as `failed` and removes their partial files. Completed files remain available.
19. **Telethon reconnection, `termux-services` (`runit`), and Termux:Boot**

    `TelegramClient` uses `connection_retries=-1, retry_delay=5` to tolerate intermittent 2.4 GHz Wi-Fi. The `--install-service` option in `scripts/start.sh` registers the `userbot` service with `runit` and links the boot script into `~/.termux/boot/`. The boot script calls `termux-wake-lock`.

## Operational Commands (`.sys`, `.speedtest`, `.logs`, `.restart`)

20. **Combined storage information in `.sys`**

    When `DATA_DIR` and `DOWNLOAD_DIR` share a device or partition (the same `st_dev`), `.sys` shows one storage total. For separate devices, such as internal storage and a microSD card, it shows both on the same line (`Storage: Internal ... | Download/SD ...`). It also shows CPU cores and load, the Python runtime, battery temperature when available, and the status of the queue, aria2, and file server.
21. **Cloudflare Speedtest through `aiohttp`**

    The bot uses its existing `aiohttp` dependency to reach the public endpoint at `speed.cloudflare.com`. The test runs three latency checks, downloads 10 MB, and uploads 2 MB to limit memory and data use.
22. **Clean shutdown before `.restart` calls `os.execv`**

    The bot shuts down Telethon, `TaskQueue`, `FileServer`, and aria2, then replaces the process with `os.execv`. This works for both manual starts and `runit` services.

## Task History (`.history`, `.retry`, and Pruning)

23. **Complete retry arguments in `retry_cmd`**

    Each task records the original arguments needed for a retry, such as `url 480` for `.yt`, `url mp3` for `.ytaudio`, a URL or magnet link for `.mirror`, and a remote URL for `.link`. `.retry` recreates the task through the same handler. Tasks created by replying to a `.torrent` attachment lack a `retry_cmd`, so the bot reports that it cannot retry them. The schema migration uses `ALTER TABLE ... ADD COLUMN retry_cmd`, as it does for `partial_paths`.
24. **`.history` reads the `tasks` table directly**

    The query uses `ORDER BY created_at DESC, updated_at DESC LIMIT n` with a limit of 50 rows. History survives restarts without loading every task into memory.
25. **History pruning with `HISTORY_KEEP_DAYS`**

    `prune_history()` deletes only `completed`, `failed`, and `cancelled` tasks whose `updated_at` is older than the cutoff. Pruning runs at startup, and the worker limits it to once per hour to reduce SQLite writes.
