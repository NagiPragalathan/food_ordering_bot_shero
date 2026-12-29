Written for: the team that runs this server and the engineers who change it.

# Sweet & Snacks USA: SMO US's flow with its own menu

Sweet & Snacks USA (S&S USA, `tenants.SSUS`) is a fourth business on this
server (owner, 29 Dec 2026). It runs **SMO US's ordering bot exactly**: the
same WhatsApp steps, order page, cart, kitchens, delivery a day ahead, Stripe
payment, Uber delivery, nudges, loyalty, offers and admin pages. It has
**its own menu, kitchens, orders and customers**.

|  | SMO US | S&S USA |
|---|---|---|
| Admin pages | `/admin/` | `https://smo.shero.us/ssus/admin/` (no tab on SMO US's dashboard yet: below) |
| Admin sign-in | SMO US's login | **the same login and session** (no second sign-in) |
| Database | `data/shero.db` | `data/shero_ssus.db` (its own) |
| Menu and kitchens | its own | **its own, empty at first**: the team adds them on its Menu and Kitchens pages |
| WhatsApp number | SMO US's | **the same number**: SMO US's welcome menu hands it the chats that pick it |
| Payments, delivery | Stripe, Uber | **SMO US's Stripe and Uber accounts**, unless `SSUS_` variables name its own |
| WhatsApp templates | SMO US's | SMO US's (their buttons are passed on: below) |
| Order numbers | `SHO-261229-K4T9P` | `SSU-261229-K4T9P` |
| Delivery | a day ahead (US Eastern) | the same |
| Zoho | Shero US's | none until its Settings page connects one |
| SFT, Party Orders, shero.us website feed, All orders | yes | **no**: those are SMO US's alone |

Every SMO US page is there with the same name, except **All orders** (SMO US's
WhatsApp, website and party orders together). Its Dashboard is SMO US's
without the "whole US business" block, which reads the shero.us website's
orders.

## No tab on SMO US's dashboard, for now

The owner asked (29 Dec 2026) not to show an S&S USA tab on smo.shero.us's
dashboard yet. Open it at `https://smo.shero.us/ssus/admin/`, with the same
sign-in. On its own pages its tab shows, picked, beside SMO US's. To put the
tab on SMO US's dashboard too, set `SSUS_SHOW_TAB=true` and restart.

## Two steps go straight to its menu

Two of SMO US's steps lead to the shero.us website, which does not sell sweets
and snacks:

- **"Veg or Non-veg?"** before the menu (Non-veg goes to the website).
- **Order Now** (the website) and Continue on WhatsApp after sign-up.

S&S USA skips both and goes straight to its own menu (by default its menu
link, `ORDER_MODE=web`, as SMO US). To turn either back on, set
`SSUS_ASK_VEG_FIRST=true` or `SSUS_STRAIGHT_TO_MENU=false`.

The welcome text ("Welcome to Shero Home Food!") is SMO US's, as S&S India's
is SMO India's.

## How a customer gets to it

S&S USA answers no WhatsApp message by itself: it shares SMO US's number, and
only SMO US's webhook hears it. SMO US hands chats over, as SMO India does for
S&S India (`docs/sns-india.md`):

1. On **SMO US → Bot replies → Welcome menu**, a button's destination can be
   **S&S USA (its own bot)** (`tenant:ssus`; offered only while S&S USA is set
   up). Point the "Sweet & Snacks" button there. Today it goes to Gallabox.
2. A customer who taps it, or types its words, is handed over as a fresh
   start: S&S USA's bot greets them and goes on exactly as SMO US's would,
   with S&S USA's menu, kitchens and order page.
3. Every later message goes to S&S USA for 24 hours, until a trigger or
   another menu pick brings the customer back to SMO US.

S&S USA's **Bot replies** page decides whom it answers. It starts in test
mode with an empty list, so it answers nobody. Only listed numbers are handed
over; anyone else who taps the button keeps what it gave before. The button
can therefore point to S&S USA while it is still being tested.

## Shared accounts and links

- **Stripe.** One account, one webhook address (SMO US's). When SMO US's
  webhook finds no order of its own, it looks in S&S USA's database (only when
  S&S USA uses the same Stripe account). Code: `webhooks_stripe._for_order`.
- **Uber.** No webhook: the courier tracking job runs for both US businesses.
- **Receipts.** Delivery and read receipts for messages S&S USA sent are found
  in its database, as for S&S India.
- **Template buttons.** SMO US's approved templates have
  `https://smo.shero.us/...` fixed in their buttons (Meta fixes a button's
  address at approval). S&S USA sends the same templates, so its customers'
  buttons open SMO US's pages. Those pages pass S&S USA's on to its own:
  `/pay/SSU-...` goes to `/ssus/pay/SSU-...` (by the order number), `/receipt/...`
  likewise, and `/order/<link>` goes to `/ssus/order/<link>` when the link's
  customer is S&S USA's. Code: `app/services/guest_links.py`.
- **Shero USA's dish switch.** The per-kitchen dish API works for it too, at
  `/ssus/ops/kitchens/{code}/menu`.

## Setting it up

1. `.env` on the server (see `.env.example`, Sweet & Snacks USA section):

       SSUS_ENABLED=true

   Its pages and pay links follow SMO US's under `/ssus`
   (`https://smo.shero.us/ssus`); nothing else is needed.
2. Deploy. The container migrates `data/shero_ssus.db` at start-up
   (`alembic -x tenant=ssus upgrade head`). smo.shero.us already sends every
   path to this app, so Caddy needs no change.
3. On `https://smo.shero.us/ssus/admin/`: add the menu, the kitchens, and the
   test numbers on Bot replies.
4. Test with a listed number. Then, on SMO US's Welcome menu, point the
   Sweet & Snacks button to **S&S USA (its own bot)**, and turn S&S USA's Bot
   replies to everyone.

To switch it off, point the button back to Gallabox (customers stop reaching
it at once), or set `SSUS_ENABLED=false` and restart.

## In the code

- `app/core/tenants.py`: `SSUS`, `channel_of="us"`. `own_site` is False: the
  same site, login cookie, tabs and files as SMO US. S&S India has
  `own_site=True` (india.shero.in).
- `app/core/config.py`: `SsusSettings` on `GuestUsSettings` (SMO US's
  defaults, its own `SSUS_` variables only), `US_HOST_FIELDS`.
- `app/workers/scheduler.py`: SMO US's jobs, plus Uber courier tracking
  (`US_BUSINESSES`). No POS, DST CRM, SFT or Party jobs.
- Tests: `tests/services/test_sns_usa.py`.
