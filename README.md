# Corning Media Automation (`scraper`)

Standalone Telegram controller for an owner, authorized admins, and one or more already-deployed Corning bots. By default (`mode=auto`, `caption=replace`), it fetches posts from source channels, uploads **only the exact untouched media** (no caption, no buttons) to the Corning bot's database channel, generates the shareable Corning link, replaces old links inside the original caption text with the new Corning link, and publishes **that caption text only (no media)** to the destination channel.

## Features

- **Old bot `?start=` link conversion (link-only destination):** If a source post (text-only, media/photo preview, album, or inline URL button) contains an external `t.me/<oldbot>?start=...` link, the bot sends `/start <payload>` via the logged-in user session, uploads **only the fetched media** to Corning DB (verified via SHA-256 / photo dHash / video metadata), generates the Corning link, removes **all old captions, headers, promo links, `@mentions`, and buttons**, and publishes **strictly the new Corning link** to destination (keeping the source preview media if the source had one, or text-only otherwise). Normal media posts without old bot links upload exact media-only to DB and publish strictly the new Corning link text in default `caption=replace` mode (switchable via `/caption replace|link|keep`).
- **Auto-source fetch:** Set `/destination` and `/filebot use`, then send private post links (`https://t.me/c/<channel>/<msg_id>`, 1–50 links). Accessible source channels are verified and saved automatically without running `/source add` first.
- **Owner-managed admins:** Authorize or revoke trusted user IDs dynamically (no restart required) with `/admin add|remove|list|clear`. Sensitive actions (`/admin`, `/login`, `/logout`, `/update`) remain strictly owner-only.
- **Startup / restart alerts:** Whenever the bot starts or restarts, it notifies `OWNER_ID` with bot username, timestamp (IST), user session status, mode/caption, queue summary, sources count, destination, active filebot, and admin count.
- **Inline-only small-caps UI + `/commands`:** All controls use inline buttons (no persistent bottom reply keyboard; any older cached reply keyboard is automatically removed on restart). `/start` opens the inline menu (`▸ sᴇᴛᴛɪɴɢs`, `▸ ǫᴜᴇᴜᴇ`, `▸ ᴘʀᴇᴠɪᴇᴡ`, `▸ ғɪʟᴇʙᴏᴛs`, plus owner-only `◈ ᴀᴅᴍɪɴs`, `◈ ʟᴏɢɪɴ`, `↻ ᴜᴘᴅᴀᴛᴇ`), and Telegram's `/` command autocomplete menu is registered automatically on startup.
- **QR & phone login:** `/login` (phone/code/2FA, deletes credential messages before processing) and `/login qr` (auto-refreshing QR login with DC migration). Session strings are encrypted at rest with a key derived from `API_HASH`.
- **Verified media transfer:** Reuses cached media when Telegram allows it; otherwise downloads via the user session, uploads through the bot to the unprotected Corning database channel, and verifies SHA-256 digests before generating links and before publishing.
- **Verification wait & auto-resume (no bypass, no button):** If an external bot `?start=` link requires token, ad, or force-join verification (does not send media directly), the queue holds that job in **Queued** (never bypassed or lost), sends **one** alert, and automatically re-checks on a gentle 45–120s backoff. As soon as you finish verification in your Telegram account, the bot picks up the media and continues the batch on its own.
- **Live batch progress card & auto-retry:** Multi-post `/batch` runs edit one button-free live progress message (`[████████░░] done/total`, Published/Failed/Skipped/Uncertain counts) and automatically retry transient failures (up to 2 passes) without manual clicks. `/queue retryfailed` remains available as an optional command.
- **Auto-monitor mode (ON by default):** Gently polls configured source channels every 45 seconds using the logged-in user session (skipping old history on first sync and deduplicating albums) and automatically queues new posts as they arrive. Toggle anytime with `/watch on|off|status`.
- **Post scheduler & multi-destination (`/schedule`):** Set posting intervals (e.g. `30m`, `2h`, `1h30m`), quiet hours in IST (e.g. `00:00 06:00` so nothing posts overnight), and extra destination channels with optional per-channel rules. Media is uploaded to Corning DB only once and fanned out automatically when each channel's window opens.
- **Per-bot routing & interactive bot picker (`/route`):** Map each bot (e.g. `@corning1_bot`, `@meloni_robot`) to its own separate destination channels and optionally bind source channels so `/watch` routes automatically without mixing channels. When 2+ bots are added and you manually send links or `/batch`, the bot asks which bot to scrape for every time (reply `1`/`2`, `@botname`, or tap the inline button).
- **Auto-quoted channel title & link format:** Every destination post automatically fetches that channel's own name and renders it inside a Telegram quote block on top, followed by a second quote block containing `Here is the link:` and the Corning link (cached for 10 min per channel, UTF-16 entity safe).
- **Crash recovery & upload recovery:** Resumes queued jobs after restarts; interrupted uploads/publishes are marked **Uncertain**. Visible database uploads can be recovered with `/queue resolve JOB_ID upload DB_MESSAGE_ID [...]`.
- **Self-update from Telegram:** Owner can run `/update` (checks origin `providerog/scraper`, branch `main`, clean tracked state, fast-forward fetch, rebuilds images, waits for healthchecks).

## Setup (Ubuntu VPS + Docker Compose)

```sh
git clone https://github.com/providerog/scraper.git
cd scraper
umask 077
cp -n .env.example .env
chmod 600 .env
nano .env
docker compose config --quiet
docker compose up -d --build
docker compose ps
docker compose logs --tail 40 automation
```

Required `.env` variables:
- `API_ID` — from my.telegram.org
- `API_HASH` — from my.telegram.org
- `BOT_TOKEN` — controller bot token from @BotFather
- `OWNER_ID` — your numeric Telegram user ID
- `COMPOSE_PROJECT_NAME` — defaults to `scraper`
- `GITHUB_TOKEN` — optional read-only token (only needed if the repo is private)

Keep `.env` and `data/` out of Git.

## Commands

### Owner & Authorized Admins
- `/start` — help summary and inline menu
- `/settings` — current routes, destination, mode, caption mode, position, watermark, watch status, schedule, filebots, admin count
- `/watch on|off|status` — auto-monitor configured source channels every 45s (new posts only; requires `/login`)
- `/route` | `/route list` — show all bot → destination and source → bot routes
- `/route bot @bot -100DEST1 [-100DEST2 ...]` — assign separate destination channel(s) exclusively to `@bot`
- `/route bot @bot add|remove -100DEST` | `/route bot @bot clear` — adjust a bot's destination list
- `/route source -100SOURCE @bot` | `/route source remove -100SOURCE` — auto-route `/watch` posts from a source to `@bot`
- `/schedule` | `/schedule on|off` — view or toggle the post scheduler
- `/schedule every 30m` (or `2h`, `1h30m`, `off`) — set global gap between posts
- `/schedule quiet 00:00 06:00` (or `off`) — pause posting during quiet hours (IST)
- `/schedule dest add|remove|on|off -100CHANNEL_ID [...]` — add (supports multiple IDs), remove, or toggle extra destination channels
- `/set_forward_config -100SOURCE -100DEST1 -100DEST2 ...` — set the **source channel (first ID)** and bulk-add multiple destination channels in one command (spaces, commas, or newlines; prefix with `@bot` to assign both the source route and destination channels exclusively to that bot)
- `/schedule dest every -100CHANNEL_ID 60m|default` — per-channel posting interval
- `/schedule dest quiet -100CHANNEL_ID 00:00 06:00|default` — per-channel quiet hours (IST)
- `/mode auto|preview` — `auto` (default) publishes straight to destination; `preview` waits for `/confirm ID`
- `/caption replace|link|keep` — `replace` (default) uploads media-only to DB and sends text-only caption with old links replaced to destination; `link` sends media + link only; `keep` sends media + original caption + link
- `/destination set -100CHANNEL_ID` — set destination channel (bot must be admin with post rights)
- `/filebot add botusername -100DB_ID [-100DEST_ID]` — bind a Corning bot to its database channel (optional destination ID also sets destination and auto-selects the bot; `@` optional)
- `/filebot use @BotUsername` | `/filebot list` | `/filebot remove @BotUsername` | `/filebot off`
- `/source add|remove -100CHANNEL_ID` — manually manage sources (optional; sending a post link auto-adds accessible sources)
- `/position before|after` — where to place the Corning link if the caption has no old link (or when `caption=keep`)
- `/watermark @FreeDish1` | `/watermark pos bottom-right` | `/watermark on|off` — promotional pill watermark on DB photos only (videos/docs untouched; uses Pillow, zero `ffmpeg` overhead)
- `https://t.me/c/1234567890/42` — submit 1–50 post links (auto-publishes with no confirmation prompt)
- `/batch <first_link> <last_link>` — queue an inclusive range of up to 500 posts from the same channel (works on one line or across lines)
- `/queue` | `/queue done` | `/queue pause` | `/queue resume` | `/queue retryfailed` | `/queue cancel` | `/queue discard`
- `/queue resolve ID` | `/queue resolve ID retry` | `/queue resolve ID cancel` | `/queue resolve ID upload DB_MESSAGE_ID [...]`

### Owner Only
- `/login` — connect Telegram user account (phone/OTP/2FA)
- `/login qr` — connect via QR code (`Settings > Devices > Link Desktop Device`)
- `/login cancel` — stop an unfinished login
- `/logout` — disconnect and remove saved local session
- `/admin` | `/admin list` | `/admin add USER_ID` | `/admin remove USER_ID` | `/admin clear`
- `/backup` — export a non-secret `.json` config backup directly to Telegram (routes, bots, schedule, watermark, watch, mode, caption, admins — no tokens, API keys, or user session)
- `/restore` — reply to a `.json` backup file with `/restore` (or upload it with caption `/restore`) to validate and atomically restore config on a fresh VPS
- `/update` | `/update check` | `/update status` | `/update cancel` — pull latest commits from GitHub and rebuild/restart directly from Telegram (no VPS SSH needed; skips rebuild if already up to date)

## Validation

```sh
python -m pip install -r requirements.txt
python -m unittest -v
```

## Credits

- Built for **@bob_legendd** (aka provider)
