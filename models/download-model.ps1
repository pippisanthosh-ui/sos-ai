# SOS - download the offline AI model (Ollama gemma2:2b, ~1.6 GB, internet needed once)
if (Get-Command ollama -ErrorAction SilentlyContinue) {
    Write-Host "Ollama found. Downloading model gemma2:2b (this can take a few minutes)..."
    ollama pull gemma2:2b
    Write-Host "Model ready. Start the SOS backend - offline AI will work without any API key."
} else {
    Write-Host "Ollama is not installed yet. Opening the download page - install Ollama, then run this script again."
    Start-Process "https://ollama.com/download"
}
