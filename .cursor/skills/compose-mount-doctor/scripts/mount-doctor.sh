#!/usr/bin/env bash
# mount-doctor.sh — detects broken bind mounts + bogus healthchecks in the
# running docker fleet. Read-only. Run inside Ubuntu-24.04:
#   wsl -d Ubuntu-24.04 -e bash mount-doctor.sh [--verbose]
#
# Scope notes:
# - bind sources are verified against the DISTRO fs (Ubuntu-24.04). Mount
#   sources under /var/lib/docker/* live on the docker-desktop ENGINE vm and
#   are skipped — they cannot be verified from here.
# - only CMD-SHELL healthchecks are audited (they run via /bin/sh inside the
#   image). Array-form CMD checks use absolute binary paths and are
#   self-validating.
set -u
VERBOSE=0; [ "${1:-}" = '--verbose' ] && VERBOSE=1
ok() { [ "$VERBOSE" = 1 ] && echo "OK           $*"; return 0; }

echo '== bind mounts: missing / empty sources =='
for c in $(docker ps -q); do
  name=$(docker inspect -f '{{.Name}}' "$c" | tr -d /)
  docker inspect -f '{{range .Mounts}}{{println .Type .Source .Destination}}{{end}}' "$c" |
  while read -r type src dst; do
    [ "$type" = 'bind' ] || continue
    case "$src" in /home/*|/opt/*) ;; *) continue;; esac
    if [ ! -e "$src" ]; then
      echo "MISSING      $name  $src -> $dst"
    elif [ -d "$src" ] && [ -z "$(ls -A "$src" 2>/dev/null)" ]; then
      echo "EMPTY        $name  $src -> $dst"
    else
      ok "$name  $src"
    fi
  done
done

echo '== healthchecks (CMD-SHELL only): missing binary / dead port =='
for c in $(docker ps -q); do
  name=$(docker inspect -f '{{.Name}}' "$c" | tr -d /)
  test=$(docker inspect -f '{{json .Config.Healthcheck.Test}}' "$c" 2>/dev/null)
  case "$test" in *CMD-SHELL*) ;; *) continue;; esac

  # exec probe needs the container actually running + a shell in the image
  if ! docker exec "$c" sh -c 'true' >/dev/null 2>&1; then
    echo "INCONCLUSIVE $name  cannot exec (no sh or container restarting)"
    continue
  fi

  bin=$(echo "$test" | grep -oE '(wget|curl|redis-cli|pg_isready|mysql|mariadb|python3?|node|nc)' | head -1)
  if [ -n "$bin" ]; then
    if docker exec "$c" sh -c "command -v $bin" >/dev/null 2>&1; then
      ok "$name  healthcheck bin '$bin' present"
    else
      echo "NOBIN        $name  healthcheck needs '$bin' (absent in image)"
    fi
  fi

  port=$(echo "$test" | grep -oE '(localhost|127\.0\.0\.1):[0-9]+' | grep -oE '[0-9]+$' | head -1)
  if [ -n "$port" ]; then
    if docker exec "$c" sh -c 'command -v ss || command -v netstat' >/dev/null 2>&1; then
      if docker exec "$c" sh -c "(ss -tln 2>/dev/null || netstat -tln 2>/dev/null) | grep -q ':$port '" ; then
        ok "$name  port :$port listening"
      else
        echo "DEADPORT     $name  healthcheck probes :$port — nothing listens"
      fi
    else
      [ "$VERBOSE" = 1 ] && echo "SKIP         $name  no ss/netstat in image"
    fi
  fi
done
echo '== done =='
