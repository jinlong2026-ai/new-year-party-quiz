#!/usr/bin/env bash
# 一鍵啟動跨年紅藍大對決（macOS / Linux）。Windows 請直接執行：python server.py
set -e
cd "$(dirname "$0")"
exec python3 server.py "$@"
