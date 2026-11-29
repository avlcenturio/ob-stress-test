#!/bin/sh
# Ozone Attestation container start-up.
#   default         the web app (and runner) on port 8089, as before
#   OB_SMOKE_PROFILE=<profile>   also run a smoke test of that profile once the app is up (e.g. after a redeployment);
#                                it appears in Recent runs like any other run
#   OB_MODE=agent   no web app: work as an agent of a central Ozone Attestation (OB_AGENT_SERVER, OB_AGENT_TOKEN,
#                   OB_AGENT_NAME; OB_SMOKE_PROFILE asks the central app for a smoke test when the agent starts)
#   OB_MODE=smoke   run one smoke test of OB_SMOKE_PROFILE and exit with its result (0 passed, 1 failed, 2 error)
set -e
case "${OB_MODE:-web}" in
  agent) exec python /app/attest.py agent ;;     # settings from OB_AGENT_* variables
  smoke) exec python /app/attest.py smoke --duration "${OB_SMOKE_DURATION:-30s}" --users "${OB_SMOKE_USERS:-2}" ;;
esac
if [ -n "${OB_SMOKE_PROFILE:-}" ]; then
  (
    i=0
    until python /app/healthcheck.py >/dev/null 2>&1; do
      i=$((i + 1)); [ "$i" -gt 60 ] && { echo "[smoke] the app didn't start; smoke test skipped"; exit 0; }; sleep 2
    done
    echo "[smoke] running a smoke test of '${OB_SMOKE_PROFILE}' after start-up"
    OB_STARTED_BY_USER="after deployment" python /app/attest.py smoke --profile "$OB_SMOKE_PROFILE" \
      --duration "${OB_SMOKE_DURATION:-30s}" --users "${OB_SMOKE_USERS:-2}" --json /data/last-smoke.json \
      && echo "[smoke] passed" || echo "[smoke] did not pass: see Recent runs"
  ) &
fi
exec locust -f /app/locustfile.py "$@"
