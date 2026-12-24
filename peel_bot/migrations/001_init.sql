-- Everyone who has talked to the bot. Anyone may use it unless blocked.
create table users (
    id           bigint primary key,              -- Telegram's user id
    username     text,
    role         text        not null default 'user' check (role in ('user', 'admin')),
    blocked      boolean     not null default false,
    created_at   timestamptz not null default now(),
    last_seen_at timestamptz not null default now()
);

-- Changed with /set and /setapp.
create table settings (
    key        text primary key,
    value      text        not null,
    updated_at timestamptz not null default now()
);

insert into settings (key, value) values
    -- Conversions one person may start in 24 hours. Admins have no limit.
    ('daily_limit', '10'),
    -- Seconds the worker may spend converting per calendar month. 36000 on 4 CPUs
    -- is 80% of Cloud Run's free 180,000 CPU-seconds.
    ('monthly_worker_seconds', '36000');

-- Stickers picked one by one, until /done turns them into a pack.
create table collection_items (
    user_id   bigint      not null references users on delete cascade,
    unique_id text        not null,
    file_id   text        not null,
    kind      text        not null,
    emoji     text        not null,
    added_at  timestamptz not null default clock_timestamp(),
    primary key (user_id, unique_id)
);

-- One row per requested conversion: the queue's payload and the usage log.
create table jobs (
    id                bigint generated always as identity primary key,
    user_id           bigint      not null references users,
    chat_id           bigint      not null,
    status_message_id bigint      not null,
    source            text        not null,        -- a set's name, or mine-<name> for a collection
    source_hash       text        not null,
    title             text        not null,
    stickers          jsonb,                       -- cleared once finished
    sticker_count     integer     not null,
    status            text        not null default 'queued'
                      check (status in ('queued', 'running', 'done', 'failed')),
    from_cache        boolean     not null default false,
    attempts          integer     not null default 0,
    delivered         integer     not null default 0, -- packs already sent, so that a retry continues
    pack_count        integer,
    failed_count      integer,
    error             text,
    worker_seconds    real        not null default 0,
    created_at        timestamptz not null default now(),
    heartbeat_at      timestamptz,
    finished_at       timestamptz
);
create index jobs_user_created on jobs (user_id, created_at);
create index jobs_created on jobs (created_at);
-- Tapping the button twice must not convert twice.
create unique index jobs_one_active on jobs (user_id, source) where status in ('queued', 'running');

-- Finished packs. Telegram keeps the files, so sending one again needs only its id.
create table packs (
    source_hash   text        not null,            -- covers the stickers and the converter's version
    number        integer     not null,
    source        text        not null,
    title         text        not null,
    file_id       text        not null,
    sticker_count integer     not null,
    animated      boolean     not null,
    bytes         integer     not null,
    times_sent    integer     not null default 1,
    created_at    timestamptz not null default now(),
    primary key (source_hash, number)
);

-- Usage that isn't a conversion, such as downloading the app.
create table events (
    id         bigint generated always as identity primary key,
    user_id    bigint      not null references users,
    kind       text        not null,
    created_at timestamptz not null default now()
);
create index events_kind_created on events (kind, created_at);
