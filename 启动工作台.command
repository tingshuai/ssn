#!/bin/zsh
set -eu
umask 077
project_dir="${0:A:h}"
service_dir="$HOME/Library/Application Support/SSN Desk"
service_label="local.ssn.desk"
desk_url="http://127.0.0.1:18765"
ready() {
  /usr/bin/curl --noproxy '*' -fsS --max-time 2 "$desk_url/api/overview" 2>/dev/null | /usr/bin/python3 -c 'import json,sys; assert "proxy_configured" in json.load(sys.stdin)' 2>/dev/null
}
if [[ "${1:-}" == "--restart" ]] || ! ready; then
  mkdir -p "$service_dir/app/web"
  runtime="$service_dir/runtime"
  if [[ ! -x "$runtime/bin/python" ]]; then
    /usr/bin/python3 -m venv "$runtime"
  fi
  if ! /usr/bin/cmp -s "$project_dir/requirements.txt" "$runtime/requirements.txt" ||
     ! "$runtime/bin/python" -c 'import openpyxl, defusedxml, xlrd, websocket, pypdf' >/dev/null 2>&1; then
    "$runtime/bin/python" -m pip --disable-pip-version-check install -r "$project_dir/requirements.txt"
    /usr/bin/install -m 600 "$project_dir/requirements.txt" "$runtime/requirements.txt"
  fi
  if /bin/launchctl list "$service_label" >/dev/null 2>&1; then
    /bin/launchctl remove "$service_label"
    for attempt in {1..30}; do
      if ! ready; then break; fi
      sleep 0.2
    done
  fi
  for file in server.py workspace.py documents.py adspower.py keychain.py ein.py confirmations.py; do
    /usr/bin/install -m 600 "$project_dir/$file" "$service_dir/app/$file"
  done
  for file in index.html app.js imports.js data.js ein.js style.css icon.svg; do
    /usr/bin/install -m 600 "$project_dir/web/$file" "$service_dir/app/web/$file"
  done
  /bin/launchctl submit -l "$service_label" -o "$service_dir/service.log" -e "$service_dir/service-error.log" -- "$runtime/bin/python" "$service_dir/app/server.py"
  for attempt in {1..50}; do
    if ready; then break; fi
    sleep 0.2
  done
  if ! ready; then
    echo "服务启动失败，请查看 $service_dir/service-error.log" >&2
    exit 1
  fi
fi
echo "$desk_url"
if [[ "${1:-}" != "--no-open" ]]; then /usr/bin/open "$desk_url"; fi
