#!/usr/bin/env bash
set -euo pipefail
export APP_HOST=mergen.134-76-19-184.sslip.io
export LEGACY_IP=134.76.19.184
export PUBLIC_URL="https://$APP_HOST"
export LOW_MEMORY_INFERENCE=true
export NEXT_TELEMETRY_DISABLED=1
exec bash "$(dirname "$0")/deploy.sh"
