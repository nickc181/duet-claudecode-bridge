#!/bin/bash
# Double-click me. I run scripts/status.sh in this window.
cd "$(dirname "$0")" && bash scripts/status.sh
echo ""; read -n 1 -s -r -p "Press any key to close this window."
