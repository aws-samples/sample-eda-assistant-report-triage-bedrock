#!/usr/bin/env bash
#
# ChipAssist — environment setup
# Creates an isolated virtual environment and installs all dependencies.
#
# Usage:
#   chmod +x setup.sh
#   ./setup.sh
#
# Works in Linux/macOS bash and Git Bash on Windows (handles both
# .venv/bin and .venv/Scripts activation layouts).

set -euo pipefail

PROJECT_NAME="chipassist"
VENV_DIR=".venv"

echo "==> ChipAssist environment setup"

# --- 1. Pick a Python interpreter (prefer python3) ---
if command -v python3 >/dev/null 2>&1; then
    PY=python3
elif command -v python >/dev/null 2>&1; then
    PY=python
else
    echo "ERROR: Python not found. Install Python 3.9+ and retry." >&2
    exit 1
fi

echo "==> Using interpreter: $($PY --version 2>&1)"

# --- 2. Create the virtual environment ---
if [ ! -d "$VENV_DIR" ]; then
    echo "==> Creating virtual environment in $VENV_DIR"
    "$PY" -m venv "$VENV_DIR"
else
    echo "==> Virtual environment already exists, reusing $VENV_DIR"
fi

# --- 3. Activate it (handle both layouts) ---
if [ -f "$VENV_DIR/bin/activate" ]; then
    # Linux / macOS
    # shellcheck disable=SC1091
    source "$VENV_DIR/bin/activate"
elif [ -f "$VENV_DIR/Scripts/activate" ]; then
    # Git Bash on Windows
    # shellcheck disable=SC1091
    source "$VENV_DIR/Scripts/activate"
else
    echo "ERROR: Could not find the venv activate script." >&2
    exit 1
fi

echo "==> Virtual environment activated: $VIRTUAL_ENV"

# --- 4. Upgrade pip and install dependencies ---
echo "==> Upgrading pip"
python -m pip install --upgrade pip

if [ -f "requirements.txt" ]; then
    echo "==> Installing from requirements.txt"
    pip install -r requirements.txt
else
    echo "==> requirements.txt not found; installing core packages directly"
    pip install boto3 streamlit langchain langchain-aws langchain-community
fi

# --- 5. Freeze the resolved versions ---
echo "==> Freezing resolved dependency versions to requirements.lock.txt"
pip freeze > requirements.lock.txt

# --- 6. Sanity check ---
echo "==> Verifying imports"
python -c "import boto3, streamlit, langchain; print('boto3', boto3.__version__, '| streamlit', streamlit.__version__, '| langchain', langchain.__version__)"

echo ""
echo "==> Done. Activate the environment in new shells with:"
if [ -f "$VENV_DIR/bin/activate" ]; then
    echo "      source $VENV_DIR/bin/activate"
else
    echo "      source $VENV_DIR/Scripts/activate"
fi
echo "==> Then run the app with:  streamlit run app.py"
