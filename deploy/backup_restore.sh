#!/usr/bin/env bash
# Backup and restore helper for Tomato Live PostgreSQL volumes (eval & demo).
# Uses PostgreSQL custom format (`pg_dump -Fc` / `pg_restore --clean --if-exists`).
#
# Usage:
#   ./deploy/backup_restore.sh backup eval
#   ./deploy/backup_restore.sh backup demo
#   ./deploy/backup_restore.sh restore eval /path/to/eval-20261224T120000Z.dump

set -euo pipefail

ACTION="${1:?Usage: $0 <backup|restore> <eval|demo> [dump_file]}"
STACK="${2:?Usage: $0 <backup|restore> <eval|demo> [dump_file]}"
DUMP_FILE="${3:-}"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKUP_DIR="${REPO_ROOT}/backups"

case "${STACK}" in
  eval)
    COMPOSE_FILE="${REPO_ROOT}/deploy/docker-compose.eval.yml"
    ENV_FILE="${REPO_ROOT}/deploy/.env.eval"
    DEFAULT_USER="tomato_eval"
    DEFAULT_DB="tomato_eval"
    ;;
  demo)
    COMPOSE_FILE="${REPO_ROOT}/deploy/docker-compose.demo.yml"
    ENV_FILE="${REPO_ROOT}/deploy/.env.demo"
    DEFAULT_USER="tomato_demo"
    DEFAULT_DB="tomato_demo"
    ;;
  *)
    echo "ERROR: stack must be 'eval' or 'demo'" >&2
    exit 1
    ;;
esac

DB_USER="$(grep -E '^POSTGRES_USER=' "${ENV_FILE}" | cut -d= -f2- || echo "${DEFAULT_USER}")"
DB_NAME="$(grep -E '^POSTGRES_DB=' "${ENV_FILE}" | cut -d= -f2- || echo "${DEFAULT_DB}")"

if [[ "${ACTION}" == "backup" ]]; then
  mkdir -p "${BACKUP_DIR}"
  chmod 700 "${BACKUP_DIR}"
  TS="$(date -u +%Y%m%dT%H%M%SZ)"
  OUT="${BACKUP_DIR}/${STACK}-${TS}.dump"
  docker compose -f "${COMPOSE_FILE}" --env-file "${ENV_FILE}" exec -T postgres \
    pg_dump -U "${DB_USER}" -d "${DB_NAME}" -Fc > "${OUT}"
  chmod 600 "${OUT}"
  echo "Backup written to ${OUT} ($(du -h "${OUT}" | cut -f1))"
elif [[ "${ACTION}" == "restore" ]]; then
  if [[ -z "${DUMP_FILE}" || ! -f "${DUMP_FILE}" ]]; then
    echo "ERROR: Provide an existing dump file path to restore." >&2
    exit 1
  fi
  echo "Restoring ${DUMP_FILE} into ${STACK} (${DB_NAME})..."
  docker compose -f "${COMPOSE_FILE}" --env-file "${ENV_FILE}" exec -T postgres \
    pg_restore -U "${DB_USER}" -d "${DB_NAME}" --clean --if-exists --no-owner < "${DUMP_FILE}"
  echo "Restore complete. Verify with alembic current and ./deploy/verify_health.sh."
else
  echo "ERROR: action must be 'backup' or 'restore'" >&2
  exit 1
fi
