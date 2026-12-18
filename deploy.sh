#!/bin/bash
set -e
cd /home/ubuntu/leadfinder
# Pulls the branch that is currently checked out (fast-forward only)
git pull --ff-only
docker compose up -d --build
docker image prune -f >/dev/null
# The container can take a while to start: try the health check for up to 30 seconds
for i in $(seq 1 15); do
  if curl -fsS http://127.0.0.1:8010/healthz; then echo; exit 0; fi
  sleep 2
done
echo "LeadFinder did not answer /healthz within 30 seconds"
docker compose ps -a
docker compose logs --tail 60
exit 1
