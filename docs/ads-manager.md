# Ads Manager compared with the API

What the Ads Manager web app shows, and how it maps to the API and to this server.
Checked by hand on 2026-12-22 in one account outside the US (USD, clicks campaigns).
Ads Manager is in beta: limits and screens may differ in other accounts and change over time.

## Easy to miss

| What | Ads Manager | API | This server |
|---|---|---|---|
| Ad title length | counter up to 32 | accepts 3-50 | warns above 32 |
| Ad description length | counter up to 54 | accepts up to 100 | warns above 54 |
| Conversion events on a clicks campaign | "Conversion event" field, several allowed | `conversion_event_setting_ids`, optional | supported; warns when none is attached |
| Click bid | "Target cost per click", described as an average | a click `max_bid` came back as `target_cpc` | warns that single clicks can cost more |
| Daily budget | not tested | refused below 25 USD in this account | warns below 25 USD |
| Creative enhancement, account | Settings > General | `creative_optimization_opt_in`, read-only | visible in `get_account` |
| Creative enhancement, campaign | switch at the bottom of the campaign form | not returned and not documented | check it in Ads Manager |

**Creative enhancement** lets OpenAI write personalised and translated titles and descriptions.
Ads Manager says they may be shown without your review. In the account we checked it was on at
account level and off in a campaign created through the API. Check both before a launch if the
wording matters, for example in regulated industries.

## Forms

- **Campaign:** name, objective (locked after creation), conversion events, included and excluded
  locations, platforms, tracking parameters, included and excluded audiences, budget (its type is
  locked after creation), start and end dates, agent chats, creative enhancement.
- **Ad group:** name, bid strategy (Autobid or target cost per click), context hints, tracking
  parameters. Context hints help matching; they are not exact targeting rules.
- **Ad:** name, title, description, link, tracking parameters, format.

There is no language targeting in any of these forms. Tracking parameters exist on all three
levels; an empty field on the ad does not mean the campaign has none. Supported macros:
`{campaign_id}`, `{ad_group_id}`, `{ad_id}`, `{ad_account_id}`, `{oppref}`.

## Sections

| Section | What is there | In this server |
|---|---|---|
| Overview | tasks, spend, impressions, clicks, CPC | `get_insights` |
| Campaigns | campaigns, ad groups, ads, serving status, bulk upload | list, get, create, update, `set_status` |
| Conversions | events, data sources, event stream, diagnostics | planned; some data through `api_get` |
| Product feeds | feeds and upload history | planned |
| Tools > Change history | who changed what; API changes show the user "API" | `get_audit_logs` |
| Tools > Audiences | lists built from emails and phone numbers, raw or hashed | planned |
| Business agent | agent builder; not available yet for this account | none |
| Billing | balance, payment threshold, payment methods, documents | none, use Ads Manager |
| Settings | names, icon, creative enhancement, API keys, users | `get_account`, `update_brand` |

- "Not serving" lists every reason, so a paused ad also shows its paused campaign and ad group.
- Country, currency and time zone cannot be changed after the account is created.
- Changing the brand or legal name pauses active ads until the review is done.
- Conversion columns use a 30-day click and 1-day view window by default; 7 and 14 days for clicks
  and 0 days for views can be chosen.
- Reports use the account time zone; billing uses UTC.

## Before a launch

1. Read the top-level `warnings` of every dry run.
2. Check that conversion events, locations and tracking parameters are on the campaign.
3. Check both creative enhancement switches in Ads Manager.
4. Check that every ad is approved (`get_ad_review`). Changing an ad's text sends it to review again.
5. Check `serving_issues` in `list_ads` as well: an approved ad can still be blocked. In our case
   `policy_country_targeting_blocked` appeared on approved insurance ads once they were active.
   Compare your category and country with OpenAI's
   [eligibility table](https://help.openai.com/en/articles/20001534-troubleshooting-onboarding-and-policy-issues-in-ads-manager)
   before you build a campaign.
6. Open the campaign, one ad group and one ad in Ads Manager and compare them with your plan.

Not checked: the campaign creation wizard, bulk upload, the audience upload form, billing
activity and documents, and connected apps.
