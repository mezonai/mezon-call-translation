#!/bin/bash
# ==============================================================================
# Download the Silero VAD v6.3 ONNX model used by the batch STT service.
# Source: https://github.com/snakers4/silero-vad (tag v6.3)
# The file is pinned to that tag and checked against a SHA-256.
# ==============================================================================

set -e

CYAN='\033[96m'
GREEN='\033[92m'
RED='\033[91m'
NC='\033[0m'

print_info()    { echo -e "${CYAN}ℹ️  $1${NC}"; }
print_success() { echo -e "${GREEN}✅ $1${NC}"; }
print_error()   { echo -e "${RED}❌ $1${NC}"; }

VERSION="v6.3"
URL="https://raw.githubusercontent.com/snakers4/silero-vad/$VERSION/src/silero_vad/data/silero_vad.onnx"
SHA256="f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31"
FILENAME="silero_vad.onnx"
OUTPUT_DIR="models/silero-vad"
FORCE=false

show_help() {
    cat << EOF
Download the Silero VAD $VERSION ONNX model for the batch STT service.

USAGE:
    ./scripts/download-silero-vad-model.sh [options]

OPTIONS:
    -o, --output <path>  Target directory (default: models/silero-vad)
    -f, --force          Download again even if the file exists
    -h, --help           Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case $1 in
        -o|--output)
            if [ -z "${2:-}" ]; then
                print_error "$1 requires a directory path."
                exit 1
            fi
            OUTPUT_DIR="$2"
            shift 2
            ;;
        -f|--force) FORCE=true; shift ;;
        -h|--help) show_help; exit 0 ;;
        *) print_error "Unknown option: $1"; show_help; exit 1 ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
if [[ "$OUTPUT_DIR" != /* ]]; then
    TARGET_DIR="$PROJECT_ROOT/$OUTPUT_DIR"
else
    TARGET_DIR="$OUTPUT_DIR"
fi
DEST="$TARGET_DIR/$FILENAME"

sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | cut -d' ' -f1
    else
        shasum -a 256 "$1" | cut -d' ' -f1
    fi
}

if [ -f "$DEST" ] && [ "$FORCE" = false ]; then
    if [ "$(sha256_of "$DEST")" = "$SHA256" ]; then
        print_success "Exists: $DEST"
        exit 0
    fi
    print_info "$DEST does not match Silero VAD $VERSION, downloading it again."
fi

mkdir -p "$TARGET_DIR"
TMP="$DEST.part"
trap 'rm -f "$TMP"' EXIT

print_info "Downloading Silero VAD $VERSION to $DEST"
if command -v curl >/dev/null 2>&1; then
    curl -f -L -# "$URL" -o "$TMP"
elif command -v wget >/dev/null 2>&1; then
    wget -q --show-progress "$URL" -O "$TMP"
else
    print_error "Neither curl nor wget found."
    exit 1
fi

if [ "$(sha256_of "$TMP")" != "$SHA256" ]; then
    print_error "SHA-256 mismatch for the downloaded file, it was discarded."
    exit 1
fi

mv "$TMP" "$DEST"
print_success "Silero VAD $VERSION is ready: $DEST"
