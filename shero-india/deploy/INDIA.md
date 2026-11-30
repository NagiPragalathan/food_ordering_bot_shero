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

## Standby until switched on

It starts with empty databases, its scheduler off (`ENABLE_SCHEDULER=false`) and
no WhatsApp, payment, Shiprocket, Zoho or CRM keys in its `.env`: it cannot
message anyone or change anything outside itself. Shero-US keeps serving both
SMO US and SMO India (`/dst`) until India is moved here.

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

## Before it has a domain

```sh
ssh -L 8100:127.0.0.1:8100 ubuntu@54.89.20.13   # then open http://localhost:8100/admin
```

## Moving SMO India here (later)

1. Make India the main business in this code (its pages at `/`, not `/dst`).
2. Copy SMO India's data (`shero_dst.db`, dish photos) from Shero-US.
3. Put India's own keys in `.env`; `ENABLE_SCHEDULER=true`.
4. Point India's Gallabox webhook, Razorpay webhook and CRM at india.shero.in.
5. Turn SMO India off in Shero-US.
