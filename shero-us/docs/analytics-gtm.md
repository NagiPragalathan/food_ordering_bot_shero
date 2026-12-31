# Google Tag Manager on the customer pages

Two containers load on every page a customer opens from WhatsApp, for every
business (SMO US, S&S USA, SMO India, S&S India):

| Container | Owner | Sends to |
|-----------|-------|----------|
| **GTM-N6T2SV8Q** "Shero WhatsApp Menu Pages" | Shero's own Tag Manager (digital@shero.in, account "Shero Home Food") | Google Analytics **G-0M43XYRM7D** ("Shero WhatsApp Menu Pages" property, account "SHF Google Analytics") |
| **GTM-MT6FFJZV** | The shero.us website team (Shero has no access to it) | Their GA4 G-WWPCQJNGBL; its triggers are written for shero.us |

Shero's team checks visits and clicks for these pages in **G-0M43XYRM7D**
(analytics.google.com, signed in as digital@shero.in): Reports → Realtime, and
Engagement → Pages and screens / Events. The GA4 tag in GTM-N6T2SV8Q has
"user-provided data" (automatic phone/email/address detection) switched **off**:
these pages show customers' phones and addresses.

| Page | Template |
|------|----------|
| The menu link ("View Menu") | `templates/order/index.html` |
| Update location | `templates/order/location.html` |
| Link expired | `templates/order/expired.html` |
| Party order page and its payment page | `templates/order/party.html`, `party_pay.html` |
| SFT course page | `templates/order/sft.html` |
| Payment received / cancelled / link expired | `api/routes/pay.py` (`_page`) |

The dashboard (`/admin`) never loads it: it is used by staff, so it would skew the numbers.

## How it works

- `app/services/gtm.py` builds Google's two snippets: the `<script>` goes at the top of
  `<head>`, the `<noscript>` iframe right after `<body>`.
- The Jinja globals `gtm_head()` / `gtm_body()` (in `app/templating.py`) put them into the templates.
- The ids come from the setting `gtm_id`: one or more container ids, comma-separated
  (default `GTM-MT6FFJZV,GTM-N6T2SV8Q`). Each business can set its own: `GTM_ID`,
  `DST_GTM_ID`, `SNS_GTM_ID`. A blank value turns the tag off for that business.
- Each container gets its own pair of snippets, all sharing one `dataLayer`.
- Anything that isn't a plain `GTM-XXXX` id is left out and logged (`gtm_id_invalid_not_added`);
  the valid ones are still added. It is never written into the page.

## Tags and events

Page views come through GTM's own triggers. Any other tags (GA4, Meta Pixel, Google Ads)
are set up in the GTM container itself, with no code change.

Tests: `tests/services/test_gtm.py`.
