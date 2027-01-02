#!/usr/bin/env bash
set -euo pipefail

export TENANT_USER_ID="${TENANT_USER_ID:-default}"
echo "[cloud-entrypoint] Starting MCT container for tenant: ${TENANT_USER_ID}"

CREDENTIAL_ENCRYPTION_KEY_STRIPPED="${CREDENTIAL_ENCRYPTION_KEY:-}"
CREDENTIAL_ENCRYPTION_KEY_STRIPPED="${CREDENTIAL_ENCRYPTION_KEY_STRIPPED//[[:space:]]/}"
if [[ -z "${CREDENTIAL_ENCRYPTION_KEY_STRIPPED}" && "${ALLOW_UNENCRYPTED_CREDENTIALS:-false}" != "true" ]]; then
  echo "[cloud-entrypoint] ERROR: CREDENTIAL_ENCRYPTION_KEY is not set for tenant '${TENANT_USER_ID}'." >&2
  echo "[cloud-entrypoint] Inject a persistent per-tenant Fernet key via AWS SSM (/mct/tenants/${TENANT_USER_ID}/credential_encryption_key) or GCP Secret Manager (mct-tenant-${TENANT_USER_ID}-credential-encryption-key), or set ALLOW_UNENCRYPTED_CREDENTIALS=true for non-production." >&2
  exit 1
fi

if [[ -n "${INTERACTIVE_BROKERS__HOST:-}" ]]; then
  echo "[cloud-entrypoint] IBKR gateway configured: host=${INTERACTIVE_BROKERS__HOST} port=${INTERACTIVE_BROKERS__PORT:-4002} mode=${INTERACTIVE_BROKERS__TRADING_MODE:-paper} managed_sidecar=${INTERACTIVE_BROKERS__MANAGED_SIDECAR:-false}"
fi

if [[ "${SKIP_MIGRATIONS:-false}" != "true" ]]; then
  echo "[cloud-entrypoint] Applying database migrations..."
  alembic upgrade head
fi

exec python main.py "$@"
