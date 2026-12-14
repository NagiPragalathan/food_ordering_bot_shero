// Shero Party Orders -> the DST CRM's "Party Orders" vertical.
//
// The Party Orders bot (india.shero.in, the India bot's app/party/) sends each
// party order whenever it changes: the whole order as it is now, as one
// "party.sync" event, to POST /api/integrations/party-orders/events (same
// x-ordering-bot-token as the ordering bot's events). This file applies it.
//
// Kept apart from the SMO ordering bot's events (orderingBotEventsService.ts),
// which run on the same WhatsApp number: a party order only ever touches a
// lead in the Party Orders vertical, and an SMO event never touches one.
//
//   the lead   one per party order: found by the id this endpoint answered
//              before (crm_lead_id), or by externalSource SHERO_PARTY_ORDERS +
//              the party order number; else an OPEN Party Orders lead with
//              the same phone from the last 30 days (a Swipe Pages / sheet
//              enquiry, or the Gallabox Welcome lead with no vertical yet)
//              is taken, so the customer stays one lead; else a new lead
//   the stage  the funnel stage (gallaboxStageKey, one of the Party Orders
//              drop-off funnel keys) and the lead stage (NEW..WON / LOST),
//              each with its history; a lead stage set by a person is never
//              moved back
//   the order  once paid: an Order under Party Orders with its dishes,
//              PREPAID, placed by the ordering bot's system user
//   notes      an activity per stage reached, the quote, the payment
//
// Every event is applied in one transaction. ?dry_run=1 applies it and rolls
// it back: nothing is saved, the answer says what would have been done.

import { Lead, Prisma } from "@prisma/client";
import { prisma } from "../config/prisma";
import { normalizePhone } from "../utils/normalizePhone";
import { generateLeadCode, generateVerticalTagCode } from "./leadService";

export const PARTY_ORDERS_INTEGRATION_VERSION = "2026-12-14.1";
const VERTICAL_KEY = "partyOrders";
const EXTERNAL_SOURCE = "SHERO_PARTY_ORDERS";
const SOURCE_LABEL = "WhatsApp Party Orders";
const SYSTEM_USER_EMAIL = "ordering-bot-system@shero.in";
const CLAIM_DAYS = 30;
const WELCOME_CLAIM_DAYS = 7;
const LINK_TITLE = "Shero party order ";

const LEAD_STAGES = new Set(["NEW", "CONTACTED", "IN_DISCUSSION", "QUOTATION", "WON", "LOST"]);
const LEAD_RANK: Record<string, number> = { NEW: 0, CONTACTED: 1, IN_DISCUSSION: 2, QUOTATION: 3, WON: 4, LOST: 4 };
const ORDER_STATUSES = new Set(["PENDING", "CONFIRMED", "DELIVERED", "CANCELLED"]);
const ORDER_RANK: Record<string, number> = { PENDING: 0, CONFIRMED: 1, DELIVERED: 2, CANCELLED: 2 };

type Tx = Prisma.TransactionClient;
type History = Prisma.LeadStageHistoryCreateWithoutLeadInput;

export class PartyOrderEventError extends Error {
  constructor(message: string, public statusCode = 422) {
    super(message);
  }
}

class DryRunRollback extends Error {
  constructor(public result: PartyOrderResult) {
    super("dry run");
  }
}

interface PartyItem { name?: string; sku?: string | null; quantity?: number; rate?: string; amount?: string }
interface PartyOrderBody {
  number: string;
  test?: boolean;
  stage?: string;
  stage_label?: string;
  pipeline?: string;
  lead_stage?: string;
  closed_at?: string | null;
  closed_reason?: string | null;
  event?: { type?: string | null; date?: string | null; guests?: number | null; serving_time?: string | null };
  where?: { address?: string | null; pincode?: string | null; latitude?: number | null; longitude?: number | null; kitchen?: string | null };
  items?: PartyItem[];
  special_instructions?: string | null;
  order_type?: string | null;
  bulk_reasons?: string[];
  money?: { dish_total?: string; delivery_fee?: string; tax?: string; discount?: string; promo_code?: string | null; total?: string };
  quote?: { quoted_at?: string | null; quoted_by?: string | null; note?: string | null };
  payment?: { status?: string; paid_at?: string | null; amount_paid?: string | null; reference?: string | null; test?: boolean };
  order_status?: string | null;
  team?: { needs_executive?: boolean; reason?: string | null; executive?: string | null };
}
export interface PartyOrderEvent {
  event: string;
  event_id: string;
  occurred_at?: string;
  crm_lead_id?: string | null;
  customer: { phone: string; name?: string | null; email?: string | null; address?: string | null; pincode?: string | null };
  party_order: PartyOrderBody;
}
export interface PartyOrderResult {
  success: true;
  leadId: string;
  leadCode: string;
  orderId?: string;
  applied: string[];
  dryRun?: boolean;
}

function text(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

function money(value: unknown): Prisma.Decimal {
  const n = typeof value === "number" ? value : Number(typeof value === "string" ? value : 0);
  return new Prisma.Decimal(Number.isFinite(n) ? n : 0);
}

function rupees(value: unknown): string {
  return `Rs ${money(value).toFixed(2)}`;
}

function day(value: unknown): Date | null {
  const s = text(value);
  if (!s) return null;
  const d = new Date(s.length === 10 ? `${s}T00:00:00.000Z` : s);
  return Number.isNaN(d.getTime()) ? null : d;
}

export function parsePartyOrderEvent(body: unknown): PartyOrderEvent {
  const ev = body as PartyOrderEvent;
  if (!ev || typeof ev !== "object") throw new PartyOrderEventError("Malformed event payload.");
  if (ev.event !== "party.sync") throw new PartyOrderEventError(`event must be "party.sync".`);
  if (!text(ev.event_id)) throw new PartyOrderEventError("event_id is required.");
  if (!ev.party_order || !text(ev.party_order.number)) throw new PartyOrderEventError("party_order.number is required.");
  if (!ev.customer || normalizePhone(String(ev.customer.phone ?? "")).length < 10) {
    throw new PartyOrderEventError("customer.phone must have at least 10 digits.");
  }
  if (ev.party_order.lead_stage && !LEAD_STAGES.has(ev.party_order.lead_stage)) {
    throw new PartyOrderEventError(`party_order.lead_stage must be one of ${[...LEAD_STAGES].join(", ")}.`);
  }
  if (ev.party_order.order_status && !ORDER_STATUSES.has(ev.party_order.order_status)) {
    throw new PartyOrderEventError(`party_order.order_status must be one of ${[...ORDER_STATUSES].join(", ")}.`);
  }
  return ev;
}

async function activityOnce(tx: Tx, leadId: string, customerId: string | null, type: Prisma.CrmActivityCreateInput["type"],
                            title: string, description: string | null, at: Date, applied: string[], status?: string) {
  const seen = await tx.crmActivity.findFirst({ where: { leadId, title }, select: { id: true } });
  if (seen) return;
  await tx.crmActivity.create({
    data: { leadId, customerId, type, title, description, occurredAt: at, status: status ?? null },
  });
  applied.push(`activity ${type}: ${title}`);
}

// The CRM's own codes (leadService.ts): DSTIND### from the highest in use,
// DST-POD-### for Party Orders. A clash with a lead made at the same moment
// is retried by processPartyOrderEvent.
async function newLeadCode(): Promise<string> {
  return generateLeadCode();
}

async function newTagCode(): Promise<string | null> {
  return generateVerticalTagCode(VERTICAL_KEY);
}

/** Is this lead already another party order's? (its link note names another number) */
async function linkedElsewhere(tx: Tx, leadId: string, number: string): Promise<boolean> {
  const other = await tx.crmActivity.findFirst({
    where: { leadId, title: { startsWith: LINK_TITLE }, NOT: { title: { startsWith: `${LINK_TITLE}${number}` } } },
    select: { id: true },
  });
  return Boolean(other);
}

async function leadFor(tx: Tx, ev: PartyOrderEvent, verticalId: string, at: Date, applied: string[]): Promise<Lead> {
  const po = ev.party_order;
  const number = po.number.trim();
  const phone = normalizePhone(String(ev.customer.phone));

  if (text(ev.crm_lead_id)) {
    const known = await tx.lead.findUnique({ where: { id: String(ev.crm_lead_id) } });
    if (known && known.verticalId === verticalId) return known;
  }
  const ours = await tx.lead.findUnique({
    where: { externalSource_externalId: { externalSource: EXTERNAL_SOURCE, externalId: number } },
  });
  if (ours) return ours;

  // The customer's open Party Orders enquiry (Swipe Pages, the support sheet,
  // the CRM's own Gallabox flow): the same person stays one lead.
  const since = new Date(at.getTime() - CLAIM_DAYS * 86_400_000);
  const open = await tx.lead.findMany({
    where: { phone: { endsWith: phone }, verticalId, stage: { notIn: ["WON", "LOST"] }, updatedAt: { gte: since } },
    orderBy: { updatedAt: "desc" },
    take: 5,
  });
  for (const lead of open) {
    if (await linkedElsewhere(tx, lead.id, number)) continue;
    applied.push(`took the open Party Orders lead ${lead.code}`);
    return lead;
  }
  // The Welcome lead the CRM makes when they first message, before they pick
  // a vertical: it becomes this Party Orders lead.
  const welcomeSince = new Date(at.getTime() - WELCOME_CLAIM_DAYS * 86_400_000);
  const welcome = await tx.lead.findFirst({
    where: { phone: { endsWith: phone }, verticalId: null, externalSource: null, stage: "NEW", createdAt: { gte: welcomeSince } },
    orderBy: { createdAt: "desc" },
  });
  if (welcome) {
    applied.push(`took the Welcome lead ${welcome.code} (vertical set to Party Orders)`);
    return tx.lead.update({
      where: { id: welcome.id },
      data: { verticalId, verticalTagCode: welcome.verticalTagCode ?? await newTagCode() },
    });
  }

  const created = await tx.lead.create({
    data: {
      code: await newLeadCode(),
      verticalTagCode: await newTagCode(),
      name: text(ev.customer.name) ?? String(ev.customer.phone),
      phone: String(ev.customer.phone),
      email: text(ev.customer.email),
      location: text(ev.customer.address),
      verticalId,
      source: po.test ? `${SOURCE_LABEL} (TEST)` : SOURCE_LABEL,
      externalSource: EXTERNAL_SOURCE,
      externalId: number,
      notes: po.test ? "TEST: made while Shero Party Orders was in Test mode." : null,
      stage: "NEW",
      stageHistory: { create: { stageType: "CRM_STAGE", toStage: "NEW", changedAt: at } },
    },
  });
  applied.push(`lead ${created.code} created`);
  return created;
}

async function systemUserId(tx: Tx): Promise<string> {
  const user = await tx.user.findUnique({ where: { email: SYSTEM_USER_EMAIL }, select: { id: true } });
  if (!user) throw new PartyOrderEventError(`The ordering bot's system user (${SYSTEM_USER_EMAIL}) is missing.`, 500);
  return user.id;
}

async function customerFor(tx: Tx, ev: PartyOrderEvent, verticalId: string, applied: string[]): Promise<string> {
  const phone = normalizePhone(String(ev.customer.phone));
  let customer = await tx.customer.findFirst({ where: { phone: { endsWith: phone } }, orderBy: { updatedAt: "desc" } });
  if (!customer) {
    customer = await tx.customer.create({
      data: {
        name: text(ev.customer.name) ?? String(ev.customer.phone),
        phone: String(ev.customer.phone),
        email: text(ev.customer.email),
        location: text(ev.customer.address),
        pincode: text(ev.customer.pincode),
        customerSince: new Date(),
      },
    });
    applied.push("customer created");
  }
  await tx.customerVertical.upsert({
    where: { customerId_verticalId: { customerId: customer.id, verticalId } },
    update: {},
    create: { customerId: customer.id, verticalId },
  });
  return customer.id;
}

async function orderFor(tx: Tx, ev: PartyOrderEvent, lead: Lead, verticalId: string, applied: string[]): Promise<string | undefined> {
  const po = ev.party_order;
  const status = po.order_status;
  if (!status) return undefined;
  const number = po.number.trim();
  const existing = await tx.order.findUnique({ where: { orderNumber: number } });
  if (existing) {
    if (existing.verticalId !== verticalId) {
      throw new PartyOrderEventError(`Order ${number} exists under another vertical.`, 409);
    }
    if ((ORDER_RANK[status] ?? 0) > (ORDER_RANK[existing.status] ?? 0)) {
      await tx.order.update({ where: { id: existing.id }, data: { status: status as Prisma.OrderUpdateInput["status"] } });
      applied.push(`order ${number} ${existing.status} -> ${status}`);
    }
    return existing.id;
  }
  const customerId = await customerFor(tx, ev, verticalId, applied);
  if (!lead.customerId) {
    await tx.lead.update({ where: { id: lead.id }, data: { customerId } });
    applied.push("lead linked to customer");
  }
  const items = Array.isArray(po.items) ? po.items : [];
  const total = money(po.payment?.amount_paid ?? po.money?.total);
  const testNote = po.test || po.payment?.test ? "TEST - simulated payment, nothing charged. " : "";
  const order = await tx.order.create({
    data: {
      orderNumber: number,
      customerId,
      verticalId,
      deliveryAddress: text(po.where?.address),
      deliveryPincode: text(po.where?.pincode),
      deliveryLatitude: typeof po.where?.latitude === "number" ? po.where.latitude : null,
      deliveryLongitude: typeof po.where?.longitude === "number" ? po.where.longitude : null,
      deliveryDate: day(po.event?.date),
      deliveryTimeSlot: text(po.event?.serving_time),
      status: status as Prisma.OrderCreateInput["status"],
      paymentMode: "PREPAID",
      discountCode: text(po.money?.promo_code),
      discountAmount: money(po.money?.discount),
      deliveryCharge: money(po.money?.delivery_fee),
      amountToCollect: 0,
      subtotal: money(po.money?.dish_total),
      totalAmount: total,
      remarks: `${testNote}Shero Party Orders${po.event?.guests ? `, ${po.event.guests} guests` : ""}${po.where?.kitchen ? `, kitchen ${po.where.kitchen}` : ""}`,
      placedByUserId: await systemUserId(tx),
      lineItems: {
        create: items.map((item) => {
          const quantity = Math.max(1, Math.trunc(Number(item.quantity ?? 1)));
          return {
            name: text(item.name) ?? "Dish",
            sku: text(item.sku),
            quantity,
            rate: money(item.rate),
            amount: item.amount !== undefined ? money(item.amount) : money(item.rate).mul(quantity),
          };
        }),
      },
    },
  });
  applied.push(`order ${number} created (${items.length} items)`);
  return order.id;
}

async function apply(tx: Tx, ev: PartyOrderEvent): Promise<PartyOrderResult> {
  const applied: string[] = [];
  const po = ev.party_order;
  const number = po.number.trim();
  const at = day(ev.occurred_at) ?? new Date();
  const vertical = await tx.vertical.findUnique({ where: { key: VERTICAL_KEY }, select: { id: true } });
  if (!vertical) throw new PartyOrderEventError(`The "${VERTICAL_KEY}" vertical is missing.`, 500);

  let lead = await leadFor(tx, ev, vertical.id, at, applied);
  await activityOnce(tx, lead.id, lead.customerId, "NOTE", `${LINK_TITLE}${number}`,
    [`WhatsApp party order ${number}${po.test ? " (TEST)" : ""}.`, po.event?.type ? `Event: ${po.event.type}` : null,
      po.event?.date ? `Date: ${po.event.date}` : null, po.event?.guests ? `Guests: ${po.event.guests}` : null]
      .filter(Boolean).join("\n"), at, applied);

  // What the customer told the bot (only what they gave; never cleared).
  const data: Prisma.LeadUpdateInput = { lastContactAt: at };
  const history: History[] = [];
  const name = text(ev.customer.name);
  if (name && (!text(lead.name) || normalizePhone(lead.name) === normalizePhone(lead.phone))) data.name = name;
  if (!lead.email && text(ev.customer.email)) data.email = text(ev.customer.email);
  if (!lead.location && text(ev.customer.address)) data.location = text(ev.customer.address);
  if (text(po.event?.type)) data.eventType = text(po.event?.type);
  if (day(po.event?.date)) data.eventDate = day(po.event?.date);
  if (typeof po.event?.guests === "number" && po.event.guests > 0) data.expectedHeadcount = po.event.guests;
  if (text(po.special_instructions)) data.specialRequirements = text(po.special_instructions);

  // The funnel stage.
  const pipeline = text(po.pipeline);
  if (pipeline && pipeline !== lead.gallaboxStageKey) {
    const stage = await tx.pipelineStage.findUnique({ where: { key: pipeline } });
    if (!stage) throw new PartyOrderEventError(`Unknown pipeline stage "${pipeline}".`);
    const eventId = `party:${ev.event_id}`;
    const seen = await tx.leadStageHistory.findUnique({ where: { externalEventId: eventId }, select: { id: true } });
    data.gallaboxStage = { connect: { key: stage.key } };
    data.pipelineStepIndex = stage.sortOrder;
    if (!seen) {
      history.push({ stageType: "EXTERNAL_BOT", fromStage: lead.gallaboxStageKey, toStage: stage.key, changedAt: at, externalEventId: eventId });
    }
    applied.push(`pipeline ${lead.gallaboxStageKey ?? "-"} -> ${stage.key}`);
  }
  // The lead stage: forward only, except a payment (WON) always counts.
  const target = text(po.lead_stage);
  const current = lead.stage as string;
  if (target && target !== current) {
    const forward = (LEAD_RANK[target] ?? 0) > (LEAD_RANK[current] ?? 0);
    if (target === "WON" || (forward && current !== "WON" && current !== "LOST")) {
      data.stage = target as Prisma.LeadUpdateInput["stage"];
      history.push({ stageType: "CRM_STAGE", fromStage: current, toStage: target, changedAt: at });
      applied.push(`stage ${current} -> ${target}`);
    }
  }
  if (history.length) data.stageHistory = { create: history };
  lead = await tx.lead.update({ where: { id: lead.id }, data });

  // Notes on the lead's timeline: each stage once, the quote, the payment, a close.
  if (text(po.stage_label)) {
    await activityOnce(tx, lead.id, lead.customerId, "WHATSAPP", `Party order ${number}: ${po.stage_label}`,
      [po.event?.date ? `Event ${po.event.date}` : null, po.event?.guests ? `${po.event.guests} guests` : null,
        po.money?.total && money(po.money.total).gt(0) ? `Total ${rupees(po.money.total)}` : null,
        po.team?.needs_executive && po.team.reason ? `For an executive: ${po.team.reason}` : null]
        .filter(Boolean).join(" | ") || null, at, applied, po.stage_label ?? undefined);
  }
  if (text(po.quote?.quoted_at)) {
    await activityOnce(tx, lead.id, lead.customerId, "QUOTATION", `Party order ${number}: quote ${rupees(po.money?.total)} (${po.quote?.quoted_at?.slice(0, 16)})`,
      [po.quote?.quoted_by ? `By ${po.quote.quoted_by}` : null, po.quote?.note].filter(Boolean).join("\n") || null, at, applied, "Sent");
  }
  const orderId = await orderFor(tx, ev, lead, vertical.id, applied);
  if (orderId) {
    const paid = po.payment?.amount_paid ?? po.money?.total;
    const test = po.test || po.payment?.test;
    await activityOnce(tx, lead.id, lead.customerId, "ORDER", `Party order ${number} placed - ${rupees(paid)}`,
      [(po.items ?? []).map((i) => `${i.quantity ?? 1} x ${i.name ?? "Dish"}`).join("\n"),
        po.event?.date ? `Event: ${po.event.date}${po.event.serving_time ? ` ${po.event.serving_time}` : ""}` : null,
        po.where?.address ? `To: ${po.where.address}` : null].filter(Boolean).join("\n") || null, at, applied, "Paid");
    await activityOnce(tx, lead.id, lead.customerId, "PAYMENT", `Party order ${number}: paid ${rupees(paid)} online`,
      [test ? "TEST - simulated payment, nothing charged." : null, po.payment?.reference ? `Razorpay ${po.payment.reference}` : null]
        .filter(Boolean).join("\n") || null, at, applied, test ? "Test" : "Paid");
  }
  if (po.closed_at && !orderId && po.lead_stage === "LOST") {
    await activityOnce(tx, lead.id, lead.customerId, "NOTE", `Party order ${number} closed`, text(po.closed_reason), at, applied, "Lost");
  }
  return { success: true, leadId: lead.id, leadCode: lead.code, ...(orderId ? { orderId } : {}), applied };
}

function isUniqueViolation(error: unknown): boolean {
  return error instanceof Prisma.PrismaClientKnownRequestError && error.code === "P2002";
}

export async function processPartyOrderEvent(body: unknown, options: { dryRun?: boolean } = {}): Promise<PartyOrderResult> {
  const ev = parsePartyOrderEvent(body);
  for (let attempt = 1; ; attempt++) {
    try {
      return await prisma.$transaction(async (tx: Tx) => {
        const result = await apply(tx, ev);
        if (options.dryRun) throw new DryRunRollback(result);
        return result;
      }, { maxWait: 10_000, timeout: 30_000 });
    } catch (error) {
      if (error instanceof DryRunRollback) return { ...error.result, dryRun: true };
      // Two sends made the same new lead code at once: try again.
      if (isUniqueViolation(error) && attempt < 3) continue;
      throw error;
    }
  }
}

export async function partyOrdersHealth() {
  const [vertical, user, stages] = await Promise.all([
    prisma.vertical.findUnique({ where: { key: VERTICAL_KEY }, select: { id: true } }),
    prisma.user.findUnique({ where: { email: SYSTEM_USER_EMAIL }, select: { id: true } }),
    prisma.pipelineStage.findMany({
      where: { key: { in: ["newEnquiry", "detailsCaptured", "cuisineSelected", "cartCreated", "notServiceable", "paymentLinkSent", "paymentAbandoned", "converted"] } },
      select: { key: true },
    }),
  ]);
  return {
    success: true,
    integration: "party-orders",
    version: PARTY_ORDERS_INTEGRATION_VERSION,
    vertical: vertical ? VERTICAL_KEY : null,
    systemUser: user ? "present" : null,
    pipelineStages: stages.map((s: { key: string }) => s.key),
  };
}
