Written for: the team that runs this server and the engineers who change it.

# STOP means stop

When a customer writes **STOP**, nothing more is sent to their number, from
any flow or business on this server, until they write **START** (owner,
2 Jan 2027). Customers who get messages after saying STOP block or report the
number, and that puts the WhatsApp number at risk.

Code: `app/services/opt_out.py`. Table: `whatsapp_opt_outs`, in every business's database.

## What counts

The whole message, in any case, with punctuation and emoji ignored:

- **STOP:** stop, stop messages, stop promotions (the button Meta adds to
  marketing templates), stop all, stop sending, unsubscribe, opt out,
  "don't message me", "no more messages".
- **START:** start, unstop, subscribe, resume, opt in.

"Stop at the gate", "don't stop" and "bus stop" are ordinary messages.

## What happens on STOP

1. The webhook checks for STOP first, before SFT, Party Orders, the welcome
   menu and every bot, on all of this app's numbers (Party Orders India and the others it
   runs). It does nothing on other teams' numbers.
2. The number goes on the opt-out list in every business's database. Each
   flow's own flag is set too, so its pages show "Opted out":
   `Customer.nudges_opted_out_at`, `PartyOrder.opted_out`, `SftLead.opted_out`.
3. The customer gets one reply: "Done - you won't get any more messages from
   us. If you change your mind, reply START." If Gallabox sends the STOP again,
   there is no second reply.

## After STOP

- **Nothing is sent.** Every WhatsApp message goes through one function,
  `GallaboxClient._send`, and it refuses any message to a number on the list.
  That covers nudges, Party Orders and SFT follow-ups, payment links and
  reminders, order updates, welcome menus and bot replies, from every business.
  The refusal raises `OptedOut`, an `IntegrationError` that is never retried,
  so each flow handles it as a message that wasn't sent.
- **Their messages reach no bot.** They stay in Gallabox for the team, who can
  still answer by hand in Gallabox.
- **It covers every number.** Someone who says STOP to one of our WhatsApp
  numbers hears from none of them.

## START

START from a number on the list takes it off, clears the nudge opt-out, and
replies "Welcome back! You'll get our messages again. Say Hi to order."
Party Orders and SFT keep their own flags, and their own restart words lift
them as before. START from anyone else is an ordinary message.

## People who said STOP before 2 Jan 2027

Before this change, a STOP often reached no flow. `scripts/opt_out_backfill.py`
finds the clear STOPs already on record and puts them on the list without
sending them anything. The STOPs it counts are: stored messages that were a
STOP word, nudges answered STOP, and SFT leads who asked to stop.

    docker exec -w /app -e PYTHONPATH=/app shero-india-api python -m scripts.opt_out_backfill          # counts only
    docker exec -w /app -e PYTHONPATH=/app shero-india-api python -m scripts.opt_out_backfill --apply  # saves them

Back up the databases first. Customers who only turned off marketing messages
in WhatsApp's own settings are not included: nudges to them already stop, and
they may still be ordering.

## Outside this server

Gallabox's own broadcasts, sequences and flow-builder bots don't go through
this code. Keep opted-out contacts out of them in Gallabox itself, for example
with Gallabox's opt-out settings or by excluding them from broadcast lists.
