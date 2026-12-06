-- 0.3.0: cloud save. Run once on each database (dev and prod) that already has schema.sql.
-- schema.sql includes this function, so a new database needs only schema.sql.

begin;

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

revoke execute on function public.save_progress(uuid, text, jsonb) from public, anon, authenticated;
grant execute on function public.save_progress(uuid, text, jsonb) to service_role;

commit;
