#!/bin/bash
# Double-click me. I run scripts/update.sh in this window.
cd "$(dirname "$0")" && bash scripts/update.sh
echo ""; read -n 1 -s -r -p "Press any key to close this window."
