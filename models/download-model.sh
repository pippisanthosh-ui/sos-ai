#!/usr/bin/env bash
# SOS - download the offline AI model (Ollama gemma2:2b, ~1.6 GB, internet needed once)
set -e
if command -v ollama >/dev/null 2>&1; then
  echo "Ollama found. Downloading model gemma2:2b (this can take a few minutes)..."
  ollama pull gemma2:2b
  echo "Model ready. Start the SOS backend - offline AI will work without any API key."
else
  echo "Ollama is not installed yet. Install it from https://ollama.com/download then run this script again."
fi
