# Instructions for AI agents

Before doing anything in this repository, read **`memory-doc/README.md`** and then
**`memory-doc/09-rules-for-ai-agents.md`**. They hold the project's servers, deploy steps,
integrations, current state, open items and the rules you must follow.

`memory-doc/` is local to the owner's machine (git-ignored; this repo is public). If it is
missing, ask the owner before touching production.

Non-negotiable, even without memory-doc:
- Never print, commit or paste secrets (.env values, keys, tokens, passwords, .pem contents).
- Never deploy, delete data, rotate keys or flip live switches without the owner's explicit OK.
- Work on branch `feat/coupons`; fetch before committing; commit or push only when asked.
