# Peel bot

Send it a Telegram sticker and it sends back a pack that [Peel](https://github.com/The0xArchitect/peel-app), the Android app, can add to WhatsApp.
Handles static (WEBP), animated (TGS) and video (WEBM) stickers.

## Set up

1. `brew install ffmpeg uv` if you don't have them.
2. In Telegram, message **@BotFather**, send `/newbot`, and copy the token.
3. `cp .env.example .env` and paste the token after `BOT_TOKEN=`.
4. `uv run peel-bot`
5. Message your bot. It replies with your Telegram id. Put that after `ALLOWED_USER_IDS=` and restart the bot.

The bot works only while this is running, and only for the ids you list.

## Use

- **A whole pack:** send any sticker from it and tap *Convert whole pack*, or send its `t.me/addstickers/…` link.
- **Favourites:** tap *Add to my collection* on each one, then send `/done Pack name`.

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
| `peel_bot/jobs.py` | Downloading, converting in parallel, caching |
| `peel_bot/bot.py` | Telegram messages and buttons |

Converted stickers are cached in `data/cache`. It's safe to delete.

Run the tests with `uv run pytest`. They also need `webpmux` (`brew install webp`).
