-- =====================================================================
-- Subprocessor & Vendor Trust-Change Feed : schema.sql
-- Target: Supabase free tier (Postgres 15+). Paste into the SQL Editor, run once.
--
-- Design rules baked in:
--   1. RLS is ON for every table. The public internet gets NO table access.
--      The public widget reads static JSON exported by GitHub Actions, so
--      visitor traffic never touches Supabase (no egress, no pause risk).
--   2. Supabase no longer auto-grants new tables in "public" to the API roles
--      (default since May 30 2026, applied to older projects on Oct 30 2026).
--      The GRANT block at the bottom is therefore REQUIRED, not optional.
--   3. n8n / GitHub Actions use the SECRET key (service_role). Browsers never do.
--   4. Storage stays tiny: only the latest page text per source is kept, plus
--      truncated diffs that you purge after 180 days.
-- =====================================================================

-- ---------- 1. vendors -------------------------------------------------
create table public.vendors (
  id              uuid primary key default gen_random_uuid(),
  slug            text not null unique check (slug ~ '^[a-z0-9][a-z0-9-]*$'),
  name            text not null,
  category        text not null check (category in (
                    'cloud','data','ai','crm','support','payments','analytics',
                    'dev_tools','identity','comms','collaboration')),
  website         text,
  seed_rank       int,                                   -- 1..30 priority from the seed list
  is_active       boolean not null default true,
  subprocessors   jsonb not null default '[]'::jsonb,    -- optional parsed table for the widget: [{"name","purpose","location"}]
  certifications  text[] not null default '{}',          -- e.g. {'SOC 2 Type II','ISO 27001'}
  data_regions    text[] not null default '{}',          -- e.g. {'US','EU','AU'}
  last_change_at  timestamptz,
  created_at      timestamptz not null default now(),
  updated_at      timestamptz not null default now()
);

-- ---------- 2. vendor_sources (one vendor, many pages) -----------------
create table public.vendor_sources (
  id                    uuid primary key default gen_random_uuid(),
  vendor_id             uuid not null references public.vendors(id) on delete cascade,
  kind                  text not null check (kind in
                          ('subprocessors','certifications','data_residency','dpa','trust_center','rss')),
  url                   text not null,
  fetch_method          text not null default 'http'
                          check (fetch_method in ('http','playwright','pdf','rss','manual')),
  css_selector          text,                            -- optional: hash only this node (the table), not the whole page
  is_gated              boolean not null default false,  -- login / NDA / access-request pages: manual review only
  is_active             boolean not null default false,  -- flip to true AFTER you verify the URL by hand
  last_hash             text,
  last_text             text,                            -- latest normalized text only (needed to build the next diff)
  last_checked_at       timestamptz,
  last_changed_at       timestamptz,
  consecutive_failures  int not null default 0,
  notes                 text,
  created_at            timestamptz not null default now(),
  unique (vendor_id, url)
);
create index vendor_sources_due_idx on public.vendor_sources (is_active, last_checked_at);

-- ---------- 3. change_logs (the feed) ----------------------------------
create table public.change_logs (
  id                 bigint generated always as identity primary key,
  vendor_id          uuid not null references public.vendors(id) on delete cascade,
  source_id          uuid references public.vendor_sources(id) on delete set null,
  source_url         text,
  detected_at        timestamptz not null default now(),
  verdict            text not null default 'pending'
                       check (verdict in ('pending','verified','needs_review','noise','rejected')),
  change_type        text check (change_type in (
                       'subprocessor_added','subprocessor_removed','subprocessor_updated',
                       'data_residency','certification','dpa_terms','other')),
  confidence         numeric(3,2) check (confidence between 0 and 1),
  summary            text,                               -- plain English, <= 400 chars
  evidence           text,                               -- short excerpt, <= 300 chars
  entities           text[] not null default '{}',       -- subprocessors / regions / certs affected
  effective_date     date,
  old_hash           text,
  new_hash           text,
  raw_diff           text,                               -- truncated unified diff; purge after 180 days
  llm_model          text,
  reviewed_by_human  boolean not null default false,
  notified_at        timestamptz,                        -- set when the alert fan-out was dispatched
  created_at         timestamptz not null default now(),
  unique (source_id, new_hash)                           -- the same diff can never be logged twice
);
create index change_logs_vendor_idx  on public.change_logs (vendor_id, detected_at desc);
create index change_logs_verdict_idx on public.change_logs (verdict, detected_at desc);

-- ---------- 4. subscribers ---------------------------------------------
create table public.subscribers (
  id                      uuid primary key default gen_random_uuid(),
  auth_user_id            uuid unique references auth.users(id) on delete set null,
  email                   text not null unique,
  full_name               text,
  company                 text,
  role                    text check (role in ('grc_manager','fractional_dpo','security_lead','other')),
  plan                    text not null default 'founding'
                            check (plan in ('founding','solo','team','agency')),
  vendor_limit            int  not null default 15 check (vendor_limit >= 0),
  status                  text not null default 'trial'
                            check (status in ('trial','active','past_due','canceled')),
  trial_ends_at           timestamptz default (now() + interval '14 days'),
  digest_mode             text not null default 'instant'
                            check (digest_mode in ('instant','daily','weekly')),
  -- Only genuine Slack incoming-webhook URLs are accepted. This blocks SSRF:
  -- n8n will POST to this value, so it must never be an arbitrary URL.
  slack_webhook_url       text check (slack_webhook_url is null
                                      or slack_webhook_url like 'https://hooks.slack.com/services/%'),
  unsubscribe_token       uuid not null default gen_random_uuid(),
  paddle_customer_id      text,
  paddle_subscription_id  text,
  created_at              timestamptz not null default now()
);

-- ---------- 5. subscriber_vendors (watchlists) -------------------------
create table public.subscriber_vendors (
  subscriber_id  uuid not null references public.subscribers(id) on delete cascade,
  vendor_id      uuid not null references public.vendors(id)     on delete cascade,
  change_types   text[] not null default
                   '{subprocessor_added,subprocessor_removed,subprocessor_updated,data_residency,certification}',
  channel        text not null default 'both' check (channel in ('email','slack','both')),
  muted          boolean not null default false,
  created_at     timestamptz not null default now(),
  primary key (subscriber_id, vendor_id)
);
create index subscriber_vendors_vendor_idx on public.subscriber_vendors (vendor_id) where not muted;

-- Plan enforcement: a subscriber cannot watch more vendors than their plan allows.
create or replace function public.enforce_vendor_limit() returns trigger
language plpgsql security definer set search_path = ''
as $$
declare
  lim int;
  cur int;
begin
  select vendor_limit into lim from public.subscribers where id = new.subscriber_id;
  select count(*) into cur from public.subscriber_vendors where subscriber_id = new.subscriber_id;
  if cur >= coalesce(lim, 0) then
    raise exception 'vendor limit reached (% of %)', cur, lim using errcode = 'check_violation';
  end if;
  return new;
end
$$;

create trigger trg_vendor_limit
  before insert on public.subscriber_vendors
  for each row execute function public.enforce_vendor_limit();

-- ---------- 6. heartbeat: prevents the 7-day free-tier pause -----------
create table public.heartbeat (
  id         int primary key default 1 check (id = 1),
  last_ping  timestamptz not null default now()
);
insert into public.heartbeat (id) values (1) on conflict do nothing;

-- Callable with the PUBLISHABLE key (low privilege). It only touches one timestamp.
create or replace function public.ping() returns timestamptz
language sql security definer set search_path = ''
as $$
  update public.heartbeat set last_ping = now() where id = 1 returning last_ping;
$$;

-- ---------- 7. RPC used by n8n: classify + upsert ----------------------
-- Works for both paths: a pending row created by GitHub Actions (p_change_log_id set)
-- and an RSS item with no prior row (p_change_log_id null).
create or replace function public.record_classification(
  p_change_log_id bigint,
  p_vendor_slug   text,
  p_source_url    text,
  p_verdict       text,
  p_change_type   text,
  p_confidence    numeric,
  p_summary       text,
  p_evidence      text,
  p_entities      text[],
  p_effective     date,
  p_llm_model     text
) returns jsonb
language plpgsql
set search_path = public
as $$
declare
  v_id     bigint;
  v_vendor uuid;
  v_name   text;
  v_slug   text;
begin
  if p_verdict not in ('verified','needs_review','noise') then
    raise exception 'invalid verdict %', p_verdict;
  end if;

  if p_change_log_id is not null then
    update public.change_logs c set
      verdict        = p_verdict,
      change_type    = p_change_type,
      confidence     = p_confidence,
      summary        = left(p_summary, 400),
      evidence       = left(p_evidence, 300),
      entities       = coalesce(p_entities, '{}'),
      effective_date = p_effective,
      llm_model      = p_llm_model,
      raw_diff       = case when p_verdict = 'noise' then left(c.raw_diff, 500) else c.raw_diff end
    where c.id = p_change_log_id
    returning c.id, c.vendor_id into v_id, v_vendor;
  end if;

  if v_id is null then
    select id into v_vendor from public.vendors where slug = p_vendor_slug;
    if v_vendor is null then
      raise exception 'unknown vendor slug %', p_vendor_slug;
    end if;
    insert into public.change_logs
      (vendor_id, source_url, verdict, change_type, confidence, summary, evidence, entities, effective_date, llm_model)
    values
      (v_vendor, p_source_url, p_verdict, p_change_type, p_confidence, left(p_summary, 400),
       left(p_evidence, 300), coalesce(p_entities, '{}'), p_effective, p_llm_model)
    returning id into v_id;
  end if;

  if p_verdict = 'verified' then
    update public.vendors set last_change_at = now(), updated_at = now() where id = v_vendor;
  end if;

  select name, slug into v_name, v_slug from public.vendors where id = v_vendor;
  return jsonb_build_object('id', v_id, 'vendor_id', v_vendor, 'vendor_name', v_name, 'vendor_slug', v_slug);
end
$$;

-- ---------- 8. RPC used by n8n: who gets this alert --------------------
create or replace function public.get_alert_recipients(p_vendor_slug text, p_change_type text)
returns table (
  subscriber_id      uuid,
  email              text,
  full_name          text,
  slack_webhook_url  text,
  channel            text,
  unsubscribe_token  uuid
)
language sql stable
set search_path = public
as $$
  select s.id, s.email, s.full_name, s.slack_webhook_url, sv.channel, s.unsubscribe_token
  from public.subscriber_vendors sv
  join public.subscribers s on s.id = sv.subscriber_id
  join public.vendors v     on v.id = sv.vendor_id
  where v.slug = p_vendor_slug
    and not sv.muted
    and p_change_type = any (sv.change_types)
    and s.digest_mode = 'instant'
    and (s.status = 'active' or (s.status = 'trial' and s.trial_ends_at > now()));
$$;

-- =====================================================================
-- ROW LEVEL SECURITY
-- =====================================================================
alter table public.vendors             enable row level security;
alter table public.vendor_sources      enable row level security;
alter table public.change_logs         enable row level security;
alter table public.subscribers         enable row level security;
alter table public.subscriber_vendors  enable row level security;
alter table public.heartbeat           enable row level security;

-- No policies for anon: anonymous visitors can read nothing.
-- Policies below only matter if you later add Supabase Auth logins for subscribers.
create policy vendors_read_active on public.vendors
  for select to authenticated using (is_active);

create policy changes_read_verified on public.change_logs
  for select to authenticated using (verdict = 'verified');

create policy subscribers_self_select on public.subscribers
  for select to authenticated using (auth_user_id = (select auth.uid()));

create policy subscribers_self_update on public.subscribers
  for update to authenticated
  using      (auth_user_id = (select auth.uid()))
  with check (auth_user_id = (select auth.uid()));

create policy sub_vendors_self_all on public.subscriber_vendors
  for all to authenticated
  using      (subscriber_id in (select id from public.subscribers where auth_user_id = (select auth.uid())))
  with check (subscriber_id in (select id from public.subscribers where auth_user_id = (select auth.uid())));

-- =====================================================================
-- GRANTS (required on new Supabase projects: nothing is exposed by default)
-- =====================================================================
grant usage on schema public to anon, authenticated, service_role;

-- Server side (n8n, GitHub Actions, you in the dashboard): full access through the secret key.
grant select, insert, update, delete on all tables    in schema public to service_role;
grant usage, select                  on all sequences in schema public to service_role;
alter default privileges in schema public grant select, insert, update, delete on tables    to service_role;
alter default privileges in schema public grant usage, select                  on sequences to service_role;

-- Signed-in subscribers (optional future dashboard). Column-level grants stop them
-- from editing their own plan, status or billing ids, and from reading raw_diff.
grant select on public.vendors to authenticated;
grant select (id, vendor_id, detected_at, change_type, summary, evidence, entities, effective_date, source_url)
  on public.change_logs to authenticated;
grant select on public.subscribers to authenticated;
grant update (full_name, company, slack_webhook_url, digest_mode) on public.subscribers to authenticated;
grant select, insert, update, delete on public.subscriber_vendors to authenticated;

-- Functions: locked to the server key, except the harmless keepalive ping.
revoke execute on all functions in schema public from public, anon, authenticated;
grant  execute on all functions in schema public to service_role;
grant  execute on function public.ping() to anon, authenticated;

-- =====================================================================
-- OPTIONAL: purge old raw diffs weekly (enable the pg_cron extension first)
-- =====================================================================
-- select cron.schedule('purge-raw-diffs', '0 3 * * 0', $cron$
--   update public.change_logs set raw_diff = null
--   where created_at < now() - interval '180 days' and raw_diff is not null
-- $cron$);
