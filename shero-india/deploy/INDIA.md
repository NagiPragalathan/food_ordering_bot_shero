# Shero-India deployment

The food_ordering_bot_shero repository holds two separate bots, `shero-us/`
and `shero-india/` (this one). They share nothing at run time.
Shero-India runs on the same EC2 server as Shero-US (54.89.20.13), apart from it:

| | Shero-US | Shero-India |
|---|---|---|
| Code | `shero-us/` | `shero-india/` |
| On the server | `~/shero-us/shero-us` (a clone that checks out only that folder) | `~/shero-india/shero-india` (a clone that checks out only this folder) |
| Container | `deploy-api-1` | `shero-india-api` (512 MB cap) |
| Settings | `~/shero-us/shero-us/.env` | `~/shero-india/shero-india/.env` |
| Databases | `~/shero-bot/data` | `~/shero-india/shero-india/data` |
| Address | https://smo.shero.us | https://india.shero.in |
| HTTPS | Caddy (`deploy-caddy-1`) | the same Caddy: the `india.shero.in` block in Shero-US's `deploy/Caddyfile` |

## One dashboard per country

india.shero.in is the dashboard of the **India** bots, smo.shero.us of the
**US** ones. Since 30 Nov 2026:

- `DASHBOARD_ONLY=dst` in this bot's `.env`: its dashboard is SMO India's
  alone, with all of its pages (Party orders among them). There is no SMO US
  tab and no Shero Food Training tab, and their addresses open SMO India's
  pages. Remove the line to see every business again.
- **What runs here today is Party Orders** (`shero-india/docs/party-orders.md`).
  SMO India's everyday ordering still runs in Shero-US (`/dst` on
  smo.shero.us) until it is moved here (the last section), so the Orders and
  Customers pages here are empty and the ordering bot answers nobody here
  (SMO India's Bot replies is off, as on a new install).
- It has the Gallabox keys and the **Indian number's channel**
  (`DST_GALLABOX_CHANNEL_ID`, `DST_WHATSAPP_BUSINESS_NUMBER`) and SMO India's
  Razorpay keys, the same ones Shero-US uses. `GALLABOX_CHANNEL_ID` is
  deliberately a channel no number has (24 zeros): this bot has no US number,
  and with that line its "SMO US" side never treats a message as its own.
- Gallabox sends it every message through its own webhook
  (`shero-india-party-orders`, to `/dst/webhooks/gallabox`). It answers one
  only for Party Orders, and only once Party Orders is switched to Test or
  Live in its Settings.
- Its scheduler runs **only Party Orders' jobs**: `ENABLE_SCHEDULER=true`
  with `SCHEDULER_JOBS=party_nudges,party_delivery,settings_refresh`. Those
  are the follow-up reminders, Shiprocket rider tracking, and reloading
  settings changed on the dashboard. The everyday ordering jobs (nudges, Zoho,
  payouts, ...) stay in Shero-US, which runs SMO India's ordering. Never drop
  `SCHEDULER_JOBS` here while that is so: those jobs would then also run
  here, on this bot's own copy of the menu and kitchens.
- SMO India's Shiprocket API user (`DST_SHIPROCKET_EMAIL`,
  `DST_SHIPROCKET_PASSWORD`, the same as Shero-US's) for Party Orders' riders.
  No Zoho or CRM keys.

## Deploy

```sh
cd ~/shero-india && git pull --ff-only          # only shero-india/ is checked out
cd shero-india
docker compose -f deploy/docker-compose.india.yml --env-file .env up -d --build
docker inspect -f '{{.State.Health.Status}}' shero-india-api
```

Back up `data/*.db` and `.env` first, as for Shero-US.

## HTTPS for india.shero.in

Live since 30 Nov 2026: the A record `india` -> 54.89.20.13 on shero.in
(GoDaddy), and the `india.shero.in` block in Shero-US's Caddyfile
(`shero-us/deploy/Caddyfile`), whose Caddy gets and renews the certificate by
itself. Caddy mounts that one file, so a later change to it needs
`docker restart deploy-caddy-1` after the pull (smo.shero.us pauses for a few
seconds).

The block also passes `/dst/pos/*` to Shero-US: that is SMO India's address for
the Shero POS (`docs/SMO-India-POS-Channel-Details.pdf`), served by Shero-US
until SMO India moves here. It is a pass-through, not a redirect, so the POS
keeps one address for good.

## Before it has a domain

```sh
ssh -L 8100:127.0.0.1:8100 ubuntu@54.89.20.13   # then open http://localhost:8100/admin
```

## Moving SMO India here (later)

1. Keep SMO India under `/dst`: the Gallabox webhook, Party Orders' links and
   the POS address (`https://india.shero.in/dst/pos`) already use it.
2. Copy SMO India's data (`shero_dst.db`, dish photos) from Shero-US.
3. Put India's own keys in `.env`, and remove `SCHEDULER_JOBS` so every job
   runs here.
4. Point India's Gallabox webhook, Razorpay webhook and CRM at india.shero.in.
5. Bring the Shero POS channel over first: `app/pos/`, its tables (Shero-US
   migrations `0028_pos_channel` and `0029_pos_sync`, renumbered after this
   folder's own), its hooks in services (menu, pricing, kitchen, slots,
   orders, payments, order_updates, shiprocket_booking, order_web), the
   `pos_outbox` job, the Settings page's Shero POS card, the Shero POS page
   and its tests. Copy the `pos_*` tables and the orders' `pos_*` columns from
   `shero_dst.db`, and the `POS_*` settings (POS mode, address, token).
   Then delete the `/dst/pos/*` handle in Shero-US's Caddyfile, so the POS
   calls reach this bot (the POS changes nothing).
6. Turn SMO India off in Shero-US.
