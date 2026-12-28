"""Sweet & Snacks: a family snack box on subscription (every 15 days or
monthly), or a one-time order, on the business's own WhatsApp number, with a
dashboard of its own (/admin/snacks). Built from the client's "Shero Sweet &
Snacks - Gallabox WhatsApp Flow" for India: rupees, PIN codes, Razorpay.

    content        stages (the drop-off funnel), buttons and every message
    config         SNACKS_CONFIG: off / test / live, plans, prices, dates
    menu           SNACKS_MENU: categories, products, packs, prices, PPP
    rules          the bill (box, plan discount, coupon, points, delivery)
                   and the delivery days of a cycle
    subs           a lead or plan: numbers, timeline, stage, cycles
    sending        WhatsApp messages (templates after the 24-hour window)
    flow           the conversation (signup, manage, one-time, gifts)
    router         which messages are Sweet & Snacks'
    web            the snack shop page and the pay page
    payments       a cycle's Razorpay link and what follows payment
    cycles         planning cycles and the recurring-cycle job
    offers         its own coupon codes
    loyalty        its own points
    ops            the team's actions (delivery status, pause, cancel...)
    reports        the admin page's figures
    admin          /admin/snacks
"""
