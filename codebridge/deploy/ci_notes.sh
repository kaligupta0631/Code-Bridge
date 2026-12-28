#!/usr/bin/env bash
# GitHub only: show the end of the logs as public notes, because the full log needs a sign-in (deploy-test.yml).
note() { [ -z "$2" ] || echo "::notice title=$1::$(printf '%s' "$2" | tail -c 3800 | sed 's/%/%25/g; s/\r//g' | sed ':a;N;$!ba;s/\n/%0A/g')"; }
if [ ! -f smoke.log ]; then note installation "$(cat setup.log)"; exit; fi
note checks "$(grep -E '^(== |ok|FAIL|All|Some|      )' smoke.log)"
[ ! -f restart.log ] || note restart "$(cat restart.log)"
note jobs "$(sed -n '/^-- jobs/,/^-- services/p' smoke.log)"
note services "$(sed -n '/^-- services/,$p' smoke.log | grep -v -E '\[notice\]|docker-entrypoint|"level":"info"')"
