# Peel bot

Send it a Telegram sticker and it sends back a pack that [Peel](https://github.com/The0xArchitect/peel-app), the Android app, can add to WhatsApp.
Handles static (WEBP), animated (TGS) and video (WEBM) stickers.

## How it runs

```
Telegram ──webhook──▶ peel-bot ──▶ Cloud Tasks ──▶ peel-worker ──▶ Telegram
                          └──────── Neon Postgres ────────┘
```

Two Cloud Run services share one image. `peel-bot` answers Telegram and is small. `peel-worker` converts packs, needs 4 CPUs, and can only be called by the queue. Both scale to zero.

Finished packs are remembered by Telegram file id, so a pack someone has already converted is sent again without converting it.

## Deploy

You need `gcloud` (logged in), `uv`, a Neon database, and a bot token from **@BotFather**.

1. `cp .env.example .env` and fill it in. `neon env pull` writes the database lines.
2. Commit your changes. Images are named after the last commit that changed the code.
3. `./deploy.sh`

The script creates whatever is missing, applies migrations, deploys both services and points Telegram's webhook at the new bot. Run it again for every release. It targets the project `alice-bikeshop` in `us-central1`; set `PROJECT` or `REGION` to change that.

## Use

- **A whole pack:** send any sticker from it and tap *Convert whole pack*, or send its `t.me/addstickers/…` link.
- **Favourites:** tap *Add to my collection* on each one, then send `/done Pack name`.

- **The app:** `/app` sends the Android app.

### Admins

Anyone can use the bot. The user in `ADMIN_USER_ID` also gets:

| | |
|---|---|
| `/stats` | Users, packs, stickers and worker time |
| `/setapp` | Send it as the caption of an APK, or as a reply to one, to change what `/app` sends |
| `/set daily_limit 10` | Packs each user may convert per day |
| `/set monthly_worker_seconds 36000` | Stop converting for the month after this much worker time. The default is about 80% of Cloud Run's free CPU allowance. |
| `/block 123`, `/unblock 123` | Shut a user out, or let them back in |

## What it does to fit WhatsApp's rules

- Every sticker becomes a 512x512 WebP: at most 100KB if static, 500KB if animated. Quality drops first, then frame rate.
- Packs hold 3 to 30 stickers, so bigger sets are split.
- A pack is all animated or all static, so mixed sets are separated. Fewer than 3 of one kind join the other as animations.
- WhatsApp rests on an animation's first frame. If that frame is mostly empty, the loop starts at a fuller one.

## Files

| | |
|---|---|
| `peel_bot/convert.py` | One sticker in, one WebP out. Runs as its own process per sticker. |
| `peel_bot/pack.py` | Splitting into packs and writing `.wastickers` files |
| `peel_bot/jobs.py` | Downloading and converting in parallel |
| `peel_bot/bot.py` | Telegram messages, buttons and commands |
| `peel_bot/worker.py` | Runs one queued job, and resumes it if the worker was interrupted |
| `peel_bot/tasks.py` | Puts jobs on Cloud Tasks |
| `peel_bot/server.py` | The `web`, `worker` and `register` commands |
| `peel_bot/db.py`, `peel_bot/migrations/` | Every query, and the schema |

## Test

`uv run pytest`. The tests start their own throwaway Postgres and never touch Neon or Telegram. They need `brew install ffmpeg webp postgresql`.
