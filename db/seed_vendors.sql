-- =====================================================================
-- seed_vendors.sql : Top 30 seed vendors + best-known source pages
-- Run AFTER schema.sql. Safe to re-run (uses ON CONFLICT DO NOTHING).
--
-- Every source row is inserted with is_active = false on purpose.
-- Day 1 routine per vendor (2 minutes): open the URL, confirm it is the real
-- subprocessor table, then run:
--   update public.vendor_sources set is_active = true where id = '<id>';
-- Rows marked FOUND IN SEARCH appeared in live search results on 2026-12-01.
-- Still open each page once to confirm it is the real table before enabling it.
-- Rows marked UNVERIFIED are from memory and may have moved. 12 vendors have no
-- source row yet: search "<vendor> subprocessors", then insert the URL yourself.
-- =====================================================================

insert into public.vendors (slug, name, category, website, seed_rank) values
  ('aws',          'Amazon Web Services',          'cloud',         'https://aws.amazon.com',        1),
  ('google-cloud', 'Google Cloud and Workspace',   'cloud',         'https://cloud.google.com',      2),
  ('microsoft',    'Microsoft Azure and 365',      'cloud',         'https://www.microsoft.com',     3),
  ('cloudflare',   'Cloudflare',                   'cloud',         'https://www.cloudflare.com',    4),
  ('stripe',       'Stripe',                       'payments',      'https://stripe.com',            5),
  ('salesforce',   'Salesforce',                   'crm',           'https://www.salesforce.com',    6),
  ('hubspot',      'HubSpot',                      'crm',           'https://www.hubspot.com',       7),
  ('slack',        'Slack',                        'collaboration', 'https://slack.com',             8),
  ('zoom',         'Zoom',                         'collaboration', 'https://zoom.us',               9),
  ('datadog',      'Datadog',                      'analytics',     'https://www.datadoghq.com',    10),
  ('openai',       'OpenAI',                       'ai',            'https://openai.com',           11),
  ('anthropic',    'Anthropic',                    'ai',            'https://www.anthropic.com',    12),
  ('twilio',       'Twilio (incl. SendGrid)',      'comms',         'https://www.twilio.com',       13),
  ('atlassian',    'Atlassian',                    'dev_tools',     'https://www.atlassian.com',    14),
  ('github',       'GitHub',                       'dev_tools',     'https://github.com',           15),
  ('okta',         'Okta (incl. Auth0)',           'identity',      'https://www.okta.com',         16),
  ('zendesk',      'Zendesk',                      'support',       'https://www.zendesk.com',      17),
  ('intercom',     'Intercom',                     'support',       'https://www.intercom.com',     18),
  ('snowflake',    'Snowflake',                    'data',          'https://www.snowflake.com',    19),
  ('mongodb',      'MongoDB',                      'data',          'https://www.mongodb.com',      20),
  ('segment',      'Segment',                      'analytics',     'https://segment.com',          21),
  ('mixpanel',     'Mixpanel',                     'analytics',     'https://mixpanel.com',         22),
  ('amplitude',    'Amplitude',                    'analytics',     'https://amplitude.com',        23),
  ('sentry',       'Sentry',                       'analytics',     'https://sentry.io',            24),
  ('pagerduty',    'PagerDuty',                    'dev_tools',     'https://www.pagerduty.com',    25),
  ('gitlab',       'GitLab',                       'dev_tools',     'https://about.gitlab.com',     26),
  ('databricks',   'Databricks',                   'data',          'https://www.databricks.com',   27),
  ('paypal',       'PayPal (incl. Braintree)',     'payments',      'https://www.paypal.com',       28),
  ('adyen',        'Adyen',                        'payments',      'https://www.adyen.com',        29),
  ('notion',       'Notion',                       'collaboration', 'https://www.notion.com',       30)
on conflict (slug) do nothing;

insert into public.vendor_sources (vendor_id, kind, url, fetch_method, is_gated, notes)
select v.id, s.kind, s.url, s.fetch_method, s.is_gated, s.notes
from (values
  -- ---------------- FOUND IN SEARCH 2026-12-01 ----------------
  ('openai',     'subprocessors', 'https://openai.com/en-US/policies/sub-processor-list/', 'playwright', false,
   'FOUND IN SEARCH 2026-12-01. Page carries a notification signup form. Plain HTTP may be blocked: try http first, fall back to Playwright.'),
  ('stripe',     'subprocessors', 'https://stripe.com/legal/service-providers', 'http', false,
   'FOUND IN SEARCH 2026-12-01. Dated change summary on the page plus an email signup. Use this canonical URL, not the locale variants.'),
  ('cloudflare', 'subprocessors', 'https://www.cloudflare.com/gdpr/subprocessors/cloudflare-services', 'http', false,
   'FOUND IN SEARCH 2026-12-01. Page advertises an RSS feed for changes: add a kind=rss source once you copy the feed URL.'),
  ('salesforce', 'subprocessors', 'https://www.salesforce.com/en-us/wp-content/uploads/sites/4/documents/legal/misc/salesforce-infrastructure-and-subprocessors.pdf', 'pdf', false,
   'FOUND IN SEARCH 2026-12-01. Large multi-page PDF: extract with pdftotext and diff. Change notifications are for customers with an active subscription.'),
  ('microsoft',  'subprocessors', 'https://www.microsoft.com/trust-center/privacy/data-access', 'manual', true,
   'FOUND IN SEARCH 2026-12-01 (public explainer page only). The real list lives in the Service Trust Portal behind a Microsoft login: review manually and watch Message Center posts.'),
  ('slack',      'subprocessors', 'https://slack.com/slack-subprocessors', 'http', false,
   'FOUND IN SEARCH 2026-12-01. Slack also keeps dated archive pages at slack.com/policy-archives/subprocessors/YYYY-MM-DD, so you can diff old vs new without the Wayback Machine.'),

  -- ---------------- UNVERIFIED (from memory) ----------------
  ('aws',        'subprocessors', 'https://aws.amazon.com/compliance/sub-processors/', 'http', false,
   'UNVERIFIED: confirm the path before enabling.'),
  ('google-cloud','subprocessors','https://cloud.google.com/terms/subprocessors', 'http', false,
   'UNVERIFIED: confirm. Google Workspace has its own list: add it as a second source.'),
  ('github',     'subprocessors', 'https://docs.github.com/en/site-policy/privacy-policies/github-subprocessors', 'http', false,
   'UNVERIFIED: confirm the path before enabling.'),
  ('atlassian',  'subprocessors', 'https://www.atlassian.com/legal/sub-processors', 'http', false,
   'UNVERIFIED: confirm the path before enabling.'),
  ('gitlab',     'subprocessors', 'https://about.gitlab.com/privacy/subprocessors/', 'http', false,
   'UNVERIFIED: confirm the path before enabling.'),
  ('hubspot',    'subprocessors', 'https://legal.hubspot.com/sub-processors', 'http', false,
   'UNVERIFIED: confirm the path before enabling.'),
  ('zoom',       'subprocessors', 'https://explore.zoom.us/en/sub-processors/', 'http', false,
   'UNVERIFIED: confirm the path before enabling.'),
  ('datadog',    'subprocessors', 'https://www.datadoghq.com/legal/subprocessors/', 'http', false,
   'UNVERIFIED: confirm the path before enabling.'),
  ('anthropic',  'trust_center',  'https://trust.anthropic.com/', 'playwright', false,
   'UNVERIFIED: trust centers are usually JS-rendered, so Playwright. Confirm the subprocessor tab URL.'),
  ('twilio',     'subprocessors', 'https://www.twilio.com/en-us/legal/sub-processors', 'http', false,
   'UNVERIFIED: confirm the path before enabling.'),
  ('zendesk',    'subprocessors', 'https://www.zendesk.com/company/agreements-and-terms/subprocessors/', 'http', false,
   'UNVERIFIED: confirm the path before enabling.'),
  ('intercom',   'subprocessors', 'https://www.intercom.com/legal/sub-processors', 'http', false,
   'UNVERIFIED: confirm the path before enabling.')
) as s(slug, kind, url, fetch_method, is_gated, notes)
join public.vendors v on v.slug = s.slug
on conflict (vendor_id, url) do nothing;
