# Conversion and repeat rate on every dashboard

Each dashboard shows two numbers next to cost per lead, and each number has its
own target. They come from the client review of 28 Dec 2026.

| KPI | How it is worked out |
|---|---|
| **New customer conversion %** | First orders from new customers ÷ new leads, for the dates you picked. Repeat orders are never counted. For SFT it is enrolments ÷ leads. |
| **Repeat rate %** | Customers who ordered again ÷ every customer who has ever ordered. It always uses the **full order history**, not the dates you picked. Customers are matched on their phone number (last 10 digits). |

A card turns green when it is at or above its target and amber when it is
below. Below the cards, the **Weekly KPIs** table shows the last 8 weeks,
Monday to Sunday, newest first. Each row has the week's leads, its first
orders, its conversion, and the repeat rate as it stood at the end of that
week. This is the table to share every week.

On **SMO US**, **SMO India** and **SFT** the weekly table has these columns (28 Dec 2026).
Each keeps its own targets; SFT has no repeat rate, and its conversion is enrolments ÷ leads:

| Column | What it counts |
|---|---|
| Total leads | The week's leads, uploaded and existing people left out (so the same as New leads) |
| New leads | People who first messaged the bot that week |
| Target % | The conversion target (Settings, KPI targets): 5% SMO US, 3% SMO India, 10% SFT |
| Conversion % | New customers (first WhatsApp order delivered that week; SMO India: paid) ÷ that week's leads |
| Target repeat rate | SMO India 10%. SMO US 15% from 1 Nov to 27 Dec 2026; from 28 Dec, the target in Settings (30%) |
| Actual repeat rate | The repeat rate as it stood at the end of that week |

## Where they appear

| Dashboard | Conversion counts | Repeat rate counts | Default targets |
|---|---|---|---|
| SMO US | New customers (first delivered order) ÷ leads excluding uploads | Delivered orders | 5% / 30% |
| SMO India, S&S India | First paid orders ÷ leads | Paid orders | 3% / 10% |
| Party Orders | Leads in the range whose paid order was that phone's first paid party order | Paid party orders (test payments left out) | none / 10% |
| SFT | Enrolments ÷ leads (test chats left out) | — (a course is bought once) | 10% / — |

For repeat rate, the review asked for above 10%. SMO US is already past
that, so its next goal is 30%. The long-term aim is 45–60%.

## Changing the targets

Go to **Settings → KPI targets**. Each dashboard of this business has one row.
The targets are percentages from 0 to 100, and they stay the same until you
change them (they are not set per month). Leave a box empty for no target. If
you type a value that is not a number, it is refused and nothing is saved.

The targets are stored in the `KPI_TARGETS` setting as JSON, for example
`{"smo":{"conversion":"5","repeat":"30"}}`. Until something is saved, the
review's targets in the table above apply.

## For engineers

All five dashboards use the same code, `app/services/kpi_rates.py`: `Rate`,
`repeat_rate`, `weekly`, and the order histories `smo_history`,
`party_history` and `sft_history`. The cards and the weekly table are the
macros in `app/templates/admin/_kpi_rates.html`. The tests are in
`tests/services/test_kpi_rates.py`.
