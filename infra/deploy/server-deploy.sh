#!/usr/bin/env bash
set -Eeuo pipefail

if [[ $# -lt 2 || $# -gt 3 ]]; then
  echo "usage: server-deploy.sh RELEASE_ID ARCHIVE [--skip-database-tasks]" >&2
  exit 2
fi

release_id="$1"
archive="$2"
skip_database_tasks="false"
if [[ "${3:-}" == "--skip-database-tasks" ]]; then
  skip_database_tasks="true"
elif [[ -n "${3:-}" ]]; then
  echo "unknown option: $3" >&2
  exit 2
fi
root_dir="/opt/bacoach"
release_dir="$root_dir/releases/$release_id"
current_link="$root_dir/current"
previous_target=""
push_was_active="false"
chat_reminders_were_active="false"
deploy_env_file=""
if systemctl is-active --quiet bacoach-pa-push.service; then
  push_was_active="true"
fi
if systemctl is-active --quiet bacoach-pa-chat-reminders.service; then
  chat_reminders_were_active="true"
fi

if [[ ! "$release_id" =~ ^[0-9]{8}T[0-9]{6}Z$ ]]; then
  echo "invalid release id: $release_id" >&2
  exit 2
fi
if [[ ! -f "$archive" ]]; then
  echo "archive not found: $archive" >&2
  exit 2
fi
if [[ -e "$release_dir" ]]; then
  echo "release already exists: $release_dir" >&2
  exit 2
fi

if [[ -L "$current_link" ]]; then
  previous_target="$(readlink -f "$current_link")"
fi

rollback() {
  local status=$?
  if [[ -n "$deploy_env_file" ]]; then
    rm -f "$deploy_env_file"
  fi
  if [[ $status -ne 0 && -n "$previous_target" && -d "$previous_target" ]]; then
    echo "deployment failed; restoring $previous_target" >&2
    if [[ "$push_was_active" == "true" ]]; then
      systemctl stop bacoach-pa-push.service || true
    fi
    if [[ "$chat_reminders_were_active" == "true" ]]; then
      systemctl stop bacoach-pa-chat-reminders.service || true
    fi
    ln -sfn "$previous_target" "$current_link"
    systemctl restart bacoach-backend.service bacoach-frontend.service || true
    if [[ "$push_was_active" == "true" && -f "$previous_target/backend/scripts/pa_push_worker.py" ]]; then
      systemctl start bacoach-pa-push.service || true
    fi
    if [[ "$chat_reminders_were_active" == "true" && -f "$previous_target/backend/scripts/pa_chat_reminder_worker.py" ]]; then
      systemctl start bacoach-pa-chat-reminders.service || true
    fi
  fi
  exit "$status"
}
trap rollback EXIT

install -d -m 0750 -o bacoach -g bacoach "$release_dir"
tar -xzf "$archive" -C "$release_dir"
chown -R bacoach:bacoach "$release_dir"

# Settings such as GOAL_CARD_UI_ENABLED and the KNOWLEDGE_* options live in
# backend/.env, which is not in the archive. Carry it forward (resolved to the
# real file) or the new release silently runs on code defaults.
if [[ -n "$previous_target" && -e "$previous_target/backend/.env" ]]; then
  ln -s "$(readlink -f "$previous_target/backend/.env")" "$release_dir/backend/.env"
  chown -h bacoach:bacoach "$release_dir/backend/.env"
fi

echo "creating backend virtual environment"
runuser -u bacoach -- python3 -m venv "$release_dir/backend/.venv"
runuser -u bacoach -- env \
  PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple \
  "$release_dir/backend/.venv/bin/python" -m pip install \
  --disable-pip-version-check --no-cache-dir \
  -r "$release_dir/backend/requirements.txt"

# A release without backend/.env runs on code defaults, which silently turns
# the PA goal card off (this happened 2026-11-18 20:10 to 11-19 17:41). Load the
# release's real settings the way the service does and refuse to switch if the
# card feature is off. Set ALLOW_GOAL_CARD_UI_DISABLED=1 to turn it off on purpose.
check_card_settings() {
  local backend="$1"
  if [[ "${ALLOW_GOAL_CARD_UI_DISABLED:-}" == "1" ]]; then
    echo "goal card settings check skipped (ALLOW_GOAL_CARD_UI_DISABLED=1)"
    return 0
  fi
  [[ -e "$backend/.env" ]] || { echo "release has no backend/.env; the PA goal card would be off" >&2; return 1; }
  (
    set -a
    source <(sed 's/\r$//' /etc/bacoach/backend.env)
    if [[ -f /etc/bacoach/workbench-safety.env ]]; then source /etc/bacoach/workbench-safety.env; fi
    set +a
    cd "$backend"
    .venv/bin/python -c 'from app.config import get_settings
assert get_settings().goal_card_ui_enabled, "GOAL_CARD_UI_ENABLED is off for this release"
print("goal card UI enabled for this release")'
  )
}
check_card_settings "$release_dir/backend"

echo "installing and building frontend"
runuser -u bacoach -- bash -lc "cd '$release_dir/frontend' && NPM_CONFIG_REGISTRY=https://registry.npmmirror.com /usr/local/bin/npm ci && NEXT_TELEMETRY_DISABLED=1 /usr/local/bin/npm run build && NPM_CONFIG_REGISTRY=https://registry.npmmirror.com /usr/local/bin/npm prune --omit=dev"

if [[ "$skip_database_tasks" == "true" ]]; then
  echo "skipping database migrations and knowledge import (code-only release)"
else
  echo "running idempotent app-owned schema migrations"
  # The backend env file is intentionally root-only because it contains provider
  # credentials. Give the deployment user a short-lived, mode-0600 copy only for
  # these app-owned migration/import commands, then remove it before cutover.
  deploy_env_file="$release_dir/.deploy-backend.env"
  install -o bacoach -g bacoach -m 0600 /etc/bacoach/backend.env "$deploy_env_file"
  runuser -u bacoach -- bash -lc "set -a; source <(sed 's/\r$//' '$deploy_env_file'); set +a; cd '$release_dir/backend' && PYTHONPATH='$release_dir/backend' .venv/bin/python scripts/add_latency_telemetry.py"

  echo "importing curated shared knowledge base"
  runuser -u bacoach -- bash -lc "set -a; source <(sed 's/\r$//' '$deploy_env_file'); set +a; cd '$release_dir/backend' && PYTHONPATH='$release_dir/backend' .venv/bin/python scripts/import_project_knowledge.py"
  rm -f "$deploy_env_file"
  deploy_env_file=""
fi

# Never leave the reminder worker running against the previous release after
# the API switches. Do not enable an unconfigured/new worker automatically.
if [[ "$push_was_active" == "true" ]]; then
  systemctl stop bacoach-pa-push.service
fi
if [[ "$chat_reminders_were_active" == "true" ]]; then
  systemctl stop bacoach-pa-chat-reminders.service
fi
ln -sfn "$release_dir" "$current_link"
systemctl daemon-reload
systemctl restart bacoach-backend.service

for _ in {1..30}; do
  if curl --fail --silent --show-error http://127.0.0.1:8000/health >/dev/null; then
    break
  fi
  sleep 1
done
curl --fail --silent --show-error http://127.0.0.1:8000/health >/dev/null

systemctl restart bacoach-frontend.service
for _ in {1..30}; do
  if curl --fail --silent --show-error http://127.0.0.1:3000/ >/dev/null; then
    break
  fi
  sleep 1
done
curl --fail --silent --show-error http://127.0.0.1:3000/ >/dev/null

if [[ "$push_was_active" == "true" ]]; then
  systemctl restart bacoach-pa-push.service
  sleep 2
  systemctl is-active --quiet bacoach-pa-push.service
fi
if [[ "$chat_reminders_were_active" == "true" ]]; then
  systemctl restart bacoach-pa-chat-reminders.service
  sleep 2
  systemctl is-active --quiet bacoach-pa-chat-reminders.service
fi

trap - EXIT
rm -f "$archive"
echo "deployed $release_id"
