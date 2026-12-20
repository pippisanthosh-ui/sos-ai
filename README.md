# SOS

One service: the web page (`universal-ai-tool.html`) is served by the
Python backend at the root URL `/`, and AI calls go to the same server.
No separate frontend deploy needed. No SkillForge branding.

## Deploy on Railway (one service)
1. Push this whole folder to GitHub (the .gitignore keeps secrets out).
2. Railway > New Project > Deploy from GitHub repo. In the service Settings, set **Root Directory = `SOS-App`** (all app files live in that single folder; it uses its own `railway.json` / `Procfile`).
3. Railway > Variables: add `GEMINI_API_KEY` = your Gemini key.
   Optional second AI: add `OPENROUTER_API_KEY` = your OpenRouter key (see below).
   (Optional: `ALLOWED_ORIGINS` = your app's address.)
4. Railway > Settings > Networking > Generate Domain.
5. Open the generated https link — the Universal AI Tool opens directly.
   Test the API at `/docs` (Swagger) or `/api/status`.

Never write the key in code or in the HTML file.

## Local run
```
pip install -r requirements.txt
# Paste your key into SOS-App/.env  (GEMINI_API_KEY=...)
# Optional second AI: OPENROUTER_API_KEY=...  (line is already in .env)
uvicorn backend.main:app --port 8000
```
Open http://localhost:8000

## Second AI (OpenRouter, optional)
Gemini is the first AI. OpenRouter is the backup AI. If Gemini gives no
answer, the server asks OpenRouter, then Ollama.
1. Make a key at https://openrouter.ai/keys (free account).
2. Local: paste it in `SOS-App/.env` after `OPENROUTER_API_KEY=`.
   Railway: add `OPENROUTER_API_KEY` in Variables.
3. Default model is `openrouter/free` (picks a free model). You can set
   `OPENROUTER_MODEL` to any model ID from https://openrouter.ai/models.

## Features
- AI chat (Gemini server-side, default model `gemini-3.1-flash-lite`; fallback AI on OpenRouter; graceful message until a valid key is set)
- Reply actions: Copy the answer, or Listen to it read aloud (browser speech)
- App/website scaffold generator ("build a website…" in chat)
- Health helper: symptom triage, budget hospital finder, Call 108 emergency
- Lab report checker: upload PDF/photo of a report (needs GEMINI_API_KEY)
- Developer key generator (local key maker in the page)
- Animated, modern interface (message fade-in, typing dots, ambient background; respects reduced-motion settings)
