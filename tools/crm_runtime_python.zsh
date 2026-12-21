#!/bin/zsh
set -eu

readonly runtime_root="${0:A:h:h:h}/runtime/production"
readonly config="$runtime_root/config/runtime.json"
relative=$(/usr/bin/plutil -extract python_executable raw -expect string -o - "$config") || {
  print -u2 "CRM production Python is not configured."
  exit 78
}
readonly pattern='^tools/python/[a-zA-Z0-9][a-zA-Z0-9_.-]*/bin/python3(\.[0-9]+)?$'
[[ "$relative" =~ $pattern ]] || { print -u2 "Invalid CRM production Python path."; exit 78; }
readonly python="$runtime_root/$relative"
[[ "$python" == "${python:A}" && -f "$python" && -x "$python" ]] || {
  print -u2 "CRM production Python is unavailable."
  exit 78
}
unset PYTHONPATH PYTHONHOME VIRTUAL_ENV
export LC_ALL=C PYTHONNOUSERSITE=1
exec "$python" "$@"
