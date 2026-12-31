# Developing Fuse

Fuse is an OpenAI-compatible router (`/v1`) plus a dashboard (chat, coding
agent, admin). Python package: `app/` (entry `app.main:app`). No frontend
build: Jinja templates and plain JS/CSS are served as-is.

## Layout

| Path | What lives there |
| --- | --- |
| `app/` | The server. Large modules keep stable facades (`app/chats.py`, `app/chat_store.py` re-export their owner modules); new code imports the owner. |
| `app/web/` | Dashboard HTTP routes (`auth`, `hosts`, `skills`, `schedules`, `dashboard`, `models`, `chat`, `notifications`, `artifacts`, `sources`, `settings`); `deps.py` holds shared auth/render helpers. No domain SQL here. |
| `app/providers/` | The provider registry: one `ProviderSpec` per provider (`builtin.py`, API-key presets in `presets.py`), access, sign-in flows, catalogs, model choices, credential helpers. Every per-provider list is derived from it. |
| `app/sources/` | Model backends (`Source` classes), one module per provider; `app/sources/__init__.py` lists, routes (`pick`) and caches models. |
| `app/chat_generation/` | Dashboard generation loop pieces (parsing, streaming, resume policy, tool rounds, run inbox). |
| `app/search/` | Fuse-hosted web search: one file per provider under `providers/`. |
| `app/workspace_ops/` | Workspace tool families used by `app/workspace.py`. |
| `app/bundled_skills/` | Skills shipped with Fuse, one folder per skill (`SKILL.md` plus its files). |
| `agent/` | `fuse-agent` connector: C binary for Linux (`src/`, `make`) and the Go connector for Windows and macOS (`windows/`; the `_windows.go` and `_darwin.go` files are each system's own, the rest is shared). |
| `templates/`, `static/` | Pages and assets. Chat UI: runtime in `static/chat.js` + `static/chat/`; each theme (`console`, `tail`, `desktop`) owns all /chat markup and styles in `static/themes/<t>/` + `templates/themes/<t>/`. Vendored code: `static/vendor/`, `static/dict/`. Wallpaper scenes: `static/backdrops/` (`docs/wallpapers.md`). |
| `scripts/` | Operational scripts (database backup, schema dump/init, tool-failure review, usage rollup rebuild) and the test runners (`test.sh`, `test_sandbox.sh`). |
| `scripts/qa/` | Dev-only QA harness, never released: the QA browser (`shot.mjs`), harness evals (`evals.py`, `tool_choice.py`), run_code usage counts (`run_code_usage.py`) and the QA login's seeded chats (`dev_qa_account.py`). |
| `scripts/sql/` | `schema.sql` (the schema every start brings the database to, `scripts/upgrade_db.py`), `upgrades.py` (the changes adding cannot make: steps and cleanups) and dated migrations production's updater still applies. |
| `tests/` | `tests/core` (pytest, one folder per area), `tests/js` (Node unit suites, `*.test.cjs`); see `tests/README.md`. The UI has no automated tests: it is checked with screenshots. |
| `docs/` | This guide, `wallpapers.md` (custom backdrops), `themes/` (Tail and Desktop view specs) and `screenshots/` (README images). |
| `fuse-desktop/` | Electron wrapper around the site (no app logic). One build for every server: it asks for the server on first launch (Change server on the sign-in page) and updates from GitHub Releases. A new `package.json` version on `main` makes `.github/workflows/desktop.yml` build and publish release `vX.Y.Z`. `npm run dist` builds locally; `FUSE_URL` (or `site.json` `url`) opens a server first, `FUSE_APP_ID` (repository variable in CI) must stay the released app id. It renders on the GPU on every platform; Use hardware acceleration (Appearance, or right-click an empty spot; restart) turns that off in `<userData>/rendering.json`, as do repeated GPU process crashes, and `FUSE_DISABLE_GPU=1` or `--disable-gpu` for one launch. |

## Configuration

`app/config.py` lists every setting with its default. It reads `config.env`
(settings), then `.env` (secrets, which win), then the process environment.
Templates: `config.env.example` and `.env.example`. Keep secrets out of
`config.env`. `start.sh` owns the uvicorn flags; the systemd unit and the
Docker entrypoint both run it.

## Model sources

Every provider is a `ProviderSpec` in `app/providers/` (`spec.py` documents
each field). Source types, labels, pool kinds, claim order, efforts, access,
catalog schedules, admin and Sources panes, probes and display names all come
from the specs; `tests/core/providers/test_registry.py` checks the specs are
complete and pins routing with a golden table.

- Access: `providers.access.Access(user_id)` asks each provider's
  `spec.access` once per request; pass it (or `user_id=`) to `pick`,
  `models_union` and `models_by_source`. Pools decide which donated
  accounts a request may use in `pool_policy.filter_credentials`; a healthy
  session pin always wins over load balancing.
- Model ids: pools keep their own names (`grok-*`, `gpt-*`, `devin/…`,
  `claude/…`); OpenRouter `openrouter/{author}/{slug}`; API-key providers
  `<prefix>/<model>` (a soft claim: without access the id routes as before).
- Catalogs (`app/providers/catalogs.py`): one shared list per source, saved in
  `provider_catalogs` and refreshed by the refresh loop only when due
  (`spec.catalog_ttl`, at most four times a day for every provider
  (`spec.CATALOG_TTL`), two fetches at a time, backoff on failure, ETag for
  API-key providers). `spec.catalog_state` sources (llama, Ollama, pools)
  learn per-model facts while listing and are fetched at every boot; context
  windows are also saved in the row's detail (`context_meter.store_windows`),
  so an expiry, a failed fetch or a restart never drops one to a default;
  `spec.user_catalog` lists per user (per-key presets, Ollama personal keys).
- Usage cost (`app/pricing.py`): every billing provider is priced, OpenRouter
  included (its reported cost wins). `registry.billing` says whether a
  provider's usage is a subscription (API-equivalent value), paid per token or
  free; /usage can hide the paid part. The price job imports each new copy of
  the OpenRouter catalog once and auto-prices models that served unpriced usage.
  RouterPlus uses the daily public `models.json` for primary token rates and
  non-token price cards. Only its per-key `/v1/models` grants visibility.
  A reported charge takes priority over the catalog estimate.
- The Plans page (`/plans`, `app/plan_usage/`) estimates what **one
  subscription** delivers, not the Usage page's per-user totals. Compare
  combines measurements by provider and tier, not by price. Published limits
  in `sub_plans` (`/admin/pricing#plans`) give ratios, not measured capacity.
  Choose one model for a like-for-like comparison: the default **Observed
  mix** can differ between plans. Account details, models, model-specific
  meters and prices paid are for owners and admins only. Compare and History
  request `/plans.json?view=compare` for tiers, catalog and visible account
  summaries with batched change logs. Accounts loads the full `/plans.json`
  (including the usage ledger and totals) on demand or on a direct link.
- **Tiers and periods** (`catalog.py`): match an exact provider tier, then a
  unique alias. A shared alias needs an owner choice. ChatGPT `prolite`,
  `pro`, `promax` map to Pro 100, 200, 500 per Codex's own display names.
  Claude's rate tier
  distinguishes Max 5x from 20x; Antigravity's tier id distinguishes the two
  Google AI Ultra plans. Claude rechecks its profile on an early restart;
  Antigravity rechecks its tier after 6 h or when usage falls. Missing detail
  need not mean a downgrade. OpenCode Go and MiMo default to Go and Lite;
  NanoGPT's `subscription` maps to Pro. Confirm unnamed upgrades and premium
  seats under Edit plan.
  A detected change opens a `credential_plans` period. A finer name for
  the same plan keeps the period and owner settings. **Plan changed on**
  splits the current period at UTC midnight (pick a plan and a later date,
  no later than today), even for a same-tier price change. Blank date corrects
  the current period. Each split starts new cycles; previous periods keep
  their tier and price. History can correct just one credential/period price:
  zero means complimentary, NULL unknown. Accounts uses the owner's USD price
  over 1, 3, 6 or 12 months, falling back to list price, not proof of payment.
- **Meters** (`capture.py`, `windows.py`): `accounts.update_extra` records
  fresh `billing` or `plan_usage` windows in `quota_readings`. A profile alone
  can update the tier, not replace a meter. Unchanged idle reads normally
  wait an hour. Two consecutive valid omissions retire a limit; a changed
  explicit cap starts a new series immediately. Neither gives reset credit.
  A returning meter starts fresh. `views._meter_epochs` caches the latest
  gauge, starts and breaks by database pool, credential, retained reading
  count and both ends (ids and dates). Ordinary appends replay the prior
  complete gauge and new rows; pruning, backfills or a partial prior gauge
  require a fresh scan.
  Gauges go stale on missing data, after two hours or at reset.
  Trust reported spans and billing dates over labels. A weekly-only
  ChatGPT Pro read has no 5h limit to fill in. Unknown
  Z.AI durations, Grok on-demand spend and Lyber's combined plan, banked and
  prepaid balance aren't evidence of subscription capacity. Lyber keeps
  account traffic for audit, not as known included value.
- **RouterPlus Pass**: OAuth PKCE returns an inference key, not refreshable
  subscription tokens. The owner chooses Pass, Pass Plus or Pass Max because
  `/v1/usage` reports prepaid balance, not the Pass tier or quota. For keys
  marked as using a Pass, count zero-debit `deepseek/deepseek-v4.1-flash-1214`
  requests at the published Pass rates, not the changing marketplace price.
  Unmarked keys, other models and paid overflow stay outside Plans. An unmarked
  BYOK route can also return zero: choose pay as you go for those keys.
  Only usage observed by Fuse is counted, not a live organization-wide meter.
- **Cycles** (`cycles.py`): a fixed window can start at 0% at reset minus
  span only if watched then, in the same period. Include the opening second.
  Ignore idle zeroes with no deadline or one that follows the clock. Repeated
  drift in use, not a “rolling” label, calls for measuring at most one span
  from a cold start (≤1%). A drop of >2 percentage points or back to zero
  splits a cycle; smaller dips and recoveries don't create usage. For a fixed
  window, an early drop returns the difference; a fresh full window starting
  between reads before the old deadline returns the previous usage. Allow
  120 s of reset jitter. Count a grant seen idle only once (`reset_pct`).
- **Evidence** (`metering.py`): join `usage_events` by credential, meter and
  time. Each `quota_cycles` estimate needs ≥5 clean percentage points, priced
  usage and tokens. Ignore unexplained idle rises (flag ≥2 points), unpriced
  stretches and those with >5% missing or incomplete requests. A meter stops
  at 99.5%; exclude the clipped stretch too, except a single fully observed
  request from zero. Another meter may still move as a request finishes.
  For confidence only, a busy interval between idle readings can settle
  after another quiet poll on the same UTC day if invocation counts match
  complete, priced requests and there are no gaps or resets. It still
  cannot establish a capacity change. `accounted_missing` tracks incomplete
  requests tied to quantified uncertain movement. Check the remaining
  counts against discarded requests, and outside use against excluded quota,
  before clipping a cycle to dates. Excluded rises reduce coverage once;
  losses that don't reconcile still make the estimate unreliable. Concurrent
  traffic outside Fuse can look like Fuse usage and bias estimates.
  Count uncached input, cache reads, cache writes and output once; reasoning
  is part of output. Use the served model when known (e.g. borrowed ChatGPT
  requests lose Fast). Retries consume quota without extra logical requests.
  `db.record_usage` prices mixed Claude 5-minute/hour cache writes only with
  a valid split and known rates at insertion. Both use the full prompt's
  tier; short writes cost 1.25× input unless manual pricing applies to both.
  Only the combined count survives, so repricing preserves the estimate or
  its unknown status. Cache lifetime is not evidence of subscription billing.
- **Standard vs actual** (`rules.py`, `ledger.py`): for capacity, multiply
  retained API value and tokens by peak rate divided by offer factor
  (`cost_clean`, `tok_*`). A 2x offer halves burn; Z.AI doubles it weekdays
  06:00–10:00 UTC. `cost_total` is gross, unadjusted cycle traffic; overlapping
  cycles are not additive. Actual included usage sums account events at API
  prices, not normalized units or the subscription bill. Exclude known paid
  lanes, positive NanoGPT charges and out-of-plan models at the event's tier.
  Go's reported list cost overrides automatic, not manual pricing. Without
  lane evidence, a persistent full account meter with no progress suggests
  overage; missing follow-up alone doesn't prove it. On NanoGPT, OpenCode Go
  and Lyber, mark a measured part `mixed` only if it includes work without a
  subscription billing label. Older parts without the flag remain ambiguous.
  Check account totals separately: they can include work outside those parts.
- **Offers** (`/admin/pricing#offers`): give only documented factors.
  `rules.gain` checks the credential, then each request's UTC time, tier,
  meter and model (exact id or `family:` prefix; bare Claude families work).
  Start inclusive, end exclusive. Overnight hours belong to the starting
  weekday; off-peak inverts the whole weekly schedule. Take the best ordinary
  factor, then multiply by each stackable offer. Custom offers live in
  `plan_offers`; `schema_meta` holds scope and built-in switches. Global off
  wins over account overrides.
  Claude holiday 2x runs from 2026-12-21 19:00 to 2027-01-04 00:00 UTC on
  included 5h, 7d and named weekly model meters. The latest Claude reading
  strictly before 2026-12-21 18:00 UTC determines the account type. `rules.gain`
  saves it in `schema_meta` across pruning. Neither credential creation
  nor a dated plan proves eligibility. Personal and Team evidence don't
  transfer; Free can establish personal history but gets no boost. Enterprise
  or missing evidence needs confirmation. If unresolved eligibility could
  change the rate, the returned callable's `uncertain` check excludes the
  entire stretch from capacity and bonuses, not actual usage. A numeric 1
  alone doesn't prove standard burn. Z.AI's GLM-5.3-Flash
  2x uses UTC+8 dates (2026-11-24 through 2026-12-24 inclusive). Plan tests
  disable offers and peak hours by default (`tests/core/plans/conftest.py`).
- **Observed vs achievable** (`estimates.py`): extrapolate a full window as
  `100 × sum(standard value or tokens) / sum(clean points)`. This is a rate,
  not a promise that one model may use 100%. `model_values` omits traces
  below 2% of spend. It fits varying mixes by weighted least squares; nearly
  proportional mixes or relative standard error above 20% require isolated
  observations instead.
  For a monthly projection, hold each group's longest fixed meter's spend mix
  constant. A group needs a measured fixed week or longer; scale by 30.44
  days using quota-weighted spans. The tightest applicable limit sets both
  value and tokens. Add independent groups (Antigravity Gemini and Claude/GPT),
  never duplicate limits or model meters. Short, rolling and matching model
  limits can constrain the result but cannot establish a monthly budget.
  Fable is outside Claude Pro, Team and Enterprise. On Max, Ultra and Team
  Premium its variants share half the weekly **quota**, not half the dollars.
  Don't halve a separate Fable meter again. Inseparable mixes can leave only
  a limited estimate. Long-prompt share (≥272k input) describes workload,
  not an assumed quota discount.
- **Confidence** grades evidence, not probability. Below two samples or 20
  points is low. High requires ≥4 samples, ≥150 points and a highest rate
  at most 1.25× the lowest; otherwise medium. Compare and current-format
  History also require ≥20 requests over ≥3 days for high confidence.
  On a single weekly or longer cycle, distinct same-day observations of ≥5
  points each can support medium confidence before the next reset. Keep the
  whole-cycle rate. Days, matched quota and the uncertain fraction of that
  match stay private (admins for tiers, owners for their own account).
  Less than 80% matched movement or a >2× spread forces low. Above 20%
  uncertain, a directly measured window can still reach medium if otherwise
  well sampled and independently confirmed: removing partly uncertain parts
  leaves ≥3 days of ≥5-point samples, ≥20 requests and ≥20 points, with both
  dollars and tokens per window within 1.25× of the full estimate. Never use
  this check for fitted models. Unknown coverage still forces low.
  For each group grade the tightest monthly limit and any weaker estimate
  that could bind. Stress the pooled rate down to the lowest observed rate
  and by observed versus certain movement (at least 2× for low, 1.25× for
  medium). An unusually high sample is not a downside. If ≥95% of spend
  overlaps, also check the lower of the direct and fitted rates, discounted
  by overlap and stressed at least 2×. This cross-check cannot override
  the amount, a family/model cap, unknown coverage or ambiguous billing.
  Expect meters on contributing accounts only; known model-specific limits
  apply only to workloads that include those models. Each model gets its
  own monthly grade. Report binding windows without naming private meters.
  The lowest token estimate
  needs two clean cycles of ≥20 points without unexplained or unmetered
  usage; it isn't a floor. `≈` flags uncertain or historical estimates, not
  subscription list prices. Without a current fixed week or longer, a prior
  range of the same length (`measured_through`) stays separate from current
  short limits, account totals and History.
- **Dates and returns** (`views.py`, `app/web/plans.py`): 7/30/90/180 whole
  UTC dates include today; History also accepts 0 (all). Account and report
  dates are inclusive `YYYY-MM-DD` (default 14 days; endpoints at most 400
  days apart), stored as `[start, next midnight after end)`. Clip overlapping
  cycles by dated `parts`, not by prorating. Flat-meter costs carry forward
  only to a matched rise. Date the whole stretch (cost, tokens, offer and
  movement) on its last event day; a midnight crossing adds uncertain weight.
  Exclude a part if its `from_day` precedes the selection. Actuals and offer
  eligibility still use request times. Account audit keeps full counters.
  Range usage includes older periods and disabled accounts; current monthly
  totals omit disabled accounts. Compare today's price and allowance only
  to the current period's pace. Normally scale by elapsed time capped at the
  selected range, with a one-day minimum. For an upgrade or other period
  change after the range began, use actual time since the change (minimum
  one second), even on the first day. The first profile read isn't a change.
  Utilization divides monthly pace by projected capacity plus monthly offer
  savings (`cost_offer`) and reset credit at measured capacity. Neither bonus
  adds plan value. Take each bonus's largest clean non-model meter total per
  group. Offer savings count even below the projection threshold; resets
  need a measured fixed window of ≥7 days.
- **History** (`/plans/history.json`): keep meters separate. By account splits
  visible credentials by period on common axes. Mixed observations can inform
  model averages, but model points and trends require ≥95% of a cycle-day's
  spend on that model. For display, accumulate small days to 10 points; keep
  a final ≥5-point sample or merge a smaller tail into the preceding point
  through the tail's date. Gaps aren't zero; open points are provisional.
  Earlier vs Recent splits the calendar span from first to last positive
  movement in half (odd day goes to Recent), before grouping dots. Compare
  only the account, plan period, meter epoch and fixed/rolling combinations
  present in both halves. Deleted accounts can't match. With no shared
  period, return “No shared plan period” and no rates, percent or direction.
  Each half needs a positive cost total and ≥2 matched days with movement.
  Either two days each move ≥5 points or the smaller days together
  move ≥5 points. Include **all** matched movement, even small days: divide
  summed standard dollars or tokens by summed points and scale to 100%.
  Don't average daily rates or plotted dots.
  **No change** means the change rounds to 0%. Every other measured change
  shows an arrow and magnitude in the selected unit, neutral below 15%
  and highlighted at or above 15% in either direction. Neither proves
  a plan change. API value and tokens trigger a divergence warning if they
  move in opposite directions or their changes differ by ≥15 percentage
  points. Other cautions cover changes in coverage or meter lifecycle, open
  points, sparse samples
  (<3 days, <20 points or <5 requests in either half) and limited evidence
  (including >20% uncertain movement). Moving ≥20% of spend between models
  or shifting cache-read token share or long-prompt spend share by ≥15 points
  flags a workload change; details require visibility into both samples.
  Repricing can move history too. The ±15% band around the average is a
  guide, not a confidence interval or alert trigger.
- **Capacity changes** (`changes.py`) are a separate private log on Plans,
  not push notifications or proof of provider policy. Each disjoint sample
  needs ≥15 points and five complete priced requests on the same account,
  current plan period and meter. Compare ≥5 baseline samples spanning ≥1 day
  with ≥5 spanning ≥2 days (≥3 over ≥1 day for Fuse-only). Require comparable
  model and token mix, unit price, request size and peak share, no gaps over
  three days and evidence within two days. Both median dollars and tokens per
  100% must shift ≥15% in the same direction, with each band within 8% of
  its median and ≥10% separation. Mixed-billing providers above are excluded.
  The detector can look back 12 days on an incremental build. `schema_meta`
  (`plan-change:`) keeps dated entries across rebuilds; a new baseline starts
  at the shift.
- **Refresh and audit**: `cycles.build_due` processes new readings, expired
  windows and per-account rebuilds queued by finer tier detection. Completed
  repricing (including price removal), deleted user traffic and changed rule
  digests trigger rebuilding retained evidence. Tier corrections and dated
  splits remeasure the account. Pending repricing defers affected accounts;
  failed or deferred refreshes retry. Readings last 180 days; cycles survive
  pruning (including the straddling cycle) and credential removal unlinks them.
  `provider_reports` compares all account traffic, including paid usage,
  with manual figures or API reports (`fetch.py`: Z.AI hours in UTC+8,
  NanoGPT usage). The job covers the last seven closed UTC days for enabled
  accounts; on-demand reports can be provisional. `scripts/qa/plans_seed.py`
  supplies synthetic accounts on dev.
- Model on/off (`app/providers/model_prefs.py`): per user and provider,
  group defaults (`spec.model_groups`) plus per-model overrides in
  `user_model_prefs`; every listing and `pick` apply them.
- Sign-in (`app/providers/logins.py`, `auth_flows.py`): pending sign-ins live
  in `provider_logins` (encrypted, 15 minutes); `/sources/p/{pid}/…` reaches
  each provider's handlers and one revoke route removes accounts
  (`spec.revoke_upstream` ends the grant upstream where the provider has a call).
- Probes never run completions on pooled subscriptions: they check quota
  and/or catalog only.
- Permission auto-approve (`app/jev.py`) asks the local permission judge
  (/admin/sources#judge, a small model on this network: two yes/no questions,
  dangerous and exposes secrets, read from the answer token's logprobs) once
  its admin Test passed, for every user; nothing it judges leaves the network.
  Without it, only users with their own OpenRouter key get Auto, through
  OpenRouter's decisions API (TypeSafe Jev). It fails closed. A risky
  verdict raises the user's card, which only the user may answer and which
  says the judge rated it risky; an unattended run (or a run_code in the
  background) is refused instead. The local
  judge asks both questions at once and stops at the first P at its ceiling
  (judge setting `ceiling`, default 0.70, Jev's 0.40); a P within 0.05 of it gets a
  second judgement and the mean decides. At most `slots` judgements run at
  once (default 4); waiting for one, a retry after a timeout or HTTP error
  and that second judgement share a 3 s queue budget, then the user's card
  decides. Identical concurrent calls share one judgement, and definite
  verdicts are reused for 2 minutes. Every verdict goes to `judge_verdicts`
  (kept 30 days) with the user's later card answer (`jev.note_answer`);
  `scripts/qa/judge_eval.py` scores the prompts on the gate corpus with a
  ceiling sweep, and its `--log` lists logged denials to mine.
- The permission gate (`permissions.review`) runs a command silently when
  every path it names is inside the roots and nothing restricted matches.
  Restricted (Auto: the judge, else the card; never user-only): globs that can
  leave the cwd's visible names (`.*`, `../*`, `/x/*`, braces; `src/*.py` is
  fine), `$`-expansion (not `$?`, nor `'$x'` unless a shell gets it),
  recursive `rm`, destruction without a path (`git reset --hard`, forced
  pushes, DROP in a database CLI, `kubectl delete`, ...), changes to services,
  firewall, users and cron, credential printers (`env`, `gh auth token`, ...),
  writes to git hooks, `.git/config` and CI files, network sends (any curl
  body or POST, a push to a URL; requests to localhost stay silent), and
  running a file this chat wrote (the judge gets its text as `action.script`).
  Patterns also see the command with its `\n` escapes made real, and the judge
  gets every reason in `action.reasons`. Inside a run_code (`Gate.scope`, the
  chat's persistent REPL via `code_mode.taint_scope`, or the job for a one-shot
  run), an allowed secret read taints that REPL until its kernel restarts: its
  later network commands, `fetch_url` and `web_search` ask (`review_egress`). Both memories
  are in-process and bounded; a restart forgets them.
- User endpoints (`app/endpoints.py`, `app/sources/custom_endpoint.py`): one
  `sources` row of type `endpoint` per server a user adds, ids
  `ep/<slug>/<model>`, routed in `sources._pick`. `spec.rows` (read through
  `Access.row_allowed`) keeps listing and routing to the rows a user may use:
  their own, and approved ones shared with them that they turned on
  (`endpoint_access`). The owner gets the newest settings, everyone else the
  approved ones. Every request goes through `app/sources/endpoint_net.py`:
  public https only, the address checked where it connects (DNS rebinding),
  no redirects, bounded bodies. A request from anyone but the owner is
  stripped to `pool_policy.BORROWED_FIELDS` minus identifiers. Off unless
  `USER_ENDPOINTS_ENABLED`.
- Text to speech (`app/tts.py`, /admin/sources#tts) and the judge are
  `app/site_services.py` rows like speech to text; both stay off until a Test
  passes with the saved settings, and a save clears that.

### Adding a provider

**An API-key provider** is one `KeyedPreset` in `app/providers/presets.py`:
`id`, `label`, `base_url` (or `regions`), `protocol` (`openai_chat` or
`anthropic_messages`), `auth` (`bearer` or `x-api-key`, extra `headers`),
`prefix` (default the id with hyphens), `catalog` (path or URL; it also
validates a pasted key unless `validate` is set), `hide` (non-chat ids),
`efforts` (regex to levels; none: no effort is sent), `methods` (key types),
`strip` (fields never sent), `per_key` (keys list account-specific models),
`group`, `vendor` (sits on that provider's Sources pane) and `key_url`.
Users then add personal keys on Sources; admins enable it and add site keys
on /admin/sources. A logo is `static/logos/<id>.svg` (else the Fuse icon).
Its usage is priced by a built-in row (`DEFAULT_<ID>_PRICING` in
`app/pricing.py`, its own list prices) or a reported cost; a model without
one is auto-priced from the closest row (the same provider's first). Tests: run
`scripts/test.sh providers`; add a wire test in
`tests/core/providers/test_keyed.py` only for a new protocol, header or field
rule.

**A subscription or OAuth provider** is a Source module in `app/sources/` plus
its spec in `app/providers/builtin.py` (`_pool(...)` for a shared pool).
Use `app/providers/creds.py` for credential helpers, `auth_flows` for token
checks and device-code answers, `logins` for the pending sign-in, and set
`revoke_upstream` only if the provider documents a revoke call. Set
`catalog_state` if `models()` learns windows or capabilities. Its Sources
panel is `templates/sources/_pool_<id>.html` (`panel=True`), its sign-in
routes go in `app/web/source_routes/<id>.py` (mounted in `app/web/sources.py`,
which adds `/sources/p/<id>/…`). Tests: sign-in, refresh and routing in
`tests/core/subscriptions/`; the registry test lists what a spec must set.

## Web conventions

- Starlette needs `templates.TemplateResponse(request, name, context)`.
- Static URLs are content-versioned by `app/static_assets.py`: templates use
  `{{ asset('file.js') }}` and imports are plain relative URLs. Never add
  `?v=` by hand.
- Open pages reload themselves after a deploy changes the UI (`buildWatch`
  in `static/app.js`, build id from `static_assets.build_id()`): unprompted,
  once the page is hidden, just brought back, or idle. Never over unsaved
  work: a page that keeps such work outside a form declares it with
  `data-no-reload` on content shown once, `window.fuseUnsaved()` for state
  in JS, `data-reload-safe` around a field the page saves itself.
- A reload must come back to what was on screen. Chat saves its view on
  `pagehide` and restores it on a reload of the same address
  (`static/chat/boot.js`); view state added later belongs in that snapshot,
  the URL, or storage.
- Browser floor: Chrome/Edge 120, Safari 17.2, Firefox 121. The themes use
  CSS nesting, `:has()`, `color-mix()`, `dvh` and container units with no
  fallback, so an older engine draws /chat largely unstyled. The floor is
  derived from those features; the QA browser is Chromium only.
  `field-sizing: content` is an enhancement (Firefox ignores it).
- `static/app.css` is an ordered import list; keep its order (cascade).
  Design tokens live in `static/styles/tokens/root.css`.
- /chat is drawn only by its theme. The runtime (`static/chat.js`,
  `static/chat/**`) owns behaviour and data, finds elements by `data-*`
  hooks, and asks the theme for markup (`static/themes/<t>/index.js` returns
  one surface for every theme). `chat.html` includes
  `templates/themes/<t>/_chat.html`. Shared chat stylesheets are gated off
  /chat with `:where(html:not(.is-chat-root))` (they still style settings
  and other pages); each theme's copy lives in `themes/<t>/styles/base/`.
  Palettes and the backdrop scene are shared in `chat-design-shared.css`,
  which `chat-design.css` (settings pages) and each theme's `design.css`
  (/chat) import; /chat does not load `chat-design.css` itself. A chunk that
  only styles something opened on a click (a sheet, picker or dialog) goes
  in the theme's `styles/deferred.css`, which /chat loads without blocking
  first paint, after `design.css` in the cascade. Move one there only when a
  computed-style diff against dev shows no change. Each theme
  saves its own palette, backdrop and strength (`chat-appearance.js`,
  `fuse.chat.views.v1`, first filled from the old global keys) and its font.
  A new theme is its two folders plus a `registry.js` entry: its
  `static/themes/<t>/theme.json` (id, order, label, description, default
  font, wallpaper and scheme) is the one list the `fuse_chat_view` cookie
  check (`app/chat_themes.py`), the Appearance › Layout buttons,
  `chat-appearance.js` and `registry.js` read. The themes are `console` (default), `tail`
  (a modern console: tick lines, an output pane, a status bar) and `desktop`
  (a native coding-app window: top bar, sidebar, inspector).
- `/theme` (every theme) opens a strip of wallpaper cards above the
  composer: `static/chat/composer/wallpapers.js` owns the data, keys
  (arrows, Enter, Esc) and the choice; each theme draws the strip with
  `wallpaperPickerHtml` and keeps the `data-wallpaper-*` hooks. Desktop
  also opens it from Sidebar › Customize.

## Voice calls

A call is a private conversation beside a chat, never a turn in it.

- `app/web/call.py` is the socket (`/chat/call`), `app/call_session.py` the call:
  it finds utterances, transcribes them, speaks replies and drops them when talked
  over. `static/chat/voice-session.js` is the browser's end, `static/chat/voice.js`
  the controls. `fuse-mobile/` runs the same protocol natively; the page then only
  draws the controls. Change the messages in all three.
- `app/call_context.py` is all the companion sees of the chat: masked, bounded and
  read only. `app/call_brain.py` asks the chat's model for the reply, in a request
  of its own. It never restores secret stand-ins, since its text is spoken.
- Coughs, "um", stray letters and the like never reach the model (`is_noise`); it
  only drops what is clearly nothing, and a "yes" after a question counts.
- The controls sit in the Call button's own place (`templates/themes/_voice.html`),
  so a call moves nothing. The live meter opens the voice menu
  (`static/chat/voice-menu.js`); captions float over the transcript.
- A user's voice is `users.voice`, for calls and Read aloud (`tts.voice_for`). The list
  is the speech server's `/v1/audio/voices`; a voice it no longer has falls back to
  the site's.
- `{type: "level", value}` (0 to 1) drives the bars. It is made on the device, from
  the microphone or, in the browser, the voice being played.
- Anything that needs work goes to the agent without asking first. When the agent
  is done the call says the result (`watch`, `respond(report=True)`).
- An instruction counts only if the model's `tell_agent` call quotes the caller's
  own words. `app/call_delivery.py` then puts it in the chat's queue or
  steers the run the call saw, never a later one. One delivery id, one message.
- Calls need `CALL_ENABLED` and both speech servers (/admin/sources) on private
  addresses. Audio, transcripts and call memory are never stored or logged.
- See it without a speech server: `shot.mjs --fake call`.

## run_code (code mode)

Coding agents get `run_code`: JavaScript whose tool calls are real tool
calls, in a REPL. `app/code_mode.py` keeps one kernel per chat (per agent: a
subagent shares its parent's thread, so its run id is part of the key): an
`app/code_worker.py` process (a `mini-racer` V8 isolate, jitless, empty
environment, CPU/data/file/fd limits, no new processes, no_new_privs, no
network, uid 65534) whose context outlives its runs. A markdown fence around
the whole code (```js … ```) is dropped first. Each run's code is
parsed with the vendored acorn (`app/vendor/acorn.js`) and rewritten in
place (`__fuse_transform`): top-level `const`/`let`/`var`, functions and
classes become globals of the context, so the chat's next run sees them, and
a last expression statement is the run's value (`return` still works);
promises in the first two levels of a returned object or array are awaited. Code acorn cannot parse goes to
V8 as written (its syntax error, or a run without those forms). At most
`KERNELS` (one per 128 MiB of container RAM, 1 to 128; about 40 MiB each; new workers are refused under memory pressure) live on the server and `KERNELS_PER_USER` (16)
are kept per account. Only a kernel idle for `EVICT_IDLE_S` (5 minutes) is ever
evicted (its account's own when it is at its share, else the server's longest
idle): a shorter pause is an agent between its steps, and parallel subagents
each keep one (with a share of 4, production saw 106 restarts in 17 hours). A
run past its account's share with none to evict gets a kernel of its own that
ends with it, and says its names are not kept; past the server's limit it
waits `SLOT_WAIT_S` (else `busy`). One idle for `IDLE_S` ends; a subagent's
ends when its run does (`chat_runs` calls `code_mode.release_agent`); a run
that will not stop (an endless loop past its deadline or a stop) ends with its
kernel; kernels the server's own stop ends are not logged as failures.
Whenever a chat's kernel ended, its next run starts with a `[Fuse: this
chat's REPL restarted (…)]` line that names the top-level names it held:
after each run the worker lists the run's declared names the context holds,
each with what it holds (`__fuse_held`), and the kernel keeps the newest
`HELD_MAX` (200). A main agent's names are also stored in `code_repl_names`
(replaced as they change, removed when the chat's next kernel starts), so a
kernel that ended with the server is announced too ("the server restarted").
A compaction's handoff (live and `/compact`) ends with a note
(`context_compact.state_note`): the skills that were loaded, by name only, for
the agent to load again when still needed, its work still running, and the names
its kernel holds (`code_mode.held_line`), which the summary may not mention. Each restart counts as a `kernel_restart` note whose sig says what
ended the kernel (`idle`, `evicted`, `server_restart`, `memory`, …). A run without a chat (`kernel=None`) gets a
kernel of its own. Each helper call comes back over the pipe and
`tool_runner.run_tools` runs it as a child
`ToolJob` of the same round (`parent` set, same `call_id`), so the permission
gate, confinement and rows apply as to a direct call (the step gate below
does not: inside a snippet changes are gated by `code_mode` itself). Only the
parent's text reaches the model (`tool_jobs._call_result`); child traces carry
`parent` and sit under their run_code row (the running row carries the code);
a run's reads past the first 40 draw no row, and the failure log records the
calls a snippet made with phase `code`. The deadline stops while a permission
prompt waits. The worker's `HELPERS` cover every coding tool except `run_code`
itself; `read_result` is worker-local. The turn's `session["code_helpers"]` is
built from its eligible schemas before direct calls are filtered, so restricted
roles, disabled features and unattended turns do not gain permissions. Web
results carry an untrusted-web line. Interactive chats can use the read-only
`find_chat`, `search_chats` and `read_chat` (see [chat history](assistant.md)).
`load_skill({names: ["debug", "verify"]})` loads up to eight skills in one
call. Use `name` for a single skill or supporting file. Successful loads leave
private `_fuse_loaded_skills` labels on the tool result for compaction; these
are not sent to the model. Spawning takes one object: `prompt`
(up to 100,000 characters) with `description` to start or `task_id` to continue.
The 400,000-character JSON argument cap applies separately to the snippet and
each call. Other helpers take an argument object or a string (the path,
pattern, command, query, url or id) and an
optional options object, merged as `sh` merges them; and on top of them `$`
(a tagged template that quotes each `${}` value for the host's shell, bash or
PowerShell from `code_mode.shells`, or escapes it for where it lands in bash
(quotes, `$'…'`, `$(…)`, a heredoc's body) and refuses a place where the shell
could run it, such as a heredoc's delimiter or a body with a `$(…)` before it;
only `$.raw(s)` is spliced as written), `sh`, `edit`, `replaceLines`, `write`,
`file`, `preview`, `sleep` and `log`. `grep` treats its pattern as a regex unless `literal: true`
is set. `read_file` with a line limit follows transport pages until EOF or the requested count.
`replaceLines(path, start, end, text)` reads
the file and sends an exact `search_replace` of those lines, widened with
neighbouring lines until it is unique (a file that changed fails, never takes
the text in the wrong place), so the old text is never written out. An edit whose old and new text are identical is skipped, not refused,
and errors keep the edit numbers of the model's own list. When the code throws
after calls finished, their results stay in the REPL global `lastCalls` (up to
`LAST_CALLS_CHARS` of serialized replies) until a later run succeeds. Both
`lastCalls` and the fallback shown when a snippet returns nothing and logs
nothing keep completion order and mark entries omitted for size. `$` and `sh` treat exit 1 from grep, rg,
diff or test as no match, not a failure. `sh(…)` takes `$`'s chained options (`.nothrow()`, `.cwd()`, `.timeout()`,
`.host()`, `.env()`, `.lines()`, `.json()`) and still resolves to the output text: it starts one tick later, so
they land first (models wrote `sh(…).nothrow()`). `$` also has `.background()`. `nothrow` travels with the call
(never to the tool): a command sent with it does not stop the changes sent beside it when it exits non-zero
(`_Run.nothrow`; probes in a `Promise.all` used to stop each other). Code that ends in one
`const r = …;` and logged nothing returns `r`. A background command
(`background: true`) is allowed and answers `running` with its id.
run_terminal_command's result also takes `exitCode` (left out of its JSON), as
`$`'s takes `exit_code`; the descriptions name one spelling each. The value
comes back as text: a string as it is; a plain object holding
multi-line text as `key: <JSON>` lines and a `--- key ---` block per such
text; anything else as JSON (Error, Map, Set and BigInt get a readable form,
in `console.log` too). A top-level string gets `VALUE_CHARS` (150,000), so
joining several notes into one string need not cut the middle. A plain object
holding multi-line text shares that budget across keys, each capped at
`PART_CHARS` (50,000). Arrays and other JSON results keep the 50,000-character
limit for the whole result. Longer results keep the head and tail with a marker
for the missing range; `read_result` can retrieve the full text as before.
The timeout is in milliseconds, at most 600,000; values under 1,000 are seconds, as
`run_terminal_command` and `monitor` read them.
A run still going at its deadline, or started with
`background: true`, moves to the background (`code_mode._detach`) once the
worker said V8 took its code (`parsed`, waited for up to `PARSE_S`), so code
that does not parse fails in the call that sent it, not later as a failed
job; a run started there sends its calls to the background from the first. The calls
already made in the round finish there unless the snippet settles first; later ones run through
`tool_runner.code_background` without rows and with an unattended permission
gate (a call that would ask is refused; subagent calls are refused), and a
command job of kind `code` carries the result (cut to `BACKGROUND_CHARS`, the
whole kept for `read_result`), delivered like a background command's;
`get_command_output` and `kill_command` take its id. A run moved there at its
deadline holds back the step's later host changes, as a command moved to the
background does. Inside a snippet, changes on one host run in order,
and one the code sent while an earlier one still had no reply does not run
when that earlier one failed (`Not run: …`, as for direct calls in a step); a
call sent after the code saw the earlier result always runs. A result over
`tool_jobs.CODE_RESULT_CHARS` (the value, its console output and notes)
reaches the model cut, with an id; `code_mode.keep` holds the whole
text in memory for 30 minutes, per user and chat, and a later
run reads the rest with `read_result(id, {offset, limit})`. Outside Code only,
`code_mode.read_direct` still accepts the unadvertised standalone call.
The worker sandboxes
itself with its own empty network namespace and uid 65534, which needs a server
running as root (and, in a container, CAP_SYS_ADMIN). When it cannot, it runs
nothing: run_code is off until a restart (not listed, the prompt without code
mode, calls answered kind `unavailable`). A server that is not root, as in the
Docker image, never offers it; a root server starts one worker at boot to find
out (`code_mode.probe`), and a first call that finds out later turns it off too. `CODE_MODE=false`, or a missing `mini-racer`, turns it off.
A chat picks its code mode from the composer's code button (Desktop: the chip
beside the permission mode), kept in the chat's tools as web search keeps
`web_search` (`chat_tools.code_setting`): Code only (`code_only`; `run_code`
plus direct file edits where allowed; no mode key follows the account default), Code + tools
(`code_mixed`: run_code beside the direct tools, with the hybrid Code mode
section `_CODE_MODE`, which steers most steps to run_code) and Tools only
(`code_none`: no run_code, the prompt without code mode). Each is a prompt and
tool set that already existed; the prompt names the one in effect
(`chat_prompts._tool_mode`). The main agent's turn takes the setting it was
sent with; a subagent takes the chat's own when it starts
(`chat_tools.with_code_setting`), so a change made while the parent works
reaches the subagents it starts after; a resumed leg keeps its tools. Tests run
with `CODE_ONLY_MODELS` empty (tests/conftest.py); code-only tests opt in.

Code-only agents (`code_mode.code_only`, after Claude Code's Code Mode): for the
models matching `CODE_ONLY_MODELS` (a regex on the model id; every model by
default) and the agents in `CODE_ONLY_AGENTS` (main, general-purpose, explore
and plan by default), `code_mode.CODE_ONLY_DIRECT` is the allowlist at both
schema selection and execution: `run_code`, `write_file` and `search_replace`.
Read-only agents get just `run_code`. The two file tools also work inside
snippets; long literal edits and new files go direct to avoid two layers of
escaping. For large artifacts, write the file once and pass its path to a
`create_artifact` or `update_artifact` helper. Other tools, including discovery,
job control, proposals, memory and subagents, are helpers only. `search_tools`
returns details inside a snippet, not new direct tools. The model gets
role-specific helper documentation (`code_mode.schema_for`), not a second
set of direct schemas. A direct attempt gets the run_code form instead of
executing. Wrap and run_code tips are off. A model that refuses tools gets
no automatic web search. A Code only turn stays code-only
when run_code cannot run (busy, a dead or unstarted runner, no sandbox): the
error tells it to call run_code again or stop and tell the user
(`code_mode._instead`), never to use direct tools. Both forms of the
section state what a step costs (`_CODE_COST`: a round trip; batch known independent
reads, await dependent operations in sequence) and what to return, name once and keep in the REPL
(`_CODE_KEEP`), and end in a two-step example (`_CODE_EXAMPLE`, then `_CODE_EXAMPLE_NEXT` or, for an agent that
may not write, `_CODE_EXAMPLE_NEXT_READ`): small models copy the example nearly token for token, so it names a
path and a helper once, keeps what it read, and reuses them in a second snippet that does the next work. Its
names differ from the eval's seeds. The code-only form leaves to the description what that already says (what
comes back, preview, a picture's read), puts the edit-with-its-check rule in a bullet of its own (inside another
bullet the dev model sent every edit alone) and takes `_BATCH_ONLY` for its direct calls. A result lists the
top-level names its run left in the chat's REPL (`[Fuse: kept for later snippets: …]`, `_run_notes`, the newest
`KEPT_SHOWN`): without it the dev model declared a path or a helper again in 8 of 9 follow-up snippets, with it
in 1 of 10 (`reuse-names`, 2026-12-05); the prompt change alone moved nothing there. Facts (how to write the code, a value's limits, that names
stay, the timeout) are run_code's description's and strategy the section's,
each said once. With code mode the session paragraph's several-hosts line
(`chat_prompts._several_hosts`, apart from `session_frame`, which the runtime
compares with a frozen prompt) says that in code it is one call per host.
`scripts/qa/tool_choice.py --code-only` measures that form: its seeded histories then make their reads and
commands in run_code, a snippet's canned result is built from the helpers its code names (`_canned_code`), and
the cases `long-paths`, `reuse-names`, `stale-name` and `shell-vars` grade what a snippet names once, reuses
and quotes; the summary gives the share of snippets that parse. Invalid snippets and calls without a
description fail grading. Mixed-mode tips are not seeded in code-only cases. `literal-search` executes the
snippet in the worker against a fake grep, with no host calls.

A result's value is plain text unless the run also logged: then the value comes
in `<result>` and the console in `<console>` (the views draw them as text). An
object's part cut for length names its key and points at the variable holding
it. Notes come before the calls line: calls the permission gate refused (with
their reason), calls that failed while nothing awaited them (each helper's
promise is a `Tracked` one whose `then`, which `await`, `Promise.all` and
`.catch` reach, marks it handled; the code's own promises are not tracked), helper names a run's code declared at its top level (they stay in
that run), and a promise the code turned into text. The trace carries `calls`,
`failed_calls`, `refused_calls`, `code_chars`, `lane` (foreground or background)
and `outcome`, which `run_code_usage.py` reads. Beside the row `code_mode._counted` notes how the run used the
REPL: `calls_1`, `calls_2_4` or `calls_5p`; `reuse` (the code read a name an earlier run left: the worker lists
the names the code reads without binding them, `used`, and the kernel holds the rest); `long_literal` (a folder
of 20+ characters written out three times); `ref_plain` and `ref_template` (an undefined name that was taken
for held, or was a shell `${x}` in a backtick string); `no_value` only when nothing came back (not a run that
logged or whose call results were shown). `tool_stats.snippet_outcome` pairs batch size and reuse with
`ok`/`error` on final traces only, marks JS syntax, reference and type errors separately, and counts
missing `file().exists()` probes as normal negative results rather than tool errors. An error's hint (`_user_lines`) gets the code and the names the REPL
holds: an undefined name outside a `${}` is answered with those names, a syntax error on a line that opens a
shell command in a quoted string or holds a Python literal with that fix. In an unattended chat a run that
passed no timeout moves to the background after `UNATTENDED_DETACH_S` (30 s).

Calls of one step that change a host (write_file, search_replace,
run_terminal_command, monitor, kill_command, run_code) run in order per host,
and once one fails (status error, a non-zero exit, a foreground command that
moved to the background) the later ones on that host do not run: the step
gate in `tool_runner.worker`. They come back with status error, kind
`not_run` and a text starting `[Fuse] Not run:` that names the first failing
call; they are not logged as tool failures and do not count for the stall
guard. Reads and non-host tools still run. run_code names no host, so a failed
run stops later changes on every host, but only when one of its own
host-changing calls started (a snippet that only read, or a run that never
ran, stops nothing); any earlier failure stops a later run. kill_command keeps
its order but is never held back. A user stop is not a skip (`tool_jobs._interrupted`). So dependent calls
(edit, test, commit) can go in one step. Inside a snippet the same is
`sh(command, options)`: it returns the output and throws unless the command
exits 0, which ends the run with kind `command_failed` (a command that failed,
not broken code: the failure log keeps that kind, and `code_error`, whatever
the output says; `timeout`, `memory` and `cpu` are the code's limits,
`worker` and `busy` Fuse's or the server's); its result shows the output and the calls that finished,
with exit codes. A run cut off mid-way lists its finished commands with their
exit codes too.

When to write a snippet and when to call a tool directly is stated once, in
the Code mode section of the coding prompt (`chat_prompts._code_mode`): a
snippet when the next calls are already known or only part of a result is
wanted, a direct call when a result must be read before the next step, one
step (direct calls or a snippet with `sh`) for calls that only need the one
before to have worked, and a call whose result is not needed (todo_write,
an edit) sent with the next. The Tools rules (`_BATCH`, `_BATCH_CODE`)
state the gate, and `|| true` for a non-zero exit that is no failure. Three
tips in `chat_generation/tool_jobs.py` correct a turn that drifts, on its next
tool result: `wrap_tip` from the first run_code call that only passed one call
through (one call, three lines or fewer, nothing done to its result; one is enough for a model to copy; repeated, `WRAP_TIPS` = 10 times a
turn at most; a wrapped `sh` is still one, without the exit-code claim, which
is made only when the code returned a command's `.output`, and a failed run
leaves the count alone); `ack_tip` from the second step of a turn
that was one call whose result the next did not need (todo_write,
an edit or write that worked, a command that exited 0 with under 120
characters of output; never run_code), capped at `ACK_TIPS` = 2 per turn; and `add_code_tip` after three steps in a row that were each
one file call or one shell command that only reads (`code_mode.shell_reads`:
grep, sed, cat and the like, no write), the count starting over after each
tip, `CODE_TIPS` = 5 a turn; a step of several calls or a run_code of several
ends the row. A step gets one tip at most (`add_step_tip`): the wrap tip, then the
acknowledgement tip, then the run_code tip, which waits for a later step when
it loses. Apart from them, `page_tip` follows the second run_code step in a row
that made no tool call (it only looked at more of data an earlier run kept: a
round trip each), then each one after, `PAGE_TIPS` = 5 a turn; it never meets
another tip. Calls the gate held back count for none of them. All are orders that
name one action; advice and two-way choices changed little when measured.
When the user asks for an eval, measure a change to this wording with the tool-choice eval before and after
(`./venv/bin/python -m scripts.qa.tool_choice`, `--app <worktree>` for a
checkout that is not merged yet): it sends the prompt and schemas to GLM 5.3
Flash (the QA login's Z.AI key; `--model` for another, such as the local one)
and classifies its calls without executing any real tools. Its cases
`chain` (edit, test, commit in the step that edits), `chain-failed` (the step
after the tests failed and the commit was not run) and `ack-streak`/`-tip`
(after lone steps whose result was not needed) cover the gate. What real chats
did is `scripts/qa/run_code_usage.py`: read-only counts per model for a date
window, to compare before and after a release (a second block: mean code size, the share of runs that reuse a
name an earlier run declared, and the share that write a long folder out three times); besides run_code use it counts
the share of steps that carry one call, acknowledgement-only steps, `not_run`
calls and `command_failed` runs.

## Copying files between hosts (copy_file)

`copy_file` (`app/workspace_ops/copy.py`) copies one file, up to 2 GiB
(`COPY_MAX`), from a host to 1-8 hosts. It is streamed through the server's
memory and never written to its disk: the source is read in chunks
(a connector's `read_binary`, 180 KiB per call with `READ_AHEAD` in flight, or
SFTP), and each 512 KiB block goes to every destination before the next one is
read (a connector's `write_binary` op, or SFTP). SFTP and older connectors
answer each block before the next is sent; a connector from 1.16.0
(`CONNECTOR_PIPELINE_VERSION`) has up to `WRITE_AHEAD` (4) unanswered, so a
copy is not held to one block per round trip. That connector runs each chunk on
its own worker and holds one that arrives up to 4 blocks early until those
before it land (30 s at most, then `out of order chunk`). Each destination
writes a `.fuse-copy-<id>.part` file beside its target and renames it into place only
when the size, and on a connector the sha256, matches what was read. A failed,
cancelled or timed-out copy removes its part files; connectors also drop
transfers idle for 300 s or left open when their session ends. One failed
destination does not stop the others; the call then ends in error, so the step
gate holds later changes. Directories are refused: the tool description and
the coding prompt tell the model to archive several or large files first
(`tar czf` / `zip`) and copy the one archive, and over 2 GiB to archive,
split (`split -b 1G`), copy the parts, rebuild them with `cat` and unpack.
A destination `to_path` naming an existing directory keeps the source's file
name: it is probed only after the path was approved, and the file in it is
reviewed again on its own.

Connector endpoints need connector 1.14.0 (`CONNECTOR_COPY_VERSION`). In
Code only, `copy_file` runs inside `run_code` (like every other non-edit tool);
`run_code`'s deadline clock pauses while a copy (or a join or foreground spawn)
is in flight (`code_mode._LONG_WAITS`), so a large copy still runs in the
foreground with live progress up to `COPY_DEADLINE_S` (30 minutes) without
detaching the snippet. It is no
command job. In a step it orders against every host, as `run_code` does
(`tool_runner._ALL_HOSTS`, `code_mode` forces its host to `""`), so an
archive, the copy and the extract can go in one step. Permissions review each
leg (`permissions._as_file_tool`): the source as a read, each destination as a
write. A secret-named source going to another host, or any copy to another host
after a run_code read a secret, always asks, and no copy card stores a grant.

## Secret protection

`app/secret_guard.py` keeps a user's protected values (table `user_secrets`,
encrypted with `APP_SECRET`, one stand-in each from `app/secret_fakes.py`) and
is the only code that swaps them. Nothing is detected in free text: a value
is replaced only after the user accepted it, by exact match. Three doors:

- **Provider:** `api._run_chat` masks every request (also `jev.evaluate`, a
  run_code call's nested results, and the tool-failure log). On by default;
  only `/v1` opts out, so a new caller cannot skip it.
- **Tool:** `workspace._execute` restores whole stand-ins in command text,
  file content, edit strings and grep patterns, before the denylist and the
  permission review. Paths and other tools are never touched. A cut
  stand-in, or a value with shell characters bound for a command, refuses
  the call with the reason.
- **User:** `chat_generation.consume.consume_round` restores reply text as
  it streams (`StreamRestorer`) and before it is stored. Reasoning and the
  arguments of tools that never reach a machine keep their stand-ins.

So Fuse's own records hold real values; stand-ins exist on the wire to a
provider. Both directions are pure functions of the user's registry: there
is no per-chat state. A value that reads like ordinary text (words, or a
number: `secret_fakes.plain`) is swapped only as a whole word; any other
value wherever it stands, also right behind a flag (`-pPASSWORD`).

`app/secret_scan.py` reads a project's env files when a turn starts (a
chat's first turn always lists the folder again) and after a tool round that
may have changed or printed them, and offers what is clearly a secret. The
owner is asked once per value: a known value is never offered again. A new
value under a name the owner protects in that file of that project is
protected at once, unasked, and the chat is told; any other new value is
offered, also under a name declined before (`secret_guard.offer`). For an
offer the turn waits (`secret_guard.wait_for_decision`, the `secrets` run
event, `/chat/threads/{id}/secrets/offer`) until the owner decides; a value
that reads like text is offered unticked, with a warning. A scan slower than
its wait (`secret_scan.ensure_within`) still finishes, and what it finds is
offered before the next request. Subagents and unattended turns (schedules,
automated wakes) never wait: an undecided value leaves in clear there.
`tests/core/secrets/` holds the invariants: with a realistic registry no
file of this repository changes through either door.

### Environment secrets

A protected value with a variable name (`origin='env'`, the name in `label`)
is an environment secret: a way to give a command a credential that is kept
on Fuse and not on the machine. A shell call asks for it by name
(`env: ["HCLOUD_TOKEN"]` on `run_terminal_command` or `monitor`) and
`workspace._execute` puts the value in that one process's environment: a
connector takes it as `env` beside `cmd` (connector 1.10.0 or newer; an
older one is refused, never given the value another way), an SSH host reads
it from the job script's stdin. The command text, the job row, the card and
the transcript hold the name only, and whatever the command prints is masked
by the provider door like any protected value (always, whatever the Protect
switch says).

Its owner allows each use on a permission card (`permissions.review_env`,
`perm_kind` and grant kind `env`): once, for the chat, or for that machine
for good. Bypass skips the card; Jev never answers it. An unattended run
(schedules) gets only what was allowed for good on that machine. Deleting the
secret deletes its grants. The system prompt lists the names; a skill that
needs one names it in its body.

## Stored transcripts

- Large inline images in `chat_runs.provider_messages`/`request` and
  `chat_threads.retained_history` are kept once per thread in `chat_images`
  (`app/chat_images.py`); the stored JSON carries `fuse-image:<sha256>`.
  Writers go through `chat_images.store`/`store_request`; `api._invoke_chat`
  puts the original bytes back before a request reaches a provider. Code that
  hashes or compares provider rows uses the canonical form
  (`chat_images.canonical_row`/`canonical_content`).
- Those rows can be tens of MB: never `SELECT *` from `chat_runs` or
  `chat_threads` on a hot path; name the columns.
- A live run writes its row several times per tool round, and MariaDB
  rewrites a changed `LONGTEXT` whole. Keep small, frequently changing state
  out of columns that hold large data: once a leg's `provider_messages` is
  saved, `save_turn_progress` drops `request.messages` (readers take
  `provider_messages` first; requeues rebuild `request.messages` from it),
  and it sends only the columns that changed. Read `provider_messages` only
  when a check actually needs it.
- `chat_runs.provider_messages` is a virtual column over the invisible
  `provider_base` and `provider_tail`: a save that extends the transcript
  writes only the rows after the base (`chat_checkpoint._provider_changes`).
  Read `provider_messages` as before, but never write it: store a whole
  transcript with `db.set_provider_sql()` (UPDATE) or `db.provider_column()`
  (INSERT), which also work on the legacy single-column layout.
- Active runs store a large reply as one full `message` and an optional
  `message_delta` relative to it. Use `chat_snapshots.message(row)` and
  `COALESCE(message_version,message_digest)` for the current value and key.
  The live request's prompt is in `frozen_prompt`; `chat_snapshots.request(row)`
  restores it. Finalization, requeue and graceful shutdown consolidate both.
- A live run's activity is the small `chat_runs.activity` column, not
  `request.agent.activity`; `chat_views.run_view`/`with_activity` fold it
  back for readers. Checkpoints write only the columns that changed.

## Tests

The tests live on the `dev` branch only: releases on `main` leave out
`tests/`, the test scripts and the connector's tests.

Install the test tooling: `pip install pytest pytest-xdist pytest-timeout`.

- **`scripts/test.sh`** runs the core suite (`tests/core`); `scripts/test.sh
  <area>…` runs areas and `scripts/test.sh changed` the areas your change
  touches. What gets a test and how to write one: `tests/README.md`.
- Core tests run on MariaDB only: a persistent `fuse_fixture_core_*` schema
  with the source schema's structure, emptied before each test
  (`tests/mariadb_fixture.py`), on a test-only MariaDB in RAM
  (`scripts/test_db.sh`), using a dedicated MariaDB account
  (`FUSE_FIXTURE_DB_USER`, default `fuse_fixture`; `FUSE_FIXTURE_DB_PASSWORD`;
  `FUSE_FIXTURE_DB_SOCKET`). The fixture prints the provisioning SQL when the
  account is missing. `tests/conftest.py` refuses connections to real schemas.
  Tests mock httpx: never hit search providers or pooled models.
- **Connector:** `make -C agent test`; Windows and macOS: `make -C agent/windows test`.

## Schema changes

The database follows the code on its own: `start.sh` runs
`scripts/upgrade_db.py` before every start (its docstring has the phases and
the safety rules; `--plan` prints what a start would do and changes nothing).
An empty database gets `schema.sql`; an existing one gets what it lacks.

1. Apply the change to `fuse_dev` and regenerate `scripts/sql/schema.sql` with
   `scripts/dump_schema.sh` (no test notices a stale one; fresh installs would
   get the old tables). A new column has a default or allows NULL: the previous
   release keeps running on the new schema during an update and after a
   rollback.
2. Additions (tables, columns, indexes, unique keys, foreign keys) need nothing
   more: a start adds what `schema.sql` names and the database lacks, online.
3. Anything else is a step appended to `STEPS` in `scripts/sql/upgrades.py`:
   filling a new column from old rows, a generated or invisible column, a type
   change, rows to delete before a unique key or foreign key. `needed()` tests
   the schema as it was before the change (never data); `run()` is
   rerunnable and never drops, renames or narrows what the previous release
   uses. Cover it in `tests/core/schema/test_upgrade_db.py`.
4. When the code stops using a table, column or index, bump `GENERATION` and
   add a `Cleanup` with that generation as `since`: a start drops it once
   the release a rollback would restart is recorded healthy without it.

A change MariaDB cannot make online on a table over 64 MB stops the start
(exit 78) unless `FUSE_ALLOW_BLOCKING_DDL=1`; on the big tables (`chat_*`,
`command_jobs`, `usage_events`) do it in code instead. Supported: MariaDB 10.5
and newer.

## Commands across a restart

A background command or monitor on a connector machine goes on while Fuse
restarts (`app/command_jobs.py`). It runs there under its `command_jobs` id, and
the connector queues its output meanwhile.

- **Shutdown:** `detach()` runs after the chat runs stop and before the hub
  drains. It ends the wait without a cancel or a terminal state and saves the
  output so far (`resume_state` holds what has no column).
- **Boot:** `recover()` runs before the chat runs are recovered, so a Stop
  saved earlier still ends its commands. It supervises each job again and
  never sends the command a second time.
- **Hello:** the connector lists the jobs it holds (`jobs`, from 1.18.0). One
  that is missing, or whose connector stays away for `HOLD_SECONDS`, ends as
  `interrupted`.
- **Events:** a monitor event is saved before it is delivered and leaves
  `resume_state` with its receipt, so a crash neither loses nor repeats it.
- SSH commands, WebSocket monitors, `run_code` and foreground commands end with
  the process.

## Connector releases

The server gates the following extensions on the **live** connector version
(1.19.0 or newer). Older servers omit the flags; older agents still get the
original request and response shapes.

- `read` with `page` returns JSON in `out`: `text`, byte `cursor`, file
  `identity` and `eof`. Pass the cursor and identity together for subsequent
  pages. A changed file fails the read; never concatenate different versions.
- `write` and `replace` with `receipt` return JSON in `out`: `existed` and
  `old_size`, or `count` and a bounded `sample` for the diff. A missing
  receipt is never permission to repeat a mutation.
- `http` with `keep` permits short-lived TLS reuse for bodyless GETs. The
  server still resolves and vets the destination and parses the response.
  Only a complete, unambiguous HTTP/1.1 response with a known length can
  return a socket to the same session, hostname, pinned address and proxy.

From **1.20.0**, `replaceLines` sends `expected_sha256` on `replace` (and
`write` for an empty file). The connector checks the original bytes under its
mutation lock and checks the opened file's version again before publishing.
Older connectors cannot enforce that guard, so `replaceLines` refuses the
mutation until they update. Ordinary writes and edits do not need the flag.

Bump `agent/VERSION`, then `make -C agent dist` builds every SKU into
`agent/dist`, which Fuse serves: Linux amd64, Linux arm64 (needs
`gcc-aarch64-linux-gnu` and a static aarch64 OpenSSL via `OPENSSL_ARM64`),
Windows and macOS amd64 and arm64 (need Go 1.25+, cross-compiled without cgo;
the arm64 Mac binary carries the ad-hoc signature Go's linker adds). Agents
update when the served version is newer than theirs. The macOS connector
installs as a launchd LaunchAgent (a LaunchDaemon with `sudo`) and updates
itself like the others. A Linux build fails if it needs a glibc newer than `GLIBC_FLOOR` in
`agent/Makefile` (2.34: RHEL 9, Ubuntu 22.04, Debian 12) and keeps the last
good binary.

## Pages outside chat

Tasks, Usage, Plans, Sources, Admin and the rest share one shell
(`templates/base.html`) and one voice. Each theme's `styles/pages.css`
restyles them, so check a change in all three.

- The bar holds the page's title and its actions (`page_actions`). No intro
  line under it.
- One `h2` per section, no label above it. A line under a title states a fact
  or a limit the reader acts on, never what the section is.
- Label, value, state. Anything longer goes where it is needed: a field's
  hint, an empty state, a confirm dialog, a `title`, or a fold.
- Never cut a number, a unit, or a caveat that changes what a number means.
- No middle dots. Facts side by side go in a `.facts` row, whose gap separates
  them; a pair is `a / b`; words in a sentence take a comma.
- An empty state is one sentence and, when there is one, the action.
- A button names its action ("Save rate"), and the notice after it uses the
  same word.
