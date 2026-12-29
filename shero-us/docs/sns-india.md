Written for: the team that runs this server and the engineers who change it.

# Sweet & Snacks India: SMO India's flow with its own menu

Sweet & Snacks India (S&S India, `tenants.SNS`) is a third business on this
server. It runs **SMO India's ordering bot exactly** (the same WhatsApp
steps, order page, cart, kitchens, slots, Razorpay payment, riders, nudges,
loyalty, offers and admin pages), with **its own menu, kitchens, orders and
customers**. It replaces the old Sweet & Snacks subscription on
india.shero.in, which stays switched off.

|  | SMO India | S&S India |
|---|---|---|
| Admin pages | `/dst/admin/` | `https://india.shero.in/sns/admin/` only: its tab is on india.shero.in's dashboards, never on smo.shero.us's (owner, 29 Dec 2026) |
| Database | `data/shero_dst.db` | `data/shero_sns.db` (its own) |
| Menu and kitchens | its own | **its own, empty at first**: the team adds them on its Menu and Kitchens pages |
| WhatsApp number | the DST INDIA channel | **the same number**: SMO India hands it the chats that pick it |
| Payments, riders | Razorpay, Shiprocket, Shadowfax | **SMO India's accounts**, unless `SNS_` variables name its own |
| WhatsApp templates | `dst_…` | SMO India's `dst_…` until `SNS_TEMPLATE_PREFIX=sns_` (its own, once approved) |
| Order numbers | `DST-261223-K4T9P` | `SNS-261223-K4T9P` |
| Shero POS, DST CRM | yes | **no** (`Tenant.uses_pos`, `Tenant.own_crm`) |
| Admin sign-in | `shero_admin` cookie | `shero_admin_sns` (india.shero.in also runs Shero-India's own dashboard) |

Every SMO India page is there with the same name, except **Shero POS**.

## How a customer gets to it

S&S India answers no WhatsApp message by itself: it shares SMO India's number,
and only SMO India's webhook hears it. SMO India hands chats over:

1. On **SMO India → Bot replies → Welcome menu**, a button's destination can
   be **S&S India (its own bot)** (`tenant:sns`; offered only while S&S India
   is set up). Point the "Sweets & Snacks" button there.
2. A customer who taps it, or types its words ("sweets and snacks"), is handed
   over as a fresh start: S&S India's bot greets them and goes on exactly as
   SMO India's would, with S&S India's menu, kitchens and order page.
3. Every later message goes to S&S India for 24 hours (welcome menu
   `QUIET_HOURS`), until a trigger ("Hungry Now? Order Food") or another menu
   pick brings the customer back to SMO India.

S&S India's **Bot replies** page decides whom it answers, as SMO India's does:
it starts in test mode (`allowlist`), answering only the listed numbers. Only
those numbers are handed over: anyone else who taps the button keeps what it
gave before (the Gallabox flow), so the button can point to S&S India while
it is still being tested.

Until step 1 is done nothing reaches it, so it can be set up, filled and
tested without touching SMO India's customers.

The code: `app/api/routes/webhooks_gallabox.py` (`_hand_over`),
`app/services/welcome_menu.py` (`MenuButton.to_tenant`, `chat_owner`).

## Shared webhooks

One Razorpay account and one Shadowfax account have one webhook address each,
SMO India's. When SMO India's webhook finds no order or booking of its own,
it looks in S&S India's database (only when S&S India uses the same account).
Delivery and read receipts for messages S&S India sent are found the same
way. Shiprocket has no webhook: its tracking job runs for both.

## Its pages' files under /sns

On india.shero.in, only `/sns/*` comes to this app. The site's root belongs to the
Shero-India app, so `/media/x.jpg` there is a 404 and `/static/css/order.css` is
that app's own, different, stylesheet. S&S India's pages (the menu link and the
dashboard) therefore ask for their stylesheets, logo, favicons and dish photos under
`/sns/...`. `tenants.own_path()` adds the prefix for a business on a site of
its own (`Tenant.own_site`; S&S USA, on smo.shero.us, has none). It is used by `static_url()` and by the menu's `image_url` /
`thumb_url`. Shero US and SMO India keep their root paths.

## Its menu

On 28 Dec 2026, SMO India's own "Sweets & Snacks" cuisine was copied into S&S India,
with its 20 categories (Chettinad, Andhra and Kerala sweets and snacks) and 191
dishes, including photos, prices and codes. The cuisine is switched on in S&S India.
In SMO India it is unchanged and still switched off. Kitchens are S&S India's own:
the team adds them on its dashboard and gives them the Sweets & Snacks cuisine.
Until one covers the customer's address, the bot has no menu to send.

## Delivery: a day ahead, like Shero US

Sweets are made to order, so S&S delivers the way Shero US does, not the way
SMO India does. Customers cannot order for "Now". The earliest delivery slot
starts 24 hours after the order, so the date picker on the ordering page
starts on that day. After that come the kitchen's 1-hour windows within its
opening hours. The test kitchen is open 09:00–21:00, the same as the Shero US
kitchens.

- To change the 24 hours, go to the S&S Settings page and change **Pre-ordering
  lead time: hours** (`SLOT_MIN_LEAD_HOURS`).
- To change the delivery windows, go to **Kitchens** and edit each kitchen's
  opening hours and slot length.
- To go back to orders for now, set `SNS_INSTANT_ORDERS=true` in `.env`.

## Maps

The Google Maps browser key is restricted to smo.shero.us. Until
`https://india.shero.in/sns/*` is added to the key's allowed websites, Google
refuses it on S&S pages. When that happens, the kitchen form and the customer's
address picker use the free OpenStreetMap map instead. It has the same search,
pin, drag, "Use my location" and delivery circle. The searches always go
through the server's own geocoder.

## Signing in: one login with Party Orders India

S&S India's admin takes Party Orders India's sign-in (owner, 29 Dec 2026).
Party Orders India (shero-india, `/dst/admin`) owns the accounts, so there is
one place to add a user, remove one or change a password, and it applies to
both dashboards.

- `/sns/admin/login` and `/sns/admin/logout` send you to `/dst/admin/login` and
  `/dst/admin/logout`. Signing out of either ends both.
- Signing in there sets `shero_shared_admin`: a signed cookie, path `/sns`,
  that lasts an hour. S&S India's pages accept it and nothing else. After half
  an hour, opening a page goes back through Party Orders India's login. That
  login renews the cookie without showing a form while you're signed in there,
  so a removed account or a new password reaches S&S India within the hour.
  Form posts are never sent back, so nothing typed is lost.
- The user isn't stored here. Its email, name and role come from the cookie,
  and an "executive" stays an executive.
- Set in `.env`: `SNS_SHARED_LOGIN_URL=/dst/admin/login`, and
  `SNS_SHARED_LOGIN_SECRET` equal to Party Orders India's `SHARED_LOGIN_SECRET`.
  Without both, S&S India uses Shero US's logins as before. Shero US and SMO
  India always keep their own.
- Code: `app/admin/shared_login.py`, and its twin in shero-india.

## Setting it up

1. `.env` on the server (see `.env.example`, Sweet & Snacks India section):

       SNS_ENABLED=true
       SNS_PUBLIC_BASE_URL=https://india.shero.in/sns
       SNS_PAY_REDIRECT_BASE_URL=https://india.shero.in/sns

   Never leave `SNS_ENABLED` or `SNS_TEMPLATE_PREFIX` as a blank line.
2. Deploy. The container migrates `data/shero_sns.db` at start-up
   (`alembic -x tenant=sns upgrade head`), and Caddy's `india.shero.in`
   block passes `/sns/*` to this app (`deploy/Caddyfile`; recreate Caddy
   once for the new route).
3. On `https://india.shero.in/sns/admin/`: add the menu, the kitchens, and
   the test numbers on Bot replies.
4. Test with a listed number. Then, on SMO India's Welcome menu, point the
   Sweets & Snacks button to **S&S India (its own bot)**, and turn S&S India's
   Bot replies to everyone.

To switch it off: point the button back to its Gallabox flow (customers stop
reaching it at once), or set `SNS_ENABLED=false` and restart.
