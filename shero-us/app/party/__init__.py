"""Party Orders: food for an event, ordered by quantity (not by tray).

The customer starts on WhatsApp and gives their name there (and their email,
when that question is switched on). Everything about the order itself is on
the party page the bot links to: the event (type, date, guests, serving time),
the delivery location, the menu and the cart. The page then decides:

    standard order   within the limits: the payment link goes back to WhatsApp
                     and opens the pay page (Stripe in the US, Razorpay in India)
    bulk / custom    over a limit, a special request, an urgent date or an
                     address outside the delivery area: an executive reviews
                     it, sends a quote, and the customer pays the same way

Every step is a stage (the PO_ tags), the customer's last answer and the
reason for a follow-up are tags too, and a customer who goes quiet is nudged
and then given to an executive.

    config.py    the settings (PARTY_CONFIG), saved on the admin page; off by default
    content.py   stages, tags, buttons and every message
    orders.py    a party order's state: stage, timeline, the executive's tasks
    rules.py     the totals, and standard-or-bulk (the combined limits)
    menu.py      the party menu: dishes by the tray (or the piece), each size's
                 price and PPP, uploaded as a CSV (the everyday menu without one)
    router.py    is a WhatsApp message Party Orders'? (asked first by the webhook)
    flow.py      the WhatsApp conversation
    sending.py   sending, logged on the order's timeline
    web.py       /party/<token> (the page and its JSON) and /party/pay/<token>
    payments.py  the checkout behind Pay Now (Stripe / Razorpay), and what happens when it is paid
    nudges.py    stage-wise follow-ups, "Later", escalation (job: party_nudges)
    admin.py     /admin/party

Tables: party_orders, party_events (db/models/party.py). See docs/party-orders.md.
"""
