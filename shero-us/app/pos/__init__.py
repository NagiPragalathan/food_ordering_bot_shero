"""The Shero POS channel: SMO India as channel `shero-smo` of the Shero POS.

The POS (SMO India's kitchen system) calls five endpoints here, at
https://india.shero.in/dst/pos/api/v1/... (Caddy passes that address to this
service until SMO India moves to Shero-India; see deploy/Caddyfile):

    POST /dst/pos/api/v1/menu                    a store's full menu
    POST /dst/pos/api/v1/item-status             dishes in or out of stock at a store
    POST /dst/pos/api/v1/store-status            a store open or closed for orders
    POST /dst/pos/api/v1/store-operating-hours   a store's weekly hours
    POST /dst/pos/api/v1/order-status            what the kitchen did with an order

The contract is our answer to the POS team's "Channel Integration - API
Requirements (v1)": shero-india/docs/SMO-India-POS-Channel-Details.pdf. Every
call carries our key in a `key` header (made on the dashboard's Shero POS
page, kept only as a hash) and gets {"success": ..., "message": ...} back,
with "data" listing anything per resource.

Every call is checked exactly as agreed and recorded (models/pos.py, the
dashboard's Shero POS page). What happens next depends on the Settings page's
Shero POS switch (POS_SYNC):

    on   the POS runs live ordering (live.py): the menu, stock, prices, tax and
         packaging, which stores take orders and their hours come from what it
         pushed; its order statuses act on the order; paid orders and their
         later steps are sent to it (outbound.py)
    off  our own database only, exactly as before; the POS's calls are only
         recorded

SMO India only: under Shero US's own address these paths answer 404.
"""

# The address the POS was given for good (the PDF above).
POS_ADDRESS = "https://india.shero.in/dst/pos"
