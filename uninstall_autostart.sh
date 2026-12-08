#!/bin/zsh
# 停止并移除 macOS 开机自启服务（保留已备份的数据文件夹）
set -e

PLIST="$HOME/Library/LaunchAgents/com.local.chatgpt-backup.plist"

if [ -f "$PLIST" ]; then
  launchctl unload "$PLIST" 2>/dev/null || true
  rm -f "$PLIST"
  echo "✅ 已停止并移除开机自启服务（本地备份数据完好保留）。"
else
  echo "ℹ️ 未检测到已安装的开机自启配置。"
fi
