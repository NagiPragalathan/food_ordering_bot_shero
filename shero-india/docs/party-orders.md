Written for: the team that runs Party Orders, and the engineers who change it.

# Party Orders on WhatsApp

Food for an event, ordered **by quantity** (not by tray). The customer gives
their name on WhatsApp; everything about the order is on the **party page**
the bot links to; the payment link comes back on WhatsApp and opens the
**pay page**.

It is separate from everyday ordering: its own orders, follow-ups, tags and
admin page (**Party orders** in the dashboard's menu, `/admin/party`, in each
business). It is **off** until switched on in its Settings.

## The customer's journey

| # | Where | What happens |
|---|---|---|
| 1 | WhatsApp | They send **Party Order** (a keyword, or a welcome-menu button with those words). The bot welcomes them: **Start Party Order** |
| 2 | WhatsApp | **Their name** (asked once; a returning customer is not asked again). The bot shows the number they write from: **Yes, Proceed / Later / No** |
| 2a | WhatsApp | **Their email**, only while *Ask for their email* is switched on (Settings). The customer can tap **Skip**. Off: never asked |
| 3 | WhatsApp | One link: **Open Party Menu** |
| 4 | Party page | **Event**: type, date, serving time (a 12-hour picker: hour, minute, AM/PM), guests |
| 5 | Party page | **Location**: a map with a pin. The customer moves the map to the venue, searches it, or taps *Use my location*; the address and PIN code are filled in from the pin and can be corrected. Checked against the kitchens' delivery areas. Outside them, the customer can still plan: the order goes to an executive |
| 6 | Party page | **Menu and cart**: one cuisine and one section at a time, or a search across all of it; every dish with its price each, any quantity (tap, hold, or type the number) |
| 7 | Party page | **Review** and **Analyse order**: a standard order shows its bill; a bulk or custom one says it needs a quote |
| 8 | WhatsApp | *Standard*: the summary with **Pay Now**. *Bulk / custom*: "an executive will send your quote", then the quote with **View & Pay** |
| 9 | Pay page | The bill and **Pay securely** (Razorpay: UPI, cards, netbanking) |
| 10 | WhatsApp | **Payment received**, with the Party Order ID (`PO-261130-K4T9P`) |
| 11 | WhatsApp | Kitchen allocated, preparing, packed, out for delivery (with the rider's tracking link when Shiprocket delivers), delivered, then feedback and **Plan next event**. Sent from the admin page, or by Shiprocket's tracking |

Later: the bot asks when (Tomorrow / In 3 days / Next week) and writes then.
No: closed politely. **help** at any point hands the chat to an executive:
the bot then says nothing until the chat is handed back on the admin page.
STOP ends the reminders.

## The map and the pin

The location step's map is Google Maps when the business has a browser key
(`GOOGLE_MAPS_BROWSER_KEY`) that allows this website, and OpenStreetMap
otherwise; with neither, the address is typed. The address at the pin and a
searched place are looked up by the server (Google Geocoding with
`GOOGLE_MAPS_API_KEY`, else OpenStreetMap), never by the page.

The browser key is limited to listed websites in Google Cloud Console
(Credentials → the key → Website restrictions). It shows the map only on the
sites listed there, so `https://india.shero.in/*` has to be one of them, or the
page falls back to OpenStreetMap. The server key is never sent to the page.

The pin is kept on the order when it marks the address given: within 1.5 km
of the typed street, or 10 km of the PIN code's centre when only that can be
found. A pin somewhere else is set aside and the typed address counts. A
kept pin is what a kitchen that delivers by distance is measured from, and
the order's page in the dashboard has **Open the pin in Maps**.

## Standard or bulk

An order goes to an executive when it reaches **any one** of these (Settings →
Bulk order rules; 0 switches a rule off):

| Rule | Default |
|---|---|
| One dish's quantity | 100 or more |
| All dishes' quantity | 300 or more |
| Guests | 100 or more |
| Cart value | ₹25,000 or more |
| A custom menu or special request (the page's tick box) | on |
| The event is sooner than the notice needed | 2 days |
| The address is outside every kitchen's delivery area | always |
| Online payment is not set up (no Razorpay keys) | always |

A standard order's bill is the dishes at their menu prices, the delivery
charge (Settings; free above an amount), any coupon, and the business's tax
on the food (5% GST for India).

## Offers and coupons

Party orders use the business's own **Offers** page: the same codes as
everyday ordering, with the same rules (dates, minimum order, kitchen, first
order only, limits).

* **On the party page**, the review step lists the offers the customer can
  use ("Add ₹500 more to use PARTY10" when the cart is too small yet) and has
  a box for a code. The discount shows in the bill, in the WhatsApp summary,
  on the pay page and on Razorpay.
* **The money** is as in everyday ordering: a percent or flat coupon comes off
  the food and tax is on what is left; a free-delivery coupon takes off the
  delivery charge.
* **A use** is a paid party order, or one whose Pay Now is still open, so a
  limited code's last use cannot go to two people. Changing the order before
  paying gives the use back. The Offers page's numbers (uses, discount given,
  revenue) include party orders, and a code's limits count both kinds of
  order together.
* **On a bulk order**, the executive's quote decides: the quote form's
  Discount starts at what the customer's coupon would give, and can be changed
  or set to 0. An executive can also give a discount with no code.

Loyalty points are not part of party orders.

## The admin page

**Orders**: every party order, those needing an executive first; by stage,
search by name, number or Party Order ID; **CSV** with the CRM fields. One
order's page shows the event, the dishes, the bill, the tags and the whole
timeline, and what the team can do:

| Action | What it does |
|---|---|
| Take it | Assigns the executive; the bot stays silent in that chat |
| Send a quote | Food amount and delivery (tax is added), an optional note. The customer gets it with a Pay button |
| Send Pay Now again / the party link again | The same message once more |
| Hand back to the bot | The bot answers the chat again |
| Kitchen and delivery updates | Each is sent to the customer; Delivered also asks for feedback |
| Book a Shiprocket rider | Paid orders only: a rider from the kitchen to the customer's pin (see below); needs a tick to confirm |
| Check now / Cancel booking | The rider's status from Shiprocket now; cancel a booking (it can be booked again) |
| Mark as paid | For a payment taken outside the bot (bank transfer, cash); needs a tick to confirm |
| Note | For the team only |
| Close | Without an order; optionally tells the customer |

**Settings**: Off / Test / Live and the test numbers; the keywords; **Ask for
their email** (on / off); the Yes, Proceed question (on / off); event types,
notice needed, the cuisines on the party menu; the bulk rules; delivery charge,
how long Pay Now stays open and the usual weight of a party order's boxes
(for Shiprocket); the team's WhatsApp numbers.

**Nudges**: the follow-ups (on / off, sending hours, the hours per stage) and
the approved WhatsApp templates they use after 24 hours (see Follow-ups).

**Messages**: everything the bot says, editable. Keep the placeholders in
braces (`{first}`, `{number}`, `{total}`).

## Stages and tags

Each order carries three tags (on its page, in the list and in the CSV):

* **Journey stage**: `PO_NEW_LEAD` → `PO_MENU_LINK_SENT` →
  `PO_EVENT_DETAILS_PENDING` (the page is open) → `PO_LOCATION_PENDING` →
  `PO_MENU_VIEWED` → `PO_CART_CREATED` → `PO_PAYMENT_PENDING` →
  `PO_ORDER_CONFIRMED` → `PO_DELIVERED`; for a bulk order `PO_BULK_REVIEW` →
  `PO_EXECUTIVE_ASSIGNED` → `PO_QUOTE_SENT` before payment.
* **Response**: `RESP_YES`, `RESP_NO`, `RESP_LATER`, `RESP_NO_RESPONSE`.
* **Retargeting**: `RT_EVENT_DETAILS`, `RT_LOCATION`, `RT_MENU`, `RT_CART`,
  `RT_BULK_ORDER`, `RT_QUOTE`, `RT_PAYMENT`, `RT_LATER`, `RT_SUPPRESSED`.

They are kept on the order. Sending them to a CRM (DST's CRM or Zoho) is not
built yet: the CSV has every field in the meantime.

## Follow-ups

When a customer goes quiet at a stage, the bot reminds them, and then an
executive takes over (**Nudges** tab; hours after the customer's last move):

| Stage | Reminders after | To an executive after |
|---|---|---|
| Event details pending | 1 h, 24 h | 26 h |
| Location pending | 2 h, 24 h | 24 h |
| Menu not viewed | 6 h, 24 h | 48 h |
| Cart abandoned | 3 h, 24 h | 48 h |
| Quote pending (bulk) | 4 h, 24 h | 48 h |
| Payment pending | 1 h, 12 h | 24 h |

A Pay Now that passes its time unpaid is checked with Razorpay, closed, and
given to an executive. Reminders go out only inside the sending hours.

The reminders are sent by the scheduler's `party_nudges` job, every 5 minutes.
They go out only while the server's scheduler is on (see Going live).

**WhatsApp's 24-hour rule.** WhatsApp delivers an ordinary message only
within 24 hours of the customer's last message. After that the bot sends an
**approved WhatsApp template** in its place, as the other bots' Nudges do. The
templates are chosen on the Nudges tab:

| When | Default template | Its values |
|---|---|---|
| Event details, location, menu, cart reminders | `dst_rnr_1`, then `dst_rnr_2` | first name |
| Quote reminders | `dst_quotation_party`, then `dst_quotation_followup` | first name, party link |
| Payment reminders | `smo_payment_retry` | first name, pay link |
| Later check-in | `dst_rnr_1` | first name |
| Payment received | `dst_order_confirmed` | first name |
| Packed | `dst_order_food_ready` | order ID, kitchen |
| Out for delivery | `dst_order_out_for_delivery` | order ID |
| Delivered | `dst_order_delivered` | order ID |

The bot fills the values for each order. Only templates already approved on
the business's WhatsApp number can be chosen, and only if they have exactly
those values and no buttons. The Nudges tab shows each one's state. If a
template is not approved, or *Nothing* is chosen, the bot sends nothing and
records the reason on the order's timeline. A reminder still hands the order
to an executive on time.

## Delivery by Shiprocket

A paid order's page has **Shiprocket rider**. The team enters the boxes'
weight (up to 20 kg; the default is set in Settings), ticks the box and
presses **Book a Shiprocket rider**. The bot then:

1. creates the kitchen's Shiprocket pickup point from its address, the first
   time that kitchen is used;
2. creates a prepaid hyperlocal (Quick) shipment, from the kitchen to the
   customer's map pin, with the dishes on it;
3. asks Shiprocket for a rider. **This is a real booking, charged to the
   Shiprocket wallet.** Shiprocket has no test mode.

The customer is told the food is packed. Every 5 minutes the `party_delivery`
job asks Shiprocket where the rider is. When the food is picked up, the
customer gets **Out for delivery** with the tracking link. When Shiprocket
says delivered, they get **Delivered** and the feedback question. A
cancelled booking or one that failed (no rider nearby, say) is shown on the
page, and the team can book again. Nothing is booked without a map pin, a
payment, or the tick.

The kitchen is the one allocated to the order (its pin code or distance).
Kitchens without a full address cannot be a pickup point.

## Going live

1. **Menu and kitchens** in the same business: the party menu is that
   business's Menu page (or only the cuisines listed in Settings); the
   location check uses its Kitchens' delivery areas.
2. **Razorpay** keys for the business (`DST_RAZORPAY_KEY_ID`,
   `DST_RAZORPAY_KEY_SECRET`, `DST_RAZORPAY_WEBHOOK_SECRET`) and its webhook
   (`https://<domain>/dst/webhooks/razorpay`, event `payment_link.paid`): the
   same webhook serves everyday orders and party orders.
3. **WhatsApp** (Gallabox) keys and channel for the business, and the
   Gallabox webhook pointing at this server.
4. **The scheduler**, for follow-ups and Shiprocket tracking: `ENABLE_SCHEDULER=true`.
   On a server that runs only Party Orders, also set
   `SCHEDULER_JOBS=party_nudges,party_delivery,settings_refresh` so that only
   those jobs run.
5. **Shiprocket** API user for the business (`DST_SHIPROCKET_EMAIL`,
   `DST_SHIPROCKET_PASSWORD`), if Shiprocket delivers.
6. **Settings → Test**, with your own number as a test number. Test payments
   charge nobody. A Shiprocket booking is real even in Test. Walk the
   journey, then choose **Live**.
7. On a number that also runs a Gallabox flow with its own *Party Order*
   branch, remove that branch there, or customers get two replies.

## For engineers

`app/party/`: `config.py` (PARTY_CONFIG in app_settings, cached per business),
`content.py` (stages, tags, buttons, messages), `orders.py` (state, timeline,
executive tasks), `rules.py` (totals, standard-or-bulk), `coupons.py` (the
Offers page's codes on a party order; `services/promotions.py` counts party
orders as uses), `router.py` (asked by
`webhooks_gallabox._handle` before the ordering bot), `flow.py` (the
conversation), `sending.py`, `web.py` (`/party/<token>`, `/party/pay/<token>`),
`payments.py` (the Razorpay link; `webhooks_razorpay` hands it a party
order's events), `nudges.py` (job `party_nudges`, every 5 minutes),
`wa_templates.py` (the templates the Nudges tab offers, their values, and
which ones are approved on the number, cached for 5 minutes), `delivery.py`
(Shiprocket: book, cancel, and job `party_delivery`, every 5 minutes),
`admin.py`. Tables `party_orders`, `party_events` (migrations
`0028_party_orders`, `0029_party_order_pin` for the pin's latitude and
longitude, and `0030_party_courier` for the Shiprocket booking, in
`party_orders.courier`). Pages `templates/order/party.html`,
`order/party_pay.html`, `admin/party.html`. Tests `tests/party/`.
`SCHEDULER_JOBS` (`workers/scheduler.py`) limits a server's scheduler to the
jobs it names.

The page sends only dish ids and quantities; names, prices and every total
are worked out on the server, and Confirm re-checks what Analyse showed.

The cart is one list on the order, so its changes take turns: the page
sends one at a time, and the server holds a lock per order
(`web._cart_lock`, and the order's row where the database has row locks).
Two dishes changed in the same moment are both kept.
