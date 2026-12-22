# mcp-openai-ads

**Manage OpenAI Ads (ads in ChatGPT) from Claude Code, Codex or any MCP client — read-only by default, with server-side guardrails on every change.**

An unofficial, self-hosted [MCP](https://modelcontextprotocol.io) server for the
[OpenAI Ads Advertiser API](https://developers.openai.com/ads). It runs locally over stdio, so
your API keys never leave your machine. Several ad accounts (or a partner key) can be used
from one server.

> Not affiliated with or endorsed by OpenAI. Status: **alpha** — the foundation and the first
> tools are done; the full API surface is being added (see [Roadmap](#roadmap)).

## What it does

| Tool | Kind | What it does |
|---|---|---|
| `list_accounts` | read | Configured accounts with current status and review state; for a partner key, the ad accounts it can reach |
| `get_account` | read | Account details and spend limit windows (with readable amounts next to `*_micros`) |
| `list_campaigns`, `list_ad_groups`, `list_ads` | read | Compact lists, drafts included, with budgets, review state and `serving_issues` (why something does not deliver) |
| `get_campaign`, `get_ad_group`, `get_ad` | read | One object in full |
| `get_ad_review` | read | Review decision, appeal and what the landing-page crawler saw |
| `get_insights` | read | Impressions, clicks, spend, CTR, CPC and CPM for a period, by account, campaign, ad group or ad |
| `geo_lookup` | read | Location ids for geo targeting |
| `get_audit_logs` | read | Who changed what in the ad account |
| `api_get` | read | Raw GET for endpoints without their own tool; respects disabled tool groups |
| `create_campaign`, `create_ad_group`, `create_ad` | write | Create objects, always paused |
| `update_campaign`, `update_ad_group`, `update_ad` | write / spend | Change them; a higher budget or bid and a longer schedule count as spend |
| `upload_image`, `preview_ad` | write, read | Upload a creative image; get a preview link of an ad |
| `update_brand` | write | Advertiser names, URL and icon (a new name pauses ads until review) |
| `set_status` | write / spend / destructive | Pause, activate or archive the account, campaigns, ad groups or ads (up to 50 ids per call) |

Safety, enforced by the server rather than by the prompt:

- **Read-only by default.** Write tools are not even registered until you enable them, so the
  model cannot see or call them.
- **Three levels of permission.** `ENABLE_WRITES` (pause, edit), `ENABLE_SPEND` (activate,
  raise budgets or bids), `ENABLE_DESTRUCTIVE` (archive). `READ_ONLY=true` overrides all of them.
- **Preview first.** Every change defaults to `dry_run=true` and returns the exact request and a
  before → after diff. Activation and archiving also need the `plan_id` from that preview:
  single use, valid for 10 minutes, rejected if the arguments or the objects changed meanwhile.
- **Truthful results.** Changes are read back (`verified`). Timeouts, 5xx answers and cancelled
  calls are reported as `applied: "unknown"` rather than as failures, and a batch that spends
  or archives stops at the first uncertain item.
- **Safe retries.** Writes carry an `Idempotency-Key` derived from their arguments, so repeating
  the same call does not create duplicates.
- **Spend caps.** Optional ceilings for daily and lifetime budgets, bids and the size of an
  increase, globally or per account.
- **No leaked keys.** Keys are masked in tool results, errors, logs and tracebacks.
- **Audit log.** Every applied change is appended to `audit.jsonl` (owner-only file).

## Requirements

- [uv](https://docs.astral.sh/uv/) (`brew install uv` on macOS) — it fetches Python 3.11+ itself
- An OpenAI Ads API key: create one in OpenAI Ads Manager. A key belongs to one ad account;
  partners can use one partner key for several accounts.

## Quick start

Everyone should use their own API key; never share a config file that contains yours. To update
later, run the `uvx` command below once with `--refresh`.

Check that the server starts (it waits for an MCP client on stdin; stop it with Ctrl+C):

```bash
OPENAI_ADS_API_KEY=your-ads-api-key \
  uvx --from git+https://github.com/nikolaymokh-dev/mcp-openai-ads mcp-openai-ads
```

### Claude Code

```bash
claude mcp add --scope user openai-ads \
  --env OPENAI_ADS_API_KEY=your-ads-api-key \
  -- uvx --from git+https://github.com/nikolaymokh-dev/mcp-openai-ads mcp-openai-ads
```

Then ask: *"Which OpenAI Ads accounts can you see?"*

### Codex

`~/.codex/config.toml`:

```toml
[mcp_servers.openai-ads]
command = "uvx"
args = ["--from", "git+https://github.com/nikolaymokh-dev/mcp-openai-ads", "mcp-openai-ads"]
env = { OPENAI_ADS_API_KEY = "your-ads-api-key" }
```

### Other clients (Claude Desktop, Cursor, …)

```json
{
  "mcpServers": {
    "openai-ads": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/nikolaymokh-dev/mcp-openai-ads", "mcp-openai-ads"],
      "env": { "OPENAI_ADS_API_KEY": "your-ads-api-key" }
    }
  }
}
```

Desktop apps often don't see `uvx` on `PATH`; use the full path from `which uvx`.

## Enabling changes

Start read-only. When you want the model to change things, add the flags you need:

```bash
claude mcp add --scope user openai-ads \
  --env OPENAI_ADS_API_KEY=your-ads-api-key \
  --env OPENAI_ADS_ENABLE_WRITES=true \
  --env OPENAI_ADS_ENABLE_SPEND=true \
  -- uvx --from git+https://github.com/nikolaymokh-dev/mcp-openai-ads mcp-openai-ads
```

What a change looks like:

1. *"Activate campaigns cmpn_1 and cmpn_2."* → the model calls `set_status(entity="campaign",
   status="active", ids=[...])` and gets a preview: requests, before → after, warnings and a
   `plan_id`.
2. You confirm → the model repeats the call with `dry_run=false` and that `plan_id`.
3. The result shows, per object, `applied`, `verified` and the state after the change.

| Change | Flags needed | `plan_id` needed |
|---|---|---|
| pause | `ENABLE_WRITES` | no |
| create (paused), rename, lower a budget or bid | `ENABLE_WRITES` | no |
| activate, raise a budget or bid, extend a schedule | `ENABLE_WRITES` + `ENABLE_SPEND` | yes |
| archive | `ENABLE_WRITES` + `ENABLE_DESTRUCTIVE` | yes |

## Multiple accounts

One key per ad account, each under its own alias:

```bash
OPENAI_ADS_API_KEY__BRAND_A=key-for-brand-a
OPENAI_ADS_API_KEY__BRAND_B=key-for-brand-b
OPENAI_ADS_DEFAULT_ACCOUNT=brand_a        # optional, used for reads
```

Tools take `account="brand_b"` (or an `adacct_…` id). When several accounts are configured,
changes **require** an explicit `account` — the default is never used for writes.

Partners can use one partner key instead:

```bash
OPENAI_ADS_PARTNER_KEY=your-partner-key
OPENAI_ADS_PARTNER_ACCOUNTS=brand_a:adacct_123,brand_b:adacct_456
```

The partner key selects the account with the `OpenAI-Ad-Account` header. Before using it the
server checks that the API really answers for the requested account and refuses otherwise.

## Configuration

All settings are environment variables. Unknown or misspelled `OPENAI_ADS_*` variables stop the
server at startup, so a typo can't silently remove a cap. Values are never echoed in errors.

| Variable | Default | What it does |
|---|---|---|
| `OPENAI_ADS_API_KEY` | — | Key for a single account (alias `default`) |
| `OPENAI_ADS_API_KEY__<ALIAS>` | — | Key for the account `<alias>` (lowercase letters, digits, `_`) |
| `OPENAI_ADS_PARTNER_KEY` | — | Partner key for several accounts |
| `OPENAI_ADS_PARTNER_ACCOUNTS` | — | `alias:adacct_…` pairs, comma-separated |
| `OPENAI_ADS_DEFAULT_ACCOUNT` | — | Alias used for reads when `account` is omitted |
| `OPENAI_ADS_READ_ONLY` | `false` | `true` hides every tool that can change anything |
| `OPENAI_ADS_ENABLE_WRITES` | `false` | Registers write tools (pause, edit, create paused) |
| `OPENAI_ADS_ENABLE_SPEND` | `false` | Allows activation and budget/bid increases |
| `OPENAI_ADS_ENABLE_DESTRUCTIVE` | `false` | Allows archiving and deletion |
| `OPENAI_ADS_TOOL_GROUPS` | `core,insights` | Tool groups: `core`, `insights`, `conversions`, `audiences`, `feeds`, `leads`, `admin` or `all` |
| `OPENAI_ADS_MAX_DAILY_BUDGET` | — | Daily budget ceiling, in account currency |
| `OPENAI_ADS_MAX_LIFETIME_BUDGET` | — | Lifetime budget ceiling, in account currency |
| `OPENAI_ADS_MAX_BID` | — | Bid ceiling, in account currency: one number for a click, 1000 impressions and a target cost, so set it for the bids you use |
| `OPENAI_ADS_MAX_INCREASE_PCT` | `50` | Largest allowed increase of a budget or bid in one change, % |
| `OPENAI_ADS_<CAP>__<ALIAS>` | — | Per-account override of any cap above, e.g. `OPENAI_ADS_MAX_BID__BRAND_A` |
| `OPENAI_ADS_ALLOW_LOCAL_DIR` | — | Directory from which upload tools may read local files |
| `OPENAI_ADS_STATE_DIR` | `~/.local/state/mcp-openai-ads` | Where `audit.jsonl` and `secrets/` live |
| `OPENAI_ADS_MAX_RPM` | `960` | Client-side request rate limit per key |
| `OPENAI_ADS_TIMEOUT` | `60` | HTTP timeout, seconds |
| `OPENAI_ADS_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` (logs go to stderr) |

Money is always in the account currency: `50` means 50.00 USD; the API's `*_micros` values
are shown next to a readable amount. Going over a cap needs the explicit confirmation
`override="CONFIRM_OVER_CAP"` in the tool call and a `plan_id` from a preview. Automatic bidding
has no bid to cap. For impression billing a bid is per 1000 impressions.

## Security notes

- stdio only: no HTTP listener, nothing to expose.
- Keys stay in your MCP client config / environment and are masked everywhere the server
  writes: tool results, error messages, logs, the audit log.
- Secrets the API returns only once (coming with the conversions and admin tools) go to
  owner-only files in `STATE_DIR/secrets/`; the model only sees the file path and the last
  characters.
- Create tools always create objects paused; activation is a separate, gated step.

## Roadmap

1. ✅ Foundation: config, accounts, HTTP client, guardrails, audit log, `set_status`
2. Campaigns, ad groups, ads, creatives, insights — ✅ (spend limits and vertical insights are still open)
3. Conversions, audiences, feeds, leads, admin
4. Composite tools (e.g. launch a campaign end to end)
5. PyPI and MCP Registry release

How Ads Manager differs from the API, with a pre-launch checklist: [`docs/ads-manager.md`](docs/ads-manager.md).

## Development

```bash
git clone https://github.com/nikolaymokh-dev/mcp-openai-ads
cd mcp-openai-ads
uv sync --extra dev
uv run pytest -q          # offline: network access is blocked in tests
uv run ruff check .
```

Run your local copy in a client with
`uv run --directory /path/to/mcp-openai-ads mcp-openai-ads`.

## License

[MIT](LICENSE)
