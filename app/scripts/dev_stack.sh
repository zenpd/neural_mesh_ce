#!/usr/bin/env bash
# Development stack for RPG NeuralMesh: stand-in model, registered nodes, API, MCP gateway and the Vite UI.
# Logs go to app/.neuralmesh/logs. Run from anywhere.
#
#   scripts/dev_stack.sh start            start each part that is not running yet
#   scripts/dev_stack.sh stop             stop every part this repository started, and nothing else
#   scripts/dev_stack.sh status           each port, who listens on it, and the API health
#   scripts/dev_stack.sh restart-node ID  restart one node after its pack changed
#   scripts/dev_stack.sh restart-api      restart the API and the gateway (they cache the node registry at start)
#
# The model policy of the API: NEURALMESH_MODEL_POLICY from the shell, else from app/.env, else the stand-in policy.
# A process belongs to this repository when its working folder is inside it. stop and the restarts kill only those, so
# another project's UI on 5173 or API on 8000 keeps running, and start leaves a port that another folder holds alone and
# says which one. The UI asks for port NEURALMESH_UI_PORT (shell or app/.env, else 5173) and Vite takes the next free
# port when it is taken.
set -u
cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1
APP=$(pwd -P)
REPO=$(cd .. && pwd -P)
SELF="$APP/scripts/dev_stack.sh"
PY=${PYTHON:-../.venv/bin/python}
LOGS=.neuralmesh/logs
ENV_FILE=${NEURALMESH_ENV_FILE-.env}  # the settings file the Python code reads (shared/config.py). Empty: none
env_value() {  # a value of the settings file, read as shared/config.py reads it (python-dotenv). Empty when not set
  [ -n "$ENV_FILE" ] && [ -f "$ENV_FILE" ] || return 0
  "$PY" -c 'import sys; from dotenv import dotenv_values; print((dotenv_values(sys.argv[1]).get(sys.argv[2]) or "").strip())' \
    "$ENV_FILE" "$1" 2>/dev/null
}
if [ -z "${NEURALMESH_MODEL_POLICY:-}" ] && [ -z "$(env_value NEURALMESH_MODEL_POLICY)" ]; then
  export NEURALMESH_MODEL_POLICY=config/model_policy.dev-standin.json
fi
UI_PORT=${NEURALMESH_UI_PORT:-$(env_value NEURALMESH_UI_PORT)}
UI_PORT=${UI_PORT:-5173}

nodes() { "$PY" -c "from shared.registry import node_ids; print(' '.join(node_ids()))"; }
port_of() { "$PY" -c "from shared.registry import node; print(node('$1').port)"; }
listeners() { lsof -nP -iTCP:"$1" -sTCP:LISTEN -t 2>/dev/null | sort -u; }
cwd_of() {
  if [ -e "/proc/$1/cwd" ]; then readlink "/proc/$1/cwd"; else lsof -a -p "$1" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -1; fi
}
ours() { case "$(cwd_of "$1")" in "$REPO"|"$REPO"/*) return 0 ;; *) return 1 ;; esac; }
port_state() {  # free, ours or other
  local pid pids; pids=$(listeners "$1")
  [ -z "$pids" ] && { echo free; return; }
  for pid in $pids; do ours "$pid" || { echo other; return; }; done
  echo ours
}
holder() { local pid; for pid in $(listeners "$1"); do echo "pid $pid in $(cwd_of "$pid")"; done | paste -sd ';' -; }
stop_port() {
  local pid mine=""
  for pid in $(listeners "$1"); do
    if ours "$pid"; then mine="$mine $pid"; else echo "port $1 left running: it belongs to another folder (pid $pid in $(cwd_of "$pid"))"; fi
  done
  [ -n "$mine" ] && kill $mine 2>/dev/null
  return 0
}
wait_free() {  # wait_free PORT: wait up to 10 s for this repository's process on the port to exit after stop_port
  local tries=${STACK_WAIT_TRIES:-20}  # half seconds
  while [ "$tries" -gt 0 ]; do
    [ "$(port_state "$1")" = ours ] || return 0
    sleep 0.5
    tries=$((tries - 1))
  done
  echo "port $1: the process of this repository did not exit within 10 s, so it was not started again"
  return 1
}
launch() {  # launch PORT NAME COMMAND...: start the command unless the port is taken
  local port=$1 name=$2; shift 2
  case "$(port_state "$port")" in
    free) mkdir -p "$LOGS"; nohup "$@" > "$LOGS/$name.log" 2>&1 < /dev/null & ;;
    ours) echo "$name already runs on port $port" ;;
    other) echo "$name not started: port $port is held by another folder ($(holder "$port"))" ;;
  esac
}
ui_pids() {  # the Vite server of app/ui, on whichever port it took
  local pid
  for pid in $(lsof -nP -iTCP -sTCP:LISTEN -t 2>/dev/null | sort -u); do
    [ "$(cwd_of "$pid")" = "$APP/ui" ] && echo "$pid"
  done
  return 0
}
ui_ports() { local pid; for pid in $(ui_pids); do lsof -a -nP -p "$pid" -iTCP -sTCP:LISTEN -Fn 2>/dev/null | sed -n 's/^n.*://p'; done | sort -u | paste -sd ' ' -; }
start_api() {
  launch 8000 api "$PY" -m uvicorn api.main:app --host 127.0.0.1 --port 8000
  launch 8100 gateway "$PY" -m mcp_gateway.server
}
all_ports() { echo 11435 8000 8100; for n in $(nodes); do port_of "$n"; done; }

# sourced (tests/test_dev_stack.py): define the functions above and run no command
[ "${BASH_SOURCE[0]}" != "$0" ] && return 0

case "${1:-status}" in
  start)
    mkdir -p "$LOGS"
    # the Chroma stores are generated, not kept in git: build them when a pack has none
    if [ -n "$(find neuralmesh_kb_pack/data_pack -name pack.json -path '*/packs/*' -exec sh -c '[ -f "$(dirname "$1")/build/chroma/chroma.sqlite3" ] || echo "$1"' _ {} \;)" ]; then
      "$PY" -m knowledge.packgen > "$LOGS/packgen.log" 2>&1 || { echo "pack build failed, see $LOGS/packgen.log"; exit 1; }
    fi
    echo "model policy: ${NEURALMESH_MODEL_POLICY:-from app/.env}"
    launch 11435 standin "$PY" -m evaluations.standin_model_server
    for n in $(nodes); do launch "$(port_of "$n")" "$n" "$PY" -m mcp_nodes "$n"; done
    sleep 5
    start_api
    if [ -n "$(ui_pids)" ]; then
      echo "the UI already runs on port $(ui_ports)"
    else
      (cd ui && nohup npm run dev -- --host 127.0.0.1 --port "$UI_PORT" > "../$LOGS/ui.log" 2>&1 < /dev/null &)
    fi
    sleep 10
    bash "$SELF" status
    ;;
  stop)
    for p in $(all_ports); do stop_port "$p"; done
    pids=$(ui_pids)
    [ -n "$pids" ] && kill $pids 2>/dev/null
    sleep 1
    echo "stopped"
    ;;
  restart-node)
    port=$( [ -n "${2:-}" ] && port_of "$2" 2>/dev/null )
    [ -n "$port" ] || { echo "no registered node '${2:-}'. Registered: $(nodes)"; exit 2; }
    stop_port "$port"
    wait_free "$port" || exit 1
    launch "$port" "$2" "$PY" -m mcp_nodes "$2"
    sleep 5
    echo "$2 on port $port: $(port_state "$port")"
    ;;
  restart-api)
    stop_port 8000; stop_port 8100
    wait_free 8000 && wait_free 8100 || exit 1
    start_api
    sleep 10
    [ "$(port_state 8000)" = ours ] && { curl -s http://127.0.0.1:8000/health; echo; }
    ;;
  status)
    for p in $(all_ports); do
      case "$(port_state "$p")" in
        free) echo "port $p: free" ;;
        ours) echo "port $p: this repository" ;;
        other) echo "port $p: another folder ($(holder "$p"))" ;;
      esac
    done
    ui=$(ui_ports)
    if [ -n "$ui" ]; then echo "UI: port $ui"; else echo "UI: not running"; fi
    if [ "$(port_state 8000)" = ours ]; then
      echo "API health: $(curl -s --max-time 5 http://127.0.0.1:8000/health)"
    fi
    if [ "$(port_state 11435)" = ours ]; then
      echo "stand-in model: $(curl -s --max-time 5 http://127.0.0.1:11435/control)"
    fi
    ;;
  *)
    echo "usage: $0 start|stop|status|restart-node <id>|restart-api"; exit 2 ;;
esac
