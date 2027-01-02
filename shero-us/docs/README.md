# Documentation

Start here.

## For the client

| Document | What it covers |
|---|---|
| [credentials-checklist.md](credentials-checklist.md) | **Everything we need from you**, grouped by system, with where to find each value |
| [loyalty-program.md](loyalty-program.md) | Earning points, repeat bonuses, tiers, redemption and every admin control |
| [nudges.md](nudges.md) | WhatsApp nudges by stage, the No / Later / No response follow-ups, and who got what |
| [opt-out.md](opt-out.md) | **STOP means stop**: after STOP nothing is sent to that number from any flow until START; finding past STOPs |
| [sft-bot.md](sft-bot.md) | Shero Food Training: the course's WhatsApp journey, team hand-overs, follow-ups, Zoho tags, going live |
| [kitchen-payouts.md](kitchen-payouts.md) | Splitting each order between its kitchen partner and Shero, and the orders with each side's amount |
| [admin-dashboard.md](admin-dashboard.md) | Running the bot day to day: menu, import, orders, settings |
| [kpis.md](kpis.md) | New customer conversion % and repeat rate % on every dashboard: how each is worked out, the targets, the weekly table |
| [dst-india.md](dst-india.md) | DST India, the second business: its own tab, database, Razorpay payments and own delivery staff; setting it up |
| [sns-india.md](sns-india.md) | Sweet & Snacks India, the third business: SMO India's flow with its own menu and kitchens, on SMO India's number; setting it up |
| [sns-usa.md](sns-usa.md) | Sweet & Snacks USA, the fourth business: SMO US's flow with its own menu and kitchens, on SMO US's number and login; setting it up |
| [analytics-gtm.md](analytics-gtm.md) | Google Tag Manager on the customer pages: which pages, the setting, turning it off |
| [zoho-setup.md](zoho-setup.md) | What the Zoho admin needs to create — fields, picklists, the Orders module |
| [whatsapp-templates.md](whatsapp-templates.md) | The 10 templates to submit for Meta approval |
| [open-questions.md](open-questions.md) | Decisions we still need, and the assumptions we made to keep moving |

## For engineers

| Document | What it covers |
|---|---|
| [architecture.md](architecture.md) | Stack, layout, and the decisions behind them |
| [conversation-flow.md](conversation-flow.md) | Every spec step mapped to its handler, plus failure paths |
| [integrations.md](integrations.md) | The six external systems and their gotchas |
| [deployment.md](deployment.md) | Local setup, AWS shape, DNS, webhooks, monitoring |
| [vercel-hosting.md](vercel-hosting.md) | Hosting on Vercel: Postgres, Blob photos, Cron jobs, data copy |
| [aws-hosting-guide.pdf](aws-hosting-guide.pdf) | Step-by-step AWS hosting for the server team (one EC2 server, SQLite) |
| [google-maps-key-setup.pdf](google-maps-key-setup.pdf) | Allowing the live address on the Google Maps browser key |
| [testing.md](testing.md) | What is covered, and what still needs a real Postgres |

## Quick orientation

The bot is a WhatsApp ordering flow: a customer clicks a Meta ad, chats with
the bot, browses the menu, picks a delivery slot, pays through Stripe, and
every step is tracked in Zoho CRM.

The menu (3 cuisines, 287 dishes) is imported from the client's Google Sheet
and managed in the admin dashboard at `/admin/`.

Four ways in: a customer message (Gallabox webhook), a payment event (Stripe
webhook), staff using the admin dashboard, and the ops API. Plus five
scheduled jobs.

If you are picking this up cold, read [architecture.md](architecture.md) then
[conversation-flow.md](conversation-flow.md).
