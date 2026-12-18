# globaltv-live

「全球电视直播」TV App 的在线日更源（全部频道）。

- `channels.json`：完整频道表（125+ 频道，每频道最多 3 条有效线路，schema 与 App 内置一致）。
- `live.m3u`：同一份数据的 M3U 镜像（135/140 等别名匹配用）。
- `pending_channels.json`：暂无有效源、等待自动补源的频道（如 ViuTV / ViuTVsix）。
- `probe.py` + GitHub Actions：每天北京时间 05:00 自动测活，剔除失效线路、保留有效线路（每台最多 3 条），有新发现的有效源时自动补回待补频道；内容有变化才递增 `version` 并提交。

订阅地址（App 内置多个镜像）：
- https://gcore.jsdelivr.net/gh/garywang0610/globaltv-live@main/channels.json
- https://fastly.jsdelivr.net/gh/garywang0610/globaltv-live@main/channels.json
- https://cdn.jsdelivr.net/gh/garywang0610/globaltv-live@main/channels.json
- https://raw.githubusercontent.com/garywang0610/globaltv-live/main/channels.json
