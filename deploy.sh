#!/bin/bash
set -e
cd /home/ubuntu/leadfinder
# Pulls the branch that is currently checked out (fast-forward only)
git pull --ff-only
docker compose up -d --build
docker image prune -f >/dev/null
sleep 3
curl -fsS http://127.0.0.1:8010/healthz && echo
