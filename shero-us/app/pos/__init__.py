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

Version 1 checks every call exactly as agreed and records what it says
(models/pos.py, the dashboard's Shero POS page), but changes nothing in live
ordering: not the menu, the kitchens or the orders. The POS team tests against
production (there is no staging yet), and the per-store menu and the order
calls to the POS come after their answers. SMO India only: under Shero US's
own address these paths answer 404.
"""

# The address the POS was given for good (the PDF above).
POS_ADDRESS = "https://india.shero.in/dst/pos"
