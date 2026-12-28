#!/usr/bin/env bash
# A Neo4j of this repository's own, for the view of the central graph (services/neo4j_view.py).
#
#   scripts/neo4j_local.sh start     start it and say what to put into app/.env
#   scripts/neo4j_local.sh stop      stop it
#   scripts/neo4j_local.sh status    whether it runs
#
# It uses the installed neo4j program (brew install neo4j) with a data folder and ports of its own: bolt on 7688 and
# the browser on http://127.0.0.1:7475. The default instance of the machine on 7687 is never started or read, so the
# databases of other projects stay as they are. It listens on this machine only and asks for no password.
set -u
cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1
HOME_DIR=${NEURALMESH_NEO4J_HOME:-$(pwd -P)/.neuralmesh/neo4j}
BOLT=${NEURALMESH_NEO4J_BOLT_PORT:-7688}
HTTP=${NEURALMESH_NEO4J_HTTP_PORT:-7475}
PROGRAM=${NEURALMESH_NEO4J_BIN:-neo4j}
export NEO4J_CONF="$HOME_DIR/conf"

pid_on() { lsof -nP -iTCP:"$1" -sTCP:LISTEN -t 2>/dev/null | head -1; }
ours() { local pid; pid=$(cat "$HOME_DIR/run/neo4j.pid" 2>/dev/null) && [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; }

write_conf() {
  mkdir -p "$HOME_DIR"/{conf,data,logs,run,plugins,import}
  cat > "$HOME_DIR/conf/neo4j.conf" <<CONF
server.directories.data=$HOME_DIR/data
server.directories.logs=$HOME_DIR/logs
server.directories.run=$HOME_DIR/run
server.directories.plugins=$HOME_DIR/plugins
server.directories.import=$HOME_DIR/import
server.default_listen_address=127.0.0.1
server.bolt.listen_address=127.0.0.1:$BOLT
server.http.listen_address=127.0.0.1:$HTTP
server.https.enabled=false
dbms.security.auth_enabled=false
dbms.usage_report.enabled=false
server.memory.heap.initial_size=512m
server.memory.heap.max_size=1g
server.memory.pagecache.size=256m
CONF
}

case "${1:-}" in
  start)
    command -v "$PROGRAM" >/dev/null || { echo "neo4j is not installed. On a Mac: brew install neo4j"; exit 1; }
    if ours; then echo "Neo4j of this repository runs already on $BOLT"; exit 0; fi
    for port in "$BOLT" "$HTTP"; do
      [ -z "$(pid_on "$port")" ] || { echo "Port $port is taken by another program (pid $(pid_on "$port")). Set NEURALMESH_NEO4J_BOLT_PORT and NEURALMESH_NEO4J_HTTP_PORT to free ones."; exit 1; }
    done
    write_conf
    "$PROGRAM" start >/dev/null || { echo "Neo4j did not start. See $HOME_DIR/logs"; exit 1; }
    for _ in $(seq 60); do [ -n "$(pid_on "$BOLT")" ] && break; sleep 1; done
    [ -n "$(pid_on "$BOLT")" ] || { echo "Neo4j does not answer on $BOLT yet. See $HOME_DIR/logs"; exit 1; }
    echo "Neo4j runs on bolt://127.0.0.1:$BOLT, its browser on http://127.0.0.1:$HTTP"
    echo "In app/.env: NEURALMESH_NEO4J_URL=bolt://127.0.0.1:$BOLT, then start the API again" ;;
  stop)
    if ours; then "$PROGRAM" stop; else echo "Neo4j of this repository does not run"; fi ;;
  status)
    if ours; then echo "runs on $BOLT (pid $(cat "$HOME_DIR/run/neo4j.pid"))"; else echo "does not run"; fi ;;
  *) sed -n '2,12p' "$0"; exit 1 ;;
esac
