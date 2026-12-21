#!/bin/zsh
set -eu
cd "${0:A:h}"
/bin/zsh tools/crm_runtime_python.zsh -B tools/runtime_stack.py restart --allow-production-control
/usr/bin/open "http://127.0.0.1:8780/login"
