// Shero Party Orders -> the DST CRM (services/partyOrdersEventsService.ts).
// Mounted in app.ts next to the ordering bot's events:
//
//   import partyOrdersEventsRoutes from "./routes/partyOrdersEventsRoutes";
//   app.use("/api/integrations/party-orders", partyOrdersEventsRoutes);
//
// Same token as the ordering bot's events (ORDERING_BOT_TOKEN, header
// x-ordering-bot-token): both are Shero's bots on SMO India's number.
// 422 = an event that can never be applied (the bot does not resend it
// unchanged); anything else that fails is retried by the bot.

import { Request, Response, Router } from "express";
import { verifyOrderingBotAuth } from "../middleware/orderingBotEventsAuthMiddleware";
import { asyncHandler } from "../utils/asyncHandler";
import { PartyOrderEventError, partyOrdersHealth, processPartyOrderEvent } from "../services/partyOrdersEventsService";

const router = Router();

router.get("/health", verifyOrderingBotAuth, asyncHandler(async (_req: Request, res: Response) => {
  res.status(200).json(await partyOrdersHealth());
}));

router.post("/events", verifyOrderingBotAuth, asyncHandler(async (req: Request, res: Response) => {
  try {
    const dryRun = req.query.dry_run === "1" || req.query.dry_run === "true";
    res.status(200).json(await processPartyOrderEvent(req.body, { dryRun }));
  } catch (error) {
    if (error instanceof PartyOrderEventError) {
      res.status(error.statusCode).json({ success: false, message: error.message });
      return;
    }
    throw error;
  }
}));

export default router;
