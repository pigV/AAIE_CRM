#!/bin/zsh
set -eu
cd "${0:A:h}"
/bin/zsh tools/crm_runtime_python.zsh -B tools/runtime_stack.py stop --allow-production-control
