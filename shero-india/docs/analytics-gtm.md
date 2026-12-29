# Google Tag Manager on the customer pages

Container **GTM-MT6FFJZV** loads on every page a customer opens from WhatsApp,
for all three businesses (Shero US, SMO India, S&S India):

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
- The id comes from the setting `gtm_id` (default `GTM-MT6FFJZV`). Each business can set its own:
  `GTM_ID`, `DST_GTM_ID`, `SNS_GTM_ID`. A blank value turns the tag off for that business.
- Anything that isn't a plain `GTM-XXXX` id is refused and logged (`gtm_id_invalid_not_added`).
  It is never written into the page.

## Tags and events

Page views come through GTM's own triggers. Any other tags (GA4, Meta Pixel, Google Ads)
are set up in the GTM container itself, with no code change.

Tests: `tests/services/test_gtm.py`.
