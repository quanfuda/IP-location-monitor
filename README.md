# GeoPin — macOS Menu-Bar IP Location Monitor

在系统顶部状态栏实时显示当前公网 IP 的所在城市；当所在地与目标位置（默认 **日本 · 大阪**，城市级匹配）不一致时，自动弹出提示窗口。

数据源：优先 **IPinfo.io**（城市/地区/国家/运营商），不可用时自动回退到 **Cloudflare**（仅国家级，用于兜底，避免误报）。

---

## 1. 安装依赖

需要 Python 3。在终端执行：

```bash
python3 -m pip install rumps requests
```

> 注意：之后开机自启时要用**同一个** `python3` 来运行脚本。可用 `which python3` 查看它的绝对路径。

## 2. 运行

把 `ip_location_monitor.py` 放到一个固定目录（例如 `~/ip-monitor/`），然后：

```bash
python3 ~/ip-monitor/ip_location_monitor.py
```

启动后，屏幕右上角菜单栏会出现一个图标，约 1 秒后显示当前城市，例如 `🇯🇵 Osaka`。点击它可以看到 IP、地区、运营商、数据源和更新时间，并有「立即检查 / 暂停检查 / 退出」。

- 位置正常：显示 `🇯🇵 Osaka`
- 位置异常：显示 `⚠️ Tokyo`，并弹出提示窗口
- 仅拿到国家级数据（兜底）：城市后带 `?`，菜单数据源标注「仅国家级」
- 无网络：显示 `🌐 无网络`（不弹窗）

弹窗只在「刚变成异常」或「异常城市发生变化」时出现一次，不会每分钟重复打扰。

## 3. 配置

直接编辑 `ip_location_monitor.py` 顶部的「用户配置」区：

| 配置项 | 说明 |
| --- | --- |
| `TARGET` | 目标位置的 `country` / `region` / `city`。换城市改这里即可。 |
| `MATCH_LEVEL` | 匹配精度：`"city"` / `"region"` / `"country"`。 |
| `CITY_ALIASES` | 视为「在家」的城市别名集合。比较时已自动转小写、去音标，可加入周边市区，如 `{"osaka", "suita", "sakai", "higashiosaka"}`。 |
| `CHECK_INTERVAL` | 检查间隔（秒），默认 60。 |
| `IPINFO_TOKEN` | 可选。见下方「关于额度」。建议用环境变量传入。 |
| `NOTIFY_WHEN_BACK` | 回到目标位置时是否发系统通知。 |

### 关于城市级匹配的精度

基于 IP 的城市定位本身存在误差，大阪有时会被识别为 `Suita`、`Sakai`、`Toyonaka` 等周边市，从而触发误报。遇到这种情况，把这些名字加进 `CITY_ALIASES` 即可。若只想确认「人在日本」，把 `MATCH_LEVEL` 改成 `"country"` 最稳。

### 关于额度（IPinfo Token）

不带 token 的匿名调用有较低的频率限制。默认 60 秒一次大约每天 1440 次，长期运行建议二选一：

1. 到 ipinfo.io 免费注册拿一个 token（额度 5 万次/月），运行前设置：
   ```bash
   export IPINFO_TOKEN=你的token
   ```
2. 或把 `CHECK_INTERVAL` 调大（如 300 秒）。

即使 IPinfo 被限流，程序也会自动回退到 Cloudflare（国家级），不会中断。

## 4. 开机自启（可选）

随附 `com.quanfuda.iplocationmonitor.plist` 模板，可让工具登录后自动在后台运行。

1. 编辑该 plist：把 `ProgramArguments` 里的 **python3 路径**（`which python3` 的输出）和 **脚本路径** 改成你机器上的真实路径；如有 token 填进 `IPINFO_TOKEN`。
2. 安装并加载：
   ```bash
   cp com.quanfuda.iplocationmonitor.plist ~/Library/LaunchAgents/
   launchctl load ~/Library/LaunchAgents/com.quanfuda.iplocationmonitor.plist
   ```
3. 取消自启：
   ```bash
   launchctl unload ~/Library/LaunchAgents/com.quanfuda.iplocationmonitor.plist
   ```

运行日志会写到 `/tmp/ip-monitor.log` 与 `/tmp/ip-monitor.err`，排查问题时可查看。

## 5. 退出

点击菜单栏图标 →「退出 IP 监控」。若通过 LaunchAgent 自启，请先 `launchctl unload`，否则它会被自动拉起。

## 配置向导（推荐，零命令行）

点菜单栏图标 →「⚙️ 配置自动恢复…」，按提示操作：

- **路由器(SSH)**：输入路由器 IP、用户名、密码（密码仅用于这一次自动装好免密登录，**绝不保存**）。App 会自动生成密钥、把公钥装进路由器、自动识别恢复命令，并当场测试一次，**测试通过才开启自动恢复**。
  - fancyss 还会问是否**钉住某个固定节点**：选「是」后向导会列出节点并自动标注各自的出口国家，选定目标（如日本/Osaka）即可生成更可靠的恢复命令（故障转移后也能拉回该节点）。
- **本机代理**：若你在本机跑 Clash/Mihomo/Surge，选对应预设填几个参数即可，无需 SSH。

目标位置用菜单「把当前位置设为目标」或「设置目标城市…」设置。

## 6. 恢复命令食谱（recover_cmd / recover_action）

开启自动恢复后（`auto_recover: true`），检测到出口不在目标位置且满足防抖条件时，App 会执行一条「恢复命令」把网络拉回目标地区。`recover_action` 决定它怎么执行：

- `ssh`（默认）：SSH 到路由器执行（需配好免密 SSH 密钥，`router_host`/`router_user`/`router_ssh_key`）。
- `shell`：在 Mac 本机执行（适合本机跑 Clash/Mihomo/Surge 的人；`router_host` 留空即可）。

下面是常见栈的模板，**务必按自己环境核实命令**（参数/脚本路径各版本不同）：

### fancyss / 华硕梅林（ssh）
```json
"recover_action": "ssh",
"router_host": "192.168.x.1",
"router_user": "admin",
"router_ssh_key": "~/.ssh/id_ed25519",
"recover_cmd": "/koolshare/scripts/ss_node_subscribe.sh fancyss 3"
```
确认方式：SSH 进路由器后 `cru l | grep -i ssnodeupdate`，其中调用的脚本即「更新订阅」命令。

### OpenWrt PassWall / 类似（ssh）
```json
"recover_action": "ssh",
"recover_cmd": "/etc/init.d/passwall restart"
```
注：不同发行版/插件的订阅更新或重连命令不同，请用 `ls /etc/init.d/ | grep -iE 'passwall|ssr|clash'` 与对应脚本核实。

### 本机 Clash / Mihomo（shell，走 RESTful API）
```json
"recover_action": "shell",
"router_host": "",
"recover_cmd": "curl -s -X PUT 'http://127.0.0.1:9090/proxies/<分组名>' -d '{\"name\":\"<节点名>\"}'"
```
`9090` 为 external-controller 端口，按你的配置改；如需鉴权加 `-H 'Authorization: Bearer <secret>'`。

### 本机 Surge（shell）
```json
"recover_action": "shell",
"router_host": "",
"recover_cmd": "osascript -e 'tell application \"Surge\" to set outbound mode to rule'"
```
或使用 Surge CLI / HTTP API 切换策略组，按你的版本核实。

> 所有恢复命令应**幂等、可重复执行**；切勿削弱防抖（`recover_cooldown_sec` 冷却、`recover_max_per_hour` 每小时上限）——频繁切换出口本身就是触发风控/封号的诱因。每次恢复只换一个同城同国的新 IP 是可接受的，频繁跨国跳动不可接受。
