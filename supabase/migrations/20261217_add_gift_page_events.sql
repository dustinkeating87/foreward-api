create table if not exists public.gift_page_events (
  id bigint generated always as identity primary key,
  session_id text not null,
  event text not null,
  utm_content text,
  created_at timestamptz not null default now(),
  unique (session_id, event)
);
alter table public.gift_page_events enable row level security;
