-- FunHub database schema, v3 (December 2026)
--
-- Run once in a NEW Supabase project: Dashboard > SQL Editor > New query > paste > Run.
-- Replaces docs/supabase-schema.sql and docs/supabase-migration-v2.sql in the FunHub repo.
--
-- Security model: deny by default.
--   * Row-level security is on for every table and there are NO policies, so the
--     browser keys (anon / authenticated) can read and write nothing.
--   * Table and function privileges are also revoked from anon and authenticated.
--   * Only the FunHub API, holding the server-only secret key, touches the data.

begin;

-- ============================================================
-- Tables
-- ============================================================

create table if not exists public.games (
  id          uuid primary key default gen_random_uuid(),
  slug        text not null unique,
  name        text not null,
  description text,
  icon_url    text,
  created_at  timestamptz not null default now()
);

create table if not exists public.accounts (
  id            uuid primary key default gen_random_uuid(),
  email         text not null unique check (email = lower(email)),
  display_name  text not null default 'Player',
  credits       integer not null default 0 check (credits >= 0),
  is_verified   boolean not null default false,
  created_at    timestamptz not null default now(),
  last_login_at timestamptz,
  updated_at    timestamptz not null default now()
);

create table if not exists public.players (
  id             uuid primary key default gen_random_uuid(),
  device_id      text not null unique,
  display_name   text not null default 'Anonymous',
  avatar_url     text,
  account_id     uuid references public.accounts(id) on delete set null,
  local_credits  integer not null default 0 check (local_credits >= 0),
  last_active_at timestamptz not null default now(),
  is_archived    boolean not null default false,
  created_at     timestamptz not null default now(),
  updated_at     timestamptz not null default now()
);
create index if not exists players_account_idx on public.players(account_id);
create index if not exists players_last_active_idx on public.players(last_active_at);

-- 6-digit sign-in codes. Valid 10 minutes, burned after 5 wrong guesses.
create table if not exists public.otp_codes (
  id         uuid primary key default gen_random_uuid(),
  email      text not null,
  code       text not null check (code ~ '^[0-9]{6}$'),
  device_id  text not null,
  attempts   integer not null default 0,
  expires_at timestamptz not null,
  used_at    timestamptz,
  created_at timestamptz not null default now()
);
create index if not exists otp_codes_email_idx on public.otp_codes(email, created_at desc);

-- Audit trail for every credit change. Positive = added, negative = spent.
create table if not exists public.credit_transactions (
  id          uuid primary key default gen_random_uuid(),
  account_id  uuid references public.accounts(id) on delete cascade,
  player_id   uuid references public.players(id) on delete cascade,
  amount      integer not null,
  type        text not null,  -- purchase, use_hint, merge, ...
  game_slug   text,
  description text,
  metadata    jsonb not null default '{}',
  created_at  timestamptz not null default now(),
  constraint credit_txn_owner check (account_id is not null or player_id is not null)
);
create index if not exists credit_txn_account_idx on public.credit_transactions(account_id, created_at desc);
create index if not exists credit_txn_player_idx on public.credit_transactions(player_id, created_at desc);

-- Saved game state (cloud save). One row per account+game or per player+game.
create table if not exists public.game_progress (
  id            uuid primary key default gen_random_uuid(),
  account_id    uuid references public.accounts(id) on delete cascade,
  player_id     uuid references public.players(id) on delete cascade,
  game_id       uuid not null references public.games(id) on delete cascade,
  progress_data jsonb not null default '{}',
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now(),
  constraint progress_owner check (account_id is not null or player_id is not null)
);
create unique index if not exists game_progress_account_game_idx
  on public.game_progress(account_id, game_id) where account_id is not null;
create unique index if not exists game_progress_player_game_idx
  on public.game_progress(player_id, game_id) where player_id is not null;

-- PayPal orders already credited. The unique order_id stops an order being used twice.
create table if not exists public.used_order_ids (
  id              uuid primary key default gen_random_uuid(),
  order_id        text not null unique,
  player_id       uuid references public.players(id) on delete set null,
  account_id      uuid references public.accounts(id) on delete set null,
  amount          numeric(10,2) not null,
  currency        text not null default 'USD',
  credits_granted integer not null,
  package_name    text,
  created_at      timestamptz not null default now()
);

-- Signed game sessions already used to submit a score (anti-cheat).
create table if not exists public.game_sessions (
  id               uuid primary key default gen_random_uuid(),
  player_id        uuid not null references public.players(id) on delete cascade,
  game_id          uuid not null references public.games(id) on delete cascade,
  session_token    text not null unique,
  started_at       timestamptz not null default now(),
  ended_at         timestamptz,
  score            integer,
  is_valid         boolean not null default true,
  validation_notes text,
  metadata         jsonb not null default '{}'
);
create index if not exists game_sessions_player_idx on public.game_sessions(player_id, started_at desc);

-- Best score per player per game.
create table if not exists public.leaderboards (
  id         uuid primary key default gen_random_uuid(),
  game_id    uuid not null references public.games(id) on delete cascade,
  player_id  uuid not null references public.players(id) on delete cascade,
  score      integer not null,
  region     text not null default 'mix',
  category   text not null default 'all',
  metadata   jsonb not null default '{}',
  created_at timestamptz not null default now(),
  unique (game_id, player_id)
);
create index if not exists leaderboards_game_score_idx on public.leaderboards(game_id, score desc);

-- ============================================================
-- updated_at upkeep
-- ============================================================

create or replace function public.set_updated_at()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  new.updated_at := now();
  return new;
end;
$$;

drop trigger if exists accounts_updated_at on public.accounts;
create trigger accounts_updated_at before update on public.accounts
  for each row execute function public.set_updated_at();
drop trigger if exists players_updated_at on public.players;
create trigger players_updated_at before update on public.players
  for each row execute function public.set_updated_at();
drop trigger if exists game_progress_updated_at on public.game_progress;
create trigger game_progress_updated_at before update on public.game_progress
  for each row execute function public.set_updated_at();

-- ============================================================
-- Functions the API calls (each runs as one transaction)
-- ============================================================

-- Adds (positive) or spends (negative) credits on an account or an anonymous
-- player, logs it, and returns the new balance. Raises 'insufficient_credits'
-- instead of going below zero, so two requests at once can't overspend.
create or replace function public.change_credits(
  p_account_id uuid,
  p_player_id  uuid,
  p_delta      integer,
  p_type       text,
  p_game_slug  text default null,
  p_metadata   jsonb default '{}'
)
returns integer
language plpgsql
set search_path = ''
as $$
declare
  v_balance integer;
begin
  if (p_account_id is null) = (p_player_id is null) then
    raise exception 'exactly one of account or player is required';
  end if;

  if p_account_id is not null then
    update public.accounts set credits = credits + p_delta
     where id = p_account_id and credits + p_delta >= 0
    returning credits into v_balance;
    if not found then
      if exists (select 1 from public.accounts where id = p_account_id) then
        raise exception 'insufficient_credits';
      end if;
      raise exception 'account_not_found';
    end if;
  else
    update public.players set local_credits = local_credits + p_delta
     where id = p_player_id and local_credits + p_delta >= 0
    returning local_credits into v_balance;
    if not found then
      if exists (select 1 from public.players where id = p_player_id) then
        raise exception 'insufficient_credits';
      end if;
      raise exception 'player_not_found';
    end if;
  end if;

  insert into public.credit_transactions (account_id, player_id, amount, type, game_slug, metadata)
  values (p_account_id, p_player_id, p_delta, p_type, p_game_slug, coalesce(p_metadata, '{}'));

  return v_balance;
end;
$$;

-- Records a verified PayPal order and adds its credits in the same transaction.
-- Raises 'order_used' if the order was already credited.
create or replace function public.grant_purchase(
  p_order_id   text,
  p_account_id uuid,
  p_player_id  uuid,
  p_amount     numeric,
  p_currency   text,
  p_credits    integer,
  p_package    text
)
returns integer
language plpgsql
set search_path = ''
as $$
begin
  if p_credits <= 0 then
    raise exception 'invalid_credits';
  end if;

  begin
    insert into public.used_order_ids (order_id, account_id, player_id, amount, currency, credits_granted, package_name)
    values (p_order_id, p_account_id, p_player_id, p_amount, p_currency, p_credits, p_package);
  exception when unique_violation then
    raise exception 'order_used';
  end;

  return public.change_credits(
    p_account_id, p_player_id, p_credits, 'purchase', null,
    jsonb_build_object('order_id', p_order_id, 'package', p_package)
  );
end;
$$;

-- Checks a sign-in code against the newest unused code for the email.
-- Returns 'ok', 'invalid', 'expired' or 'locked' (5 wrong guesses).
create or replace function public.check_otp(p_email text, p_code text)
returns text
language plpgsql
set search_path = ''
as $$
declare
  v_row public.otp_codes%rowtype;
begin
  select * into v_row
    from public.otp_codes
   where email = lower(p_email) and used_at is null
   order by created_at desc
   limit 1
   for update;

  if not found then
    return 'invalid';
  end if;
  if v_row.expires_at < now() then
    return 'expired';
  end if;
  if v_row.attempts >= 5 then
    return 'locked';
  end if;

  if v_row.code = p_code then
    update public.otp_codes set used_at = now() where id = v_row.id;
    return 'ok';
  end if;

  update public.otp_codes set attempts = attempts + 1 where id = v_row.id;
  return case when v_row.attempts + 1 >= 5 then 'locked' else 'invalid' end;
end;
$$;

-- Links a device to an account after sign-in and moves any credits the device
-- bought while anonymous onto the account. Returns the account balance.
create or replace function public.link_player_to_account(p_player_id uuid, p_account_id uuid)
returns integer
language plpgsql
set search_path = ''
as $$
declare
  v_local   integer;
  v_balance integer;
begin
  update public.players p
     set account_id = p_account_id, local_credits = 0, last_active_at = now()
    from (select id, local_credits from public.players where id = p_player_id for update) old
   where p.id = old.id
  returning old.local_credits into v_local;

  if not found then
    raise exception 'player_not_found';
  end if;

  update public.accounts set credits = credits + coalesce(v_local, 0)
   where id = p_account_id
  returning credits into v_balance;

  if not found then
    raise exception 'account_not_found';
  end if;

  if coalesce(v_local, 0) > 0 then
    insert into public.credit_transactions (account_id, player_id, amount, type, description)
    values (p_account_id, p_player_id, v_local, 'merge', 'Credits carried over at sign-in');
  end if;

  return v_balance;
end;
$$;

-- Saves a game's state for an account (one row per account and game) and
-- returns the time it was saved. Raises 'game_not_found' or 'account_not_found'.
create or replace function public.save_progress(p_account_id uuid, p_game_slug text, p_data jsonb)
returns timestamptz
language plpgsql
set search_path = ''
as $$
declare
  v_game uuid;
  v_at   timestamptz;
begin
  select id into v_game from public.games where slug = p_game_slug;
  if v_game is null then
    raise exception 'game_not_found';
  end if;

  begin
    insert into public.game_progress (account_id, game_id, progress_data)
    values (p_account_id, v_game, coalesce(p_data, '{}'))
    on conflict (account_id, game_id) where account_id is not null
    do update set progress_data = excluded.progress_data
    returning updated_at into v_at;
  exception when foreign_key_violation then
    raise exception 'account_not_found';
  end;

  return v_at;
end;
$$;

-- Deletes sign-in codes older than a day. Optional: schedule it with pg_cron.
create or replace function public.cleanup_otp_codes()
returns integer
language sql
set search_path = ''
as $$
  with gone as (
    delete from public.otp_codes where created_at < now() - interval '1 day' returning 1
  )
  select count(*)::integer from gone;
$$;

-- ============================================================
-- Lock down: row-level security with no policies, and no grants for browser roles
-- ============================================================

alter table public.games               enable row level security;
alter table public.accounts            enable row level security;
alter table public.players             enable row level security;
alter table public.otp_codes           enable row level security;
alter table public.credit_transactions enable row level security;
alter table public.game_progress       enable row level security;
alter table public.used_order_ids      enable row level security;
alter table public.game_sessions       enable row level security;
alter table public.leaderboards        enable row level security;

revoke all on all tables    in schema public from anon, authenticated;
revoke all on all sequences in schema public from anon, authenticated;
revoke execute on all functions in schema public from public, anon, authenticated;

grant all on all tables in schema public to service_role;
grant execute on all functions in schema public to service_role;

-- Tables and functions created later also start locked.
alter default privileges in schema public revoke all on tables from anon, authenticated;
alter default privileges in schema public revoke all on sequences from anon, authenticated;
alter default privileges in schema public revoke execute on functions from public, anon, authenticated;

-- ============================================================
-- Seed data
-- ============================================================

insert into public.games (slug, name, description) values
  ('mixmo',  'Mixmo',  'Combine elements to discover new ones'),
  ('quizmo', 'Quizmo', 'Endless survival quiz: answer until you run out of lives')
on conflict (slug) do nothing;

commit;
