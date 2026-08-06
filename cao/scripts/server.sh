#!/usr/bin/env bash
set -euo pipefail

usage() {
  printf 'Usage: server.sh (start|stop|status)\n' >&2
}

script_dir=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cao_root=$(CDPATH= cd -- "$script_dir/.." && pwd)
cao_home=${CAO_HOME_DIR:-$cao_root/.cao}
port=${CAO_SERVER_PORT:-9889}
terminal_backend=${PR_WATCH_TERMINAL_BACKEND:-herdr}
herdr_session=${PR_WATCH_HERDR_SESSION:-pr-watch}
pidfile=$cao_home/server.pid
logfile=$cao_home/server.log
terminal_config_file=$cao_home/server-terminal-config
url="http://localhost:$port"

if [[ ! $port =~ ^[1-9][0-9]*$ || $port -gt 65535 ]]; then
  printf 'CAO_SERVER_PORT must be a valid TCP port: %s\n' "$port" >&2
  exit 2
fi
mkdir -p "$cao_home"
export CAO_HOME_DIR=$cao_home
export CAO_API_PORT=$port

configure_terminal_backend() {
  case $terminal_backend in
    herdr)
      if [[ -z $herdr_session ]]; then
        printf 'PR_WATCH_HERDR_SESSION must not be empty when PR_WATCH_TERMINAL_BACKEND is herdr.\n' >&2
        return 2
      fi
      if ! command -v herdr >/dev/null 2>&1 || ! herdr --version >/dev/null 2>&1; then
        printf 'PR_WATCH_TERMINAL_BACKEND=herdr requires a working herdr executable on PATH; install it or set PR_WATCH_TERMINAL_BACKEND=tmux.\n' >&2
        return 1
      fi
      export CAO_HERDR_SESSION=$herdr_session
      ;;
    tmux)
      unset CAO_HERDR_SESSION
      ;;
    *)
      printf 'PR_WATCH_TERMINAL_BACKEND must be herdr or tmux: %s\n' "$terminal_backend" >&2
      return 2
      ;;
  esac
  export CAO_TERMINAL_BACKEND=$terminal_backend
  terminal_config=$(printf 'backend=%s\nherdr_session=%s' "$terminal_backend" "$herdr_session")
}

probe() {
  curl --fail --silent --show-error --max-time 2 "$url/health" >/dev/null 2>&1 \
    || curl --fail --silent --show-error --max-time 2 "$url/" >/dev/null 2>&1
}

pid_is_alive() {
  [[ -s $pidfile ]] || return 1
  local pid
  pid=$(cat "$pidfile")
  [[ $pid =~ ^[1-9][0-9]*$ ]] || return 1
  kill -0 "$pid" 2>/dev/null
}
discard_pidfile() {
  [[ -e $pidfile ]] || return 0
  trash "$pidfile" 2>/dev/null || true
}

terminal_config_matches() {
  [[ -f $terminal_config_file && $(<"$terminal_config_file") == "$terminal_config" ]]
}


record_terminal_config() {
  printf '%s\n' "$terminal_config" > "$terminal_config_file"
}


patch_cao_opencode_herdr() {
  local cao_server_path cao_server_dir cao_python symlink_target

  cao_server_path=$(command -v cao-server 2>/dev/null || true)
  if [[ -z $cao_server_path ]]; then
    printf 'Unable to patch CAO OpenCode Herdr delivery: cao-server is not on PATH.\n' >&2
    return 1
  fi

  while [[ -L $cao_server_path ]]; do
    cao_server_dir=$(CDPATH= cd -- "$(dirname -- "$cao_server_path")" && pwd -P) || {
      printf 'Unable to resolve the cao-server executable path.\n' >&2
      return 1
    }
    symlink_target=$(readlink "$cao_server_path") || {
      printf 'Unable to resolve the cao-server executable path.\n' >&2
      return 1
    }
    if [[ $symlink_target == /* ]]; then
      cao_server_path=$symlink_target
    else
      cao_server_path=$cao_server_dir/$symlink_target
    fi
  done

  cao_server_dir=$(CDPATH= cd -- "$(dirname -- "$cao_server_path")" && pwd -P) || {
    printf 'Unable to resolve the cao-server executable path.\n' >&2
    return 1
  }
  cao_python=$cao_server_dir/python
  if [[ ! -x $cao_python ]]; then
    printf 'Unable to patch CAO OpenCode Herdr delivery: Python interpreter not found beside cao-server (%s).\n' "$cao_python" >&2
    return 1
  fi
  if ! "$cao_python" "$script_dir/patch_cao_opencode_herdr.py"; then
    printf 'CAO OpenCode Herdr runtime patch failed; refusing to start CAO server.\n' >&2
    return 1
  fi
}


start_server() {
  configure_terminal_backend || return
  patch_cao_opencode_herdr || return
  if probe; then
    if pid_is_alive; then
      if terminal_config_matches; then
        printf 'CAO server already running at %s\n' "$url"
        return 0
      fi
      printf 'Restarting CAO server at %s to apply terminal backend configuration.\n' "$url"
      stop_server
    else
      printf 'A healthy CAO listener is already running at %s, but this project has no live pidfile; refusing to attach.\n' "$url" >&2
      return 1
    fi
  fi
  if [[ -e $pidfile ]] && ! pid_is_alive; then
    discard_pidfile
  fi
  if [[ -e $pidfile ]] && pid_is_alive; then
    printf 'CAO server process is starting at %s\n' "$url"
  fi
  if [[ ! -e $pidfile ]]; then
    : > "$logfile"
    nohup cao-server --port "$port" --terminal "$terminal_backend" >"$logfile" 2>&1 </dev/null &
    printf '%s\n' "$!" > "$pidfile"
  fi

  for _ in $(seq 1 60); do
    if probe; then
      record_terminal_config
      printf 'CAO server started at %s\n' "$url"
      return 0
    fi
    if [[ -e $pidfile ]] && ! pid_is_alive; then
      break
    fi
    sleep 0.5
  done

  printf 'CAO server did not become ready at %s within 30 seconds.\n' "$url" >&2
  if [[ -s $logfile ]]; then
    printf '%s\n' 'Last server log lines:' >&2
    tail -n 40 "$logfile" >&2 || true
  else
    printf '%s\n' 'Server log is empty.' >&2
  fi
  return 1
}

stop_server() {
  if [[ ! -e $pidfile ]]; then
    printf 'CAO server is not running (no pidfile).\n'
    return 0
  fi
  if pid_is_alive; then
    pid=$(cat "$pidfile")
    kill "$pid" 2>/dev/null || true
    for _ in $(seq 1 20); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.1
    done
  fi
  discard_pidfile
  printf 'CAO server stopped.\n'
}

status_server() {
  if probe; then
    printf 'CAO server running at %s\n' "$url"
    return 0
  fi
  printf 'CAO server is not running at %s\n' "$url"
  return 1
}

case ${1:-} in
  start) (($# == 1)) || { usage; exit 2; }; start_server ;;
  stop) (($# == 1)) || { usage; exit 2; }; stop_server ;;
  status) (($# == 1)) || { usage; exit 2; }; status_server ;;
  -h|--help) usage; exit 0 ;;
  *) usage; exit 2 ;;
esac
