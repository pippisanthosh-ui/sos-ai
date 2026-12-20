SOS AI MODEL - attached with this zip
=====================================

This app uses TWO possible AI models (backend/main.py already supports both):

1) CLOUD MODEL (recommended, no big download)
   Model: Google Gemini  (default: gemini-3.1-flash-lite)
   Setup: set GEMINI_API_KEY in Railway Variables (or locally before running backend).
          Optional: GEMINI_MODEL=gemini-3.1-flash-lite  (change to any Gemini chat model)
   The model runs on Google's servers - nothing to download (a few MB total app).

2) SECOND CLOUD MODEL (optional backup, no big download)
   Provider: OpenRouter  (default: openrouter/free, picks a free model)
   Setup: set OPENROUTER_API_KEY in Railway Variables (or in SOS-App/.env).
          Get a key at https://openrouter.ai/keys
          Optional: OPENROUTER_MODEL=<any model id from openrouter.ai/models>
   Used when Gemini gives no answer.

3) OFFLINE MODEL (works without any API key, on your own device)
   Model: Ollama gemma2:2b  (~1.6 GB, downloaded ONCE, then works offline)
   Setup: install Ollama from https://ollama.com/download
          then run:  ollama pull gemma2:2b
          (or run download-model.ps1 / download-model.sh in this folder)
          Backend auto-detects Ollama at http://localhost:11434
          (OLLAMA_URL / OLLAMA_MODEL env vars can override).

The 1.6 GB model file itself is NOT inside the zip (it is downloaded by the
command above, once, onto the device that runs Ollama) - everything needed
to fetch and use it is attached here.
