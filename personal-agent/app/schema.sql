-- 个人 agent 的表结构。{dim} 由 app/db.py 在启动时替换成 EMBED_DIM。
-- 注意：换 embedding 维度必须删表重建，if not exists 不会改变已有列类型。

create extension if not exists vector;

create table if not exists sessions (
    id         text primary key,
    client_id  text not null default 'unknown',
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create table if not exists episodes (
    id         bigserial primary key,
    session_id text not null references sessions (id) on delete cascade,
    role       text not null check (role in ('user', 'assistant')),
    content    text not null,
    meta       jsonb not null default '{}'::jsonb,
    created_at timestamptz not null default now()
);
create index if not exists episodes_session_idx on episodes (session_id, id);

create table if not exists docs (
    id         text primary key,
    path       text not null unique,
    title      text,
    tier       text not null default 'internal',
    pages      int,
    created_at timestamptz not null default now()
);

create table if not exists chunks (
    id        bigserial primary key,
    doc_id    text not null references docs (id) on delete cascade,
    ord       int not null,
    page      int,
    heading   text,
    content   text not null,
    embedding vector({dim})
);
create index if not exists chunks_doc_idx on chunks (doc_id);
create index if not exists chunks_embedding_idx
    on chunks using hnsw (embedding vector_cosine_ops);

create table if not exists jobs (
    id          bigserial primary key,
    kind        text not null,
    payload     jsonb not null default '{}'::jsonb,
    status      text not null default 'queued'
                check (status in ('queued', 'running', 'done', 'failed')),
    result      jsonb,
    error       text,
    created_at  timestamptz not null default now(),
    started_at  timestamptz,
    finished_at timestamptz
);
create index if not exists jobs_status_idx on jobs (status, id);

create table if not exists index_meta (
    id              int primary key default 1,
    embedding_model text not null,
    dimension       int not null,
    normalized      boolean not null,
    built_at        timestamptz not null default now()
);

-- ============ 资料库（资料整理 / 资料浏览） ============
-- docs 是 v1 就有的表，这里用 alter 补齐字段，保证老库直接升级不丢数据。

create sequence if not exists docs_seq;

alter table docs add column if not exists seq           int;
alter table docs add column if not exists category      text;
alter table docs add column if not exists title_zh      text;
alter table docs add column if not exists title_en      text;
alter table docs add column if not exists lang          text;
alter table docs add column if not exists summary       text;
alter table docs add column if not exists tags          text[] not null default '{}'::text[];
alter table docs add column if not exists sha256        text;
alter table docs add column if not exists size_bytes    bigint;
alter table docs add column if not exists original_name text;
alter table docs add column if not exists title_key     text;
alter table docs add column if not exists pair_id       text;
alter table docs add column if not exists status        text not null default 'ready';
alter table docs add column if not exists analysis      jsonb not null default '{}'::jsonb;
alter table docs add column if not exists updated_at    timestamptz not null default now();

-- 老数据补编号：只在 seq 为空时跑，重启多次也不会串号。
update docs set seq = nextval('docs_seq') where seq is null;

create unique index if not exists docs_seq_uq on docs (seq);
create unique index if not exists docs_sha_uq on docs (sha256) where sha256 is not null;
create index if not exists docs_title_key_idx on docs (title_key);
create index if not exists docs_category_idx on docs (category, seq desc);

alter table jobs add column if not exists progress jsonb not null default '{}'::jsonb;

create table if not exists doc_threads (
    id         bigserial primary key,
    doc_id     text not null references docs (id) on delete cascade,
    title      text not null default '新对话',
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);
create index if not exists doc_threads_doc_idx on doc_threads (doc_id, id desc);

create table if not exists doc_messages (
    id         bigserial primary key,
    thread_id  bigint not null references doc_threads (id) on delete cascade,
    role       text not null check (role in ('user', 'assistant')),
    content    text not null,
    citations  jsonb not null default '[]'::jsonb,
    created_at timestamptz not null default now()
);
create index if not exists doc_messages_thread_idx on doc_messages (thread_id, id);
