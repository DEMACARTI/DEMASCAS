#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
# DEMASCAS — Run Script
#
# Starts the stack (Linux):
#   1. Ollama                     (localhost:11434) — text, tools and vision in one model
#   2. Python tool micro-service  (localhost:5001)
#   3. Rust daemon                (audio → whisper.cpp → LLM → TTS)
#
# The Rust daemon runs in the foreground; Ctrl-C stops all processes.
#
# Usage:
#   chmod +x scripts/run.sh
#   ./scripts/run.sh
# ═══════════════════════════════════════════════════════════════════
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_ROOT"

DAEMON_BIN="daemon-rs/target/release/demascas_daemon"
TOOL_SERVER="server/tool_server.py"
VENV_DIR="$(cd "$PROJECT_ROOT/.." && pwd)/venv"

# Local dependencies (portaudio, xdotool, xclip)
LOCAL_DEPS="$(cd "$PROJECT_ROOT/.." && pwd)/local_portaudio"
if [ -d "$LOCAL_DEPS/bin" ]; then
    export PATH="$LOCAL_DEPS/bin:$PATH"
fi
if [ -d "$LOCAL_DEPS/lib" ]; then
    export LD_LIBRARY_PATH="$LOCAL_DEPS/lib:${LD_LIBRARY_PATH:-}"
fi

# The bundled ALSA in local_portaudio has no PipeWire plugin, so PortAudio
# falls back to raw hw: devices that reject 16/24 kHz. Use the system plugins.
if [ "$(uname)" = "Linux" ] && [ -z "${ALSA_PLUGIN_DIR:-}" ]; then
    for d in /usr/lib/x86_64-linux-gnu/alsa-lib /usr/lib/aarch64-linux-gnu/alsa-lib /usr/lib/alsa-lib; do
        if [ -f "$d/libasound_module_pcm_pipewire.so" ] || [ -f "$d/libasound_module_pcm_pulse.so" ]; then
            export ALSA_PLUGIN_DIR="$d"
            break
        fi
    done
fi

# LLM configuration
OLLAMA_MODEL="${DEMASCAS_LLM_MODEL:-qwen3.5:9b}"   # text, tools and vision in one model (also the troubleshooter / planner / advisor)
CODE_MODEL="${DEMASCAS_CODE_MODEL:-qwen3-coder:30b}"   # assignment mode + the `code` role (loaded on demand through the slot)
OLLAMA_PORT=11434

# ── Logs (the troubleshooter reads them: core/doctor/selfcheck.py) ───

LOG_DIR="${DEMASCAS_HOME:-$HOME/.demascas}/logs"
mkdir -p "$LOG_DIR"
rotate_log() {  # keep 5 × 20 MB
    local f="$LOG_DIR/$1"
    if [ -f "$f" ] && [ "$(stat -c %s "$f" 2>/dev/null || echo 0)" -gt 20971520 ]; then
        for i in 4 3 2 1; do [ -f "$f.$i" ] && mv -f "$f.$i" "$f.$((i + 1))"; done
        mv -f "$f" "$f.1"
    fi
}
# Show each line as before, and append it with a timestamp to the log
log_to() {
    local f="$LOG_DIR/$1" line
    while IFS= read -r line; do
        printf '%s\n' "$line"
        printf '%(%Y-%m-%d %H:%M:%S)T %s\n' -1 "$line" >> "$f"
    done
}

# ── Track PIDs for cleanup ──────────────────────────────────────────

PIDS=()
STARTED_TOOLS=0

cleanup() {
    echo ""
    echo "[*] Stopping all DEMASCAS processes..."
    for pid in "${PIDS[@]}"; do
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            kill "$pid" 2>/dev/null || true
        fi
    done
    if [ "$STARTED_TOOLS" = 1 ]; then  # the supervisor's child
        pkill -f "python $TOOL_SERVER" 2>/dev/null || true
    fi
    for pid in "${PIDS[@]}"; do
        if [ -n "$pid" ]; then
            wait "$pid" 2>/dev/null || true
        fi
    done
    echo "[*] Done."
}
trap cleanup EXIT INT TERM HUP

# ── Preflight checks ────────────────────────────────────────────────

if [ ! -f "$DAEMON_BIN" ]; then
    echo "❌  Daemon not built.  Run first:"
    echo "    ./scripts/build.sh"
    exit 1
fi

if [ ! -f "$TOOL_SERVER" ]; then
    echo "❌  Tool server not found at $TOOL_SERVER"
    exit 1
fi

# ── Activate Python venv ────────────────────────────────────────────

if [ -f "$VENV_DIR/bin/activate" ]; then
    source "$VENV_DIR/bin/activate"
fi

# Search engines and optional Google API keys (~/.demascas/config.json) are read by core/research.py itself.

# ── 1. Ollama ─────────────────────────────────────────────────────

# Linux with Ollama
echo "[*] Checking Ollama..."
if ! command -v ollama &>/dev/null; then
    echo "[*] Installing Ollama..."
    curl -fsSL https://ollama.com/install.sh | sh
fi

# Start Ollama server if not running
if ! curl -s "http://127.0.0.1:${OLLAMA_PORT}/api/tags" > /dev/null 2>&1; then
    echo "[*] Starting Ollama server (localhost:${OLLAMA_PORT})..."
    ollama serve &
    OLLAMA_PID=$!
    PIDS+=($OLLAMA_PID)
    echo "    PID: $OLLAMA_PID"

    echo "[*] Waiting for Ollama server..."
    for i in $(seq 1 15); do
        if curl -s "http://127.0.0.1:${OLLAMA_PORT}/api/tags" > /dev/null 2>&1; then
            echo "[✓] Ollama server ready."
            break
        fi
        if [ "$i" -eq 15 ]; then
            echo "❌  Ollama server failed to start."
            exit 1
        fi
        sleep 1
    done
else
    echo "[✓] Ollama server already running."
fi

# Check or load model
echo "[*] Checking Ollama model: $OLLAMA_MODEL..."
if ollama list 2>/dev/null | grep -q "$OLLAMA_MODEL"; then
    echo "     Model $OLLAMA_MODEL ✓"
else
    echo "[*] Pulling $OLLAMA_MODEL (this may take a while)..."
    ollama pull "$OLLAMA_MODEL"
fi

export DEMASCAS_LLM_ENDPOINT="http://127.0.0.1:${OLLAMA_PORT}"
export DEMASCAS_LLM_MODEL="$OLLAMA_MODEL"
export DEMASCAS_VLM_MODEL="$OLLAMA_MODEL"
export DEMASCAS_VLM_ENDPOINT="http://127.0.0.1:${OLLAMA_PORT}"
echo "[✓] Ollama endpoint: $DEMASCAS_LLM_ENDPOINT (Model: $OLLAMA_MODEL)"

# Assignment mode writes code with a dedicated coder model (optional)
export DEMASCAS_CODE_MODEL="$CODE_MODEL"
if ollama list 2>/dev/null | grep -q "$CODE_MODEL"; then
    echo "     Code model $CODE_MODEL ✓"
else
    echo "⚠️   Code model $CODE_MODEL missing — assignment mode can't write code."
    echo "     Install with: ollama pull $CODE_MODEL"
fi

# Export LLM endpoint (or empty if not running)
if [ -z "${DEMASCAS_LLM_ENDPOINT:-}" ]; then
    echo "[*] No LLM endpoint — LLM features disabled"
fi

# ── 3. Start Python tool server ─────────────────────────────────────

if curl -s "http://127.0.0.1:5001/health" | grep -q '"status"' 2>/dev/null; then
    echo "[✓] Tool server already running on localhost:5001 — reusing it."
else
    echo "[*] Starting Python tool server (localhost:5001)..."
    # Supervised: restarted if it crashes (at most 3 times in 10 minutes)
    (
        starts=()
        while true; do
            rotate_log tools.log
            PYTHONUNBUFFERED=1 python "$TOOL_SERVER" 2>&1 | log_to tools.log || true
            now=$(date +%s)
            recent=()
            for t in "${starts[@]}"; do [ $((now - t)) -lt 600 ] && recent+=("$t"); done
            starts=("${recent[@]}" "$now")
            if [ "${#starts[@]}" -gt 3 ]; then
                echo "[!] The tool server keeps crashing — not restarting it again. See $LOG_DIR/tools.log" | log_to tools.log
                break
            fi
            echo "[!] The tool server stopped — restarting it." | log_to tools.log
            sleep 2
        done
    ) &
    TOOL_PID=$!
    PIDS+=($TOOL_PID)
    STARTED_TOOLS=1
    echo "    PID: $TOOL_PID (supervisor; logs in $LOG_DIR)"
fi

# Wait for tool server /health endpoint
echo "[*] Waiting for tool server..."
for i in $(seq 1 15); do
    if curl -s "http://127.0.0.1:5001/health" | grep -q '"status"' 2>/dev/null; then
        echo "[✓] Tool server ready."
        break
    fi
    if [ "$i" -eq 15 ]; then
        echo "❌  Tool server failed to start."
        exit 1
    fi
    sleep 1
done

# ── 4. Start Rust daemon in foreground ──────────────────────────────

echo "[*] Starting Rust daemon..."
echo ""
cd daemon-rs

# sherpa-onnx shared libraries
export LD_LIBRARY_PATH="${PWD}/models/sherpa-onnx/lib:${LD_LIBRARY_PATH:-}"

rotate_log daemon.log
./target/release/demascas_daemon "$@" 2>&1 | log_to daemon.log
