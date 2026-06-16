#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
IP 位置监控 — macOS 菜单栏小工具（v2.7：向导可钉节点）
==============================================================
菜单栏实时显示公网 IP 所在地；不在目标位置时弹窗提示。

v2.7：配置向导（fancyss）支持可选「钉住目标节点」，故障转移后可靠拉回。
v2.6：菜单「⚙️ 配置自动恢复…」向导，零命令行完成配置
      （自动装免密、探测恢复命令、当场验证后才开启自动恢复）。
v2.5：恢复动作支持本机执行（recover_action: ssh|shell）；开启自动恢复时
      用非阻塞通知替代阻塞弹窗，避免模态框卡住检测循环。
v2.4：新增「自动恢复」—— 当检测到出口持续不在目标位置时，
      自动通过 SSH 在路由器上执行一条恢复命令（如 fancyss 更新订阅），
      把网络拉回目标地区。默认关闭，带防抖（连续确认 + 冷却 + 每小时上限）。
v2.3：内置 ipinfo token，默认优先 ipinfo。
v2.2：时段 + 空闲自适应检测频率。

配置文件：~/Library/Application Support/IPLocationMonitor/config.json
依赖：    rumps requests（py2app 打包后无需单独安装）
"""

import os
import json
import time
import base64
import socket
import threading
import subprocess
import unicodedata

import requests
import rumps

# ============================================================
#  默认配置
# ============================================================
APP_NAME = "IPLocationMonitor"
CONFIG_DIR = os.path.expanduser("~/Library/Application Support/%s" % APP_NAME)
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
LOG_PATH = os.path.expanduser("~/Library/Logs/IPLocationMonitor.log")

DEFAULT_CONFIG = {
    "target_country":  "JP",
    "target_region":   "Osaka",
    "target_city":     "Osaka",
    "match_level":     "city",
    "city_aliases":    ["osaka"],
    "ipinfo_token":    "",
    "notify_when_back": True,

    # ---- 检测频率（自适应）----
    "check_interval":     60,
    "night_interval":     600,
    "active_hours":       [8, 24],
    "idle_pause_minutes": 20,

    # ---- 检测线路（按顺序尝试）----
    "providers":       ["ipinfo", "ipsb", "myip", "cloudflare"],

    # ---- 自动恢复（默认关闭；确认命令并配好免密 SSH 后再开启）----
    "auto_recover":          False,    # 总开关
    "router_host":           "",       # 路由器 IP，如 192.168.50.1
    "router_user":           "admin",  # 路由器登录用户名
    "router_ssh_port":       22,
    "router_ssh_key":        "~/.ssh/id_ed25519",   # 免密私钥路径
    "recover_cmd":           "",       # 在路由器上执行的恢复命令（fancyss 更新订阅等），发现确认后填入
    "recover_confirm_count": 2,        # 连续 N 次“不在目标”才动手，防抖
    "recover_cooldown_sec":  300,      # 两次恢复最小间隔（秒）
    "recover_max_per_hour":  4,        # 每小时最多触发次数
    "recover_verify_after_sec": 25,    # 触发后等待多少秒再复查
    "recover_action":        "ssh",    # 恢复动作类型：ssh=路由器执行 / shell=本机执行
}

REQUEST_TIMEOUT = 6
BASE_TICK = 30
LEVEL_LABEL = {"city": "城市级", "region": "地区级", "country": "国家级"}
LEVEL_CYCLE = {"city": "region", "region": "country", "country": "city"}


def _log(text):
    try:
        with open(LOG_PATH, "a") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), text))
    except Exception:
        pass


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for k in DEFAULT_CONFIG:
                if k in data:
                    cfg[k] = data[k]
    except FileNotFoundError:
        save_config(cfg)
    except Exception:
        pass
    return cfg


def save_config(cfg):
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# ============================================================
#  纯逻辑函数（便于单元测试）
# ============================================================
def country_flag(cc):
    if cc and len(cc) == 2 and cc.isalpha():
        cc = cc.upper()
        return "".join(chr(0x1F1E6 + ord(ch) - ord("A")) for ch in cc)
    return "🌐"


def normalize(text):
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    no_accent = "".join(c for c in decomposed if not unicodedata.combining(c))
    s = no_accent.strip().lower()
    for suffix in (" city", "-shi", " shi", "-ku", " prefecture", "-fu", " fu"):
        if s.endswith(suffix):
            s = s[: -len(suffix)].strip()
    return s


def parse_ipinfo(data):
    return {"ip": data.get("ip"), "city": data.get("city") or None,
            "region": data.get("region") or None, "country": data.get("country") or None,
            "org": data.get("org") or None, "source": "IPinfo"}


def parse_cloudflare(text):
    fields = {}
    for line in text.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            fields[k.strip()] = v.strip()
    return {"ip": fields.get("ip"), "city": None, "region": None,
            "country": fields.get("loc") or None, "org": None, "source": "Cloudflare"}


def parse_ipsb(data):
    org = data.get("organization") or data.get("isp") or data.get("asn_organization")
    asn = data.get("asn")
    if org and asn:
        org = "AS%s %s" % (asn, org)
    return {"ip": data.get("ip"), "city": data.get("city") or None,
            "region": data.get("region") or None, "country": data.get("country_code") or None,
            "org": org or None, "source": "ip.sb"}


def parse_myip(data):
    return {"ip": data.get("ip"), "city": None, "region": None,
            "country": data.get("cc") or None, "org": None, "source": "myip.com"}


def parse_ifconfig(data):
    return {"ip": data.get("ip"), "city": data.get("city") or None,
            "region": data.get("region_name") or data.get("region") or None,
            "country": data.get("country_iso") or None,
            "org": data.get("asn_org") or None, "source": "ifconfig.co"}


PROVIDERS = {
    "ipinfo":     ("https://ipinfo.io/json",                   parse_ipinfo,     "json"),
    "ipsb":       ("https://api.ip.sb/geoip",                  parse_ipsb,       "json"),
    "myip":       ("https://api.myip.com",                     parse_myip,       "json"),
    "ifconfig":   ("https://ifconfig.co/json",                 parse_ifconfig,   "json"),
    "cloudflare": ("https://www.cloudflare.com/cdn-cgi/trace", parse_cloudflare, "text"),
}


def build_aliases(cfg):
    aliases = {normalize(x) for x in cfg.get("city_aliases", [])}
    aliases.add(normalize(cfg.get("target_city", "")))
    aliases.discard("")
    return aliases


def target_of(cfg):
    return {"country": cfg.get("target_country", ""), "region": cfg.get("target_region", ""),
            "city": cfg.get("target_city", "")}


def evaluate_location(info, target, level, aliases):
    cc_cur = (info.get("country") or "").upper()
    cc_tg = (target.get("country") or "").upper()
    country_ok = bool(cc_cur) and cc_cur == cc_tg
    if level == "country":
        return country_ok, False
    if level == "region":
        region_cur = info.get("region")
        if region_cur is None:
            return country_ok, True
        return (country_ok and normalize(region_cur) == normalize(target.get("region"))), False
    city_cur = info.get("city")
    if city_cur is None:
        return country_ok, True
    ncity = normalize(city_cur)
    city_ok = (ncity in aliases) or (ncity == normalize(target.get("city")))
    return (country_ok and city_ok), False


def fetch_one(key, token="", timeout=REQUEST_TIMEOUT):
    spec = PROVIDERS.get(key)
    if not spec:
        return None
    url, parser, kind = spec
    if key == "ipinfo" and token:
        url += "?token=" + token
    try:
        r = requests.get(url, timeout=timeout, headers={"User-Agent": "ip-location-monitor/2.7"})
        if r.status_code != 200:
            return None
        data = r.text if kind == "text" else r.json()
        info = parser(data)
        if info and info.get("country"):
            return info
    except Exception:
        return None
    return None


def get_current_location(providers=None, token="", timeout=REQUEST_TIMEOUT):
    if not providers:
        providers = ["ipinfo", "ipsb", "myip", "cloudflare"]
    for key in providers:
        info = fetch_one(key, token=token, timeout=timeout)
        if info:
            return info
    return None


def idle_seconds():
    try:
        out = subprocess.check_output(["/usr/sbin/ioreg", "-c", "IOHIDSystem", "-d", "1"],
                                      universal_newlines=True, timeout=3)
        for line in out.splitlines():
            if "HIDIdleTime" in line:
                return int(line.split("=")[-1].strip()) / 1e9
    except Exception:
        return 0.0
    return 0.0


def interval_for(cfg, hour, idle_minutes):
    day_iv = int(cfg.get("check_interval", 60) or 60)
    night_iv = int(cfg.get("night_interval", 0) or 0)
    idle_thr = int(cfg.get("idle_pause_minutes", 0) or 0)
    if idle_thr > 0 and idle_minutes >= idle_thr:
        return night_iv
    ah = cfg.get("active_hours", [0, 24]) or [0, 24]
    try:
        start, end = int(ah[0]), int(ah[1])
    except Exception:
        start, end = 0, 24
    active = (start <= hour < end) if start <= end else (hour >= start or hour < end)
    return day_iv if active else night_iv


def should_recover(now, miss_streak, cfg, recover_times):
    """是否应触发一次自动恢复（防抖：开关 / 连续确认 / 冷却 / 每小时上限 / 必要配置齐全）。"""
    if not cfg.get("auto_recover"):
        return False
    if not cfg.get("recover_cmd"):
        return False
    if cfg.get("recover_action", "ssh") == "ssh" and not cfg.get("router_host"):
        return False
    if miss_streak < int(cfg.get("recover_confirm_count", 2) or 1):
        return False
    cooldown = int(cfg.get("recover_cooldown_sec", 300) or 0)
    if recover_times and (now - recover_times[-1]) < cooldown:
        return False
    recent = [t for t in recover_times if now - t < 3600]
    if len(recent) >= int(cfg.get("recover_max_per_hour", 4) or 9999):
        return False
    return True


def target_summary(cfg):
    parts = [cfg.get("target_city"), cfg.get("target_region"), cfg.get("target_country")]
    place = ", ".join(p for p in parts if p)
    return "%s（%s）" % (place, LEVEL_LABEL.get(cfg.get("match_level"), cfg.get("match_level")))


def schedule_summary(cfg):
    day = int(cfg.get("check_interval", 60) or 60)
    night = int(cfg.get("night_interval", 0) or 0)
    ah = cfg.get("active_hours", [0, 24]) or [0, 24]
    night_txt = "不检测" if night <= 0 else ("每 %ds" % night)
    idle = int(cfg.get("idle_pause_minutes", 0) or 0)
    idle_txt = ("，空闲>%d分同夜间" % idle) if idle > 0 else ""
    return "节流：%02d–%02d点每%ds，其余%s%s" % (int(ah[0]), int(ah[1]), day, night_txt, idle_txt)


def build_recover_ssh_cmd(cfg):
    """构造用于自动恢复的 ssh 命令（列表形式，交给 subprocess）。"""
    key = os.path.expanduser(cfg.get("router_ssh_key", "~/.ssh/id_ed25519"))
    return [
        "ssh", "-i", key, "-p", str(cfg.get("router_ssh_port", 22) or 22),
        "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=10",
        "%s@%s" % (cfg.get("router_user", "admin"), cfg.get("router_host", "")),
        cfg.get("recover_cmd", ""),
    ]


def build_recover_cmd(cfg):
    """根据 recover_action 分发恢复命令（argv 列表，交给 subprocess）。
    shell=本机 /bin/sh -c 执行；其它（含 ssh）走 SSH 到路由器。"""
    if cfg.get("recover_action", "ssh") == "shell":
        return ["/bin/sh", "-c", cfg.get("recover_cmd", "")]
    return build_recover_ssh_cmd(cfg)


def detect_router_recover_cmd(run):
    """run(cmd:str)->str：在路由器上执行命令并返回 stdout（失败返回 ""）。
    返回 (router_type, recover_cmd)，识别不出为 (None, None)。"""
    def _safe(cmd):
        try:
            return run(cmd) or ""
        except Exception:
            return ""
    cron = _safe("cru l 2>/dev/null")
    scripts = _safe("ls -1 /koolshare/scripts/ 2>/dev/null")
    if "ss_node_subscribe.sh" in cron or "ss_node_subscribe.sh" in scripts:
        return ("fancyss", "/koolshare/scripts/ss_node_subscribe.sh fancyss 3")
    passwall = _safe("ls /etc/init.d/passwall 2>/dev/null")
    if "passwall" in passwall:
        return ("openwrt-passwall", "/etc/init.d/passwall restart")
    return (None, None)


def build_keyinstall_script(pubkey, router_type=None):
    """返回在路由器上幂等安装公钥的 sh 命令字符串
    （通用：追加 ~/.ssh/authorized_keys + 若有 nvram 则写 Merlin sshd_authkeys）。"""
    pub = pubkey.strip()
    return (
        'mkdir -p ~/.ssh; chmod 700 ~/.ssh; '
        'if ! grep -qF "%(p)s" ~/.ssh/authorized_keys 2>/dev/null; then '
        'echo "%(p)s" >> ~/.ssh/authorized_keys; chmod 600 ~/.ssh/authorized_keys; fi; '
        'if command -v nvram >/dev/null 2>&1; then '
        'CUR=$(nvram get sshd_authkeys); '
        'if ! echo "$CUR" | grep -qF "%(p)s"; then '
        'if [ -n "$CUR" ]; then NEW=$(printf "%%s\\n%(p)s" "$CUR"); else NEW="%(p)s"; fi; '
        'nvram set sshd_authkeys="$NEW"; nvram commit; '
        'service restart_sshd >/dev/null 2>&1; fi; fi; '
        'echo KEYINSTALL_DONE'
    ) % {"p": pub}


def b64_wrap(remote_cmd):
    """把任意远程命令包成只含安全字符的 'echo <b64> | base64 -d | sh'，规避 ssh/expect 引号问题。"""
    enc = base64.b64encode((remote_cmd or "").encode("utf-8")).decode("ascii")
    return "echo %s | base64 -d | sh" % enc


def build_expect_script(user, host, port, remote_cmd, pw_env="IPMON_PW"):
    """生成 expect 脚本：用 $env(pw_env) 的密码登录并执行 remote_cmd。
    密码不出现在脚本字面量，也不在 argv。"""
    wrapped = b64_wrap(remote_cmd)
    return (
        'set timeout 45\n'
        'set pw $env(%s)\n'
        'spawn ssh -o StrictHostKeyChecking=accept-new -o PreferredAuthentications=password '
        '-o PubkeyAuthentication=no -p %s %s@%s "%s"\n'
        'expect {\n'
        '  -re {[Pp]assword:} { send "$pw\\r"; exp_continue }\n'
        '  eof\n'
        '}\n'
        'catch wait result\n'
        'exit [lindex $result 3]\n'
    ) % (pw_env, port, user, host, wrapped)


def redact(text, secrets):
    """把文本中的敏感串替换为 ***（用于写日志前脱敏）。"""
    out = text or ""
    for s in secrets:
        if s:
            out = out.replace(s, "***")
    return out


def parse_fancyss_nodes(order, get_blob):
    """order: fss_node_order 字符串(逗号分隔 id)；get_blob(id)->解码后 JSON 文本。
    返回 [{"id","name","server"}]（按 order 顺序，解析失败跳过）。"""
    nodes = []
    for nid in (order or "").split(","):
        nid = nid.strip()
        if not nid:
            continue
        try:
            blob = get_blob(nid) or ""
            data = json.loads(blob)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        nodes.append({"id": nid,
                      "name": data.get("name") or "",
                      "server": data.get("server") or ""})
    return nodes


def node_match_key(node):
    """返回 (kind, value)：server 为域名→('host', server)；为裸 IP→('name', name)。"""
    server = (node.get("server") or "").strip()
    parts = server.split(".")
    is_ipv4 = (len(parts) == 4 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts))
    if server and not is_ipv4:
        return ("host", server)
    return ("name", (node.get("name") or "").strip())


def build_pin_recover_cmd(update_cmd, match_kind, match_value):
    """生成鲁棒恢复命令：更新订阅 → 按 match_value 定位节点 id → 钉住 → 重连。
    match_kind 仅作语义说明；host/name 都用 grep 匹配解码后的节点 JSON 文本。"""
    safe = (match_value or "").replace("'", "")
    return (
        "%s >/dev/null 2>&1; "
        "ORDER=$(dbus get fss_node_order); TID=; "
        "for id in $(echo $ORDER | tr ',' ' '); do "
        "dbus get fss_node_$id | base64 -d 2>/dev/null | grep -q '%s' && { TID=$id; break; }; done; "
        "[ -n \"$TID\" ] && { dbus set fss_node_current=$TID; dbus set ssconf_basic_node=$TID; }; "
        "sh /koolshare/ss/ssconfig.sh restart >/dev/null 2>&1"
    ) % (update_cmd, safe)


# ============================================================
#  菜单栏应用
# ============================================================
class IPLocationMonitor(rumps.App):
    def __init__(self):
        super().__init__(APP_NAME, title="🌐 启动中…",
                         quit_button=rumps.MenuItem("退出 IP 监控"))
        self.cfg = load_config()
        self.aliases = build_aliases(self.cfg)
        self._last_ok = None
        self._last_place = None
        self._last_info = None
        self._last_check = 0.0
        self._paused = False
        # 自动恢复状态
        self._miss_streak = 0
        self._recover_times = []
        self._recovering = False
        self._force_check_at = 0.0

        self.item_target = rumps.MenuItem("目标：" + target_summary(self.cfg))
        self.item_sched = rumps.MenuItem(schedule_summary(self.cfg))
        self.item_current = rumps.MenuItem("当前：—")
        self.item_ip = rumps.MenuItem("IP：—")
        self.item_region = rumps.MenuItem("地区：—")
        self.item_org = rumps.MenuItem("网络：—")
        self.item_source = rumps.MenuItem("数据源：—")
        self.item_time = rumps.MenuItem("更新时间：—")

        self.item_set_current = rumps.MenuItem("把当前位置设为目标", callback=self.on_set_current)
        self.item_set_city = rumps.MenuItem("设置目标城市…", callback=self.on_set_city)
        self.item_level = rumps.MenuItem("匹配精度：" + LEVEL_LABEL.get(self.cfg["match_level"], ""),
                                         callback=self.on_cycle_level)
        self.item_recover_now = rumps.MenuItem("立即恢复（更新订阅）", callback=self.on_recover_now)
        self.item_setup = rumps.MenuItem("⚙️ 配置自动恢复…", callback=self.on_setup_recovery)
        self.item_open_cfg = rumps.MenuItem("打开配置文件", callback=self.on_open_config)
        self.item_reload = rumps.MenuItem("重新加载配置", callback=self.on_reload)

        self.item_check = rumps.MenuItem("立即检查", callback=self.on_check_now)
        self.item_pause = rumps.MenuItem("暂停检查", callback=self.on_toggle_pause)

        self.menu = [
            self.item_target, self.item_sched, self.item_current, self.item_ip,
            self.item_region, self.item_org, self.item_source, self.item_time,
            None,
            self.item_set_current, self.item_set_city, self.item_level,
            self.item_recover_now, self.item_setup, self.item_open_cfg, self.item_reload,
            None,
            self.item_check, self.item_pause,
        ]

        self._timer = rumps.Timer(self.tick, BASE_TICK)
        self._timer.start()
        self._boot = rumps.Timer(self._boot_check, 1)
        self._boot.start()

    # ---- 定时 ----
    def _boot_check(self, sender):
        sender.stop()
        self.refresh()

    def _due_interval(self):
        idle_min = idle_seconds() / 60.0 if int(self.cfg.get("idle_pause_minutes", 0) or 0) > 0 else 0.0
        return interval_for(self.cfg, time.localtime().tm_hour, idle_min)

    def tick(self, _sender):
        if self._paused:
            return
        now = time.time()
        # 恢复后到点复查（不受时段/空闲限制）
        if self._force_check_at and now >= self._force_check_at:
            self._force_check_at = 0.0
            self.refresh()
            return
        iv = self._due_interval()
        if iv <= 0:
            self._show_idle()
            return
        if (now - self._last_check) >= iv - 0.5:
            self.refresh()

    def _show_idle(self):
        place = (self._last_info or {}).get("city") or (self._last_info or {}).get("country") or ""
        self.title = ("🌙 " + place) if place else "🌙 暂歇"

    # ---- 配置应用 ----
    def _apply_config(self):
        self.aliases = build_aliases(self.cfg)
        self.item_target.title = "目标：" + target_summary(self.cfg)
        self.item_sched.title = schedule_summary(self.cfg)
        self.item_level.title = "匹配精度：" + LEVEL_LABEL.get(self.cfg["match_level"], "")
        save_config(self.cfg)

    # ---- 菜单回调 ----
    def on_check_now(self, _):
        self.refresh()

    def on_toggle_pause(self, sender):
        self._paused = not self._paused
        sender.title = "恢复检查" if self._paused else "暂停检查"
        if self._paused:
            self.title = "⏸︎ 已暂停"
        else:
            self.refresh()

    def on_recover_now(self, _):
        need_host = self.cfg.get("recover_action", "ssh") == "ssh"
        if not self.cfg.get("recover_cmd") or (need_host and not self.cfg.get("router_host")):
            rumps.alert(title="未配置恢复命令",
                        message="请先在配置文件里填好 router_host 和 recover_cmd，并配好免密 SSH。",
                        ok="好")
            return
        self._start_recover(manual=True)

    # ---- 配置向导 ----
    def on_setup_recovery(self, _):
        choice = rumps.alert("配置自动恢复",
                             "选择恢复方式：\n· 路由器(SSH)：梅林/fancyss、OpenWrt 等\n· 本机代理：本机跑 Clash/Mihomo/Surge",
                             ok="路由器(SSH)", cancel="取消", other="本机代理")
        if choice == 1:
            self._setup_router_branch()
        elif choice == -1:
            self._setup_local_branch()

    def _ask(self, title, message, default=""):
        w = rumps.Window(message=message, title=title, default_text=default,
                         ok="下一步", cancel="取消", dimensions=(340, 22))
        resp = w.run()
        return resp.text.strip() if resp.clicked else None

    def _default_gateway(self):
        try:
            out = subprocess.run(["route", "-n", "get", "default"],
                                 capture_output=True, encoding="utf-8", timeout=5)
            for line in (out.stdout or "").splitlines():
                if "gateway:" in line:
                    return line.split(":", 1)[1].strip()
        except Exception:
            pass
        return "192.168.1.1"

    def _setup_router_branch(self):
        host = self._ask("路由器地址", "输入路由器 IP（后台登录地址）：", self._default_gateway())
        if not host:
            return
        user = self._ask("登录用户名", "输入路由器登录用户名：", "admin")
        if not user:
            return
        pw = self._ask("路由器密码", "输入路由器登录密码（仅用于这次装好免密，绝不保存）：", "")
        if pw is None:
            return
        port = int(self.cfg.get("router_ssh_port", 22) or 22)

        key = os.path.expanduser("~/.ssh/id_ed25519")
        if not os.path.exists(key):
            try:
                subprocess.run(["ssh-keygen", "-t", "ed25519", "-f", key, "-N", "", "-C", "ipmon@mac"],
                               capture_output=True, timeout=30)
            except Exception:
                rumps.alert("失败", "无法生成 SSH 密钥。", ok="好"); return
        try:
            pub = open(key + ".pub").read().strip()
        except Exception:
            rumps.alert("失败", "无法读取公钥。", ok="好"); return

        marker_cru, marker_sc, marker_pw = "###CRU###", "###SCRIPTS###", "###PASSWALL###"
        probe = ("%s; echo %s; cru l 2>/dev/null; echo %s; ls -1 /koolshare/scripts/ 2>/dev/null; "
                 "echo %s; ls /etc/init.d/passwall 2>/dev/null") % (
                 build_keyinstall_script(pub), marker_cru, marker_sc, marker_pw)
        rc, out = self._expect_ssh(user, host, port, pw, probe)
        pw = None
        if "KEYINSTALL_DONE" not in out:
            rumps.alert("登录失败", "无法登录或装公钥，请检查 IP/用户名/密码后重试。", ok="好"); return

        self.cfg["router_host"] = host
        self.cfg["router_user"] = user
        self.cfg["router_ssh_key"] = "~/.ssh/id_ed25519"
        self.cfg["recover_action"] = "ssh"
        if "ok" not in self._key_run("echo ok"):
            rumps.alert("免密未生效", "公钥已尝试安装，但免密登录未生效。可重启路由器后重试，或按 README 手动配置。", ok="好")
            return

        def _section(text, a, b):
            try:
                return text.split(a, 1)[1].split(b, 1)[0]
            except Exception:
                return ""
        cap = {
            "cru l": _section(out, marker_cru, marker_sc),
            "ls -1 /koolshare/scripts": _section(out, marker_sc, marker_pw),
            "/etc/init.d/passwall": out.split(marker_pw, 1)[1] if marker_pw in out else "",
        }
        def run(cmd):
            for k, v in cap.items():
                if k in cmd:
                    return v
            return ""
        _rtype, rcmd = detect_router_recover_cmd(run)
        if not rcmd:
            rcmd = self._pick_preset_or_input()
            if not rcmd:
                return
        # fancyss：可选升级为钉节点鲁棒命令
        if _rtype == "fancyss":
            rcmd = self._maybe_pin_node(rcmd)
        self.cfg["recover_cmd"] = rcmd
        self._verify_recovery_now()

    def _pick_preset_or_input(self):
        choice = rumps.alert("选择恢复命令", "未能自动识别路由器类型，请选择预设或手填：",
                             ok="fancyss/梅林", cancel="手动填写", other="OpenWrt PassWall")
        if choice == 1:
            return "/koolshare/scripts/ss_node_subscribe.sh fancyss 3"
        if choice == -1:
            return "/etc/init.d/passwall restart"
        return self._ask("恢复命令", "输入要在路由器上执行的恢复命令：", "")

    def _setup_local_branch(self):
        choice = rumps.alert("本机代理类型", "选择你本机运行的代理：",
                             ok="Clash/Mihomo", cancel="自定义", other="Surge")
        if choice == 1:
            port = self._ask("Clash 控制端口", "输入 external-controller 端口：", "9090")
            if not port:
                return
            group = self._ask("分组/节点名", "输入要切到的代理分组或节点名（如 大阪）：", "")
            if group is None:
                return
            secret = self._ask("API 密钥（可选）", "如设了 secret 就填，没有留空：", "")
            auth = (" -H 'Authorization: Bearer %s'" % secret) if secret else ""
            cmd = ("curl -s%s -X PUT 'http://127.0.0.1:%s/proxies/%s' -d '{\"name\":\"%s\"}'"
                   % (auth, port, group, group))
        elif choice == -1:
            cmd = ("osascript -e 'tell application \"Surge\" to set outbound mode to rule'")
        else:
            cmd = self._ask("自定义恢复命令", "输入在本机执行的恢复命令：", "")
            if not cmd:
                return
        self.cfg["recover_action"] = "shell"
        self.cfg["router_host"] = ""
        self.cfg["recover_cmd"] = cmd
        self._verify_recovery_now()

    def _verify_recovery_now(self):
        rumps.alert("即将测试", "现在执行一次恢复命令并复查出口位置，请稍候…", ok="开始")
        try:
            cmd = build_recover_cmd(self.cfg)
            out = subprocess.run(cmd, capture_output=True, timeout=120,
                                 encoding="utf-8", errors="replace")
            _log("setup verify rc=%s" % out.returncode)
        except Exception as e:
            rumps.alert("执行失败", "恢复命令执行出错：%s" % e, ok="好"); return
        time.sleep(int(self.cfg.get("recover_verify_after_sec", 25) or 25))
        info = get_current_location(self.cfg.get("providers"), self.cfg.get("ipinfo_token", ""))
        ok = False
        if info:
            ok, _deg = evaluate_location(info, target_of(self.cfg), self.cfg["match_level"], self.aliases)
        if ok:
            self.cfg["auto_recover"] = True
            self._apply_config()
            rumps.alert("配置完成 ✅", "恢复命令验证通过，已开启自动恢复。", ok="好")
            self.refresh()
        else:
            self.cfg["auto_recover"] = False
            self._apply_config()
            cur = (info or {}).get("city") or (info or {}).get("country") or "未知"
            rumps.alert("未通过", "命令已执行，但出口仍为 %s，未回到目标。已暂不开启自动恢复，请确认命令是否正确。" % cur, ok="好")

    def on_set_current(self, _):
        info = self._last_info
        if not info:
            rumps.alert(title="暂无位置信息", message="请连网后稍候，待菜单栏显示城市后再点一次。", ok="好")
            return
        self.cfg["target_country"] = info.get("country") or self.cfg["target_country"]
        self.cfg["target_region"] = info.get("region") or ""
        self.cfg["target_city"] = info.get("city") or ""
        self.cfg["match_level"] = "city" if info.get("city") else "country"
        self.cfg["city_aliases"] = [info.get("city")] if info.get("city") else []
        self._apply_config()
        self.refresh()
        self._notify("已更新目标位置", target_summary(self.cfg))

    def on_set_city(self, _):
        w = rumps.Window(
            message="输入目标城市的英文名（如 Tokyo、Shanghai、Taipei）。\n会自动结合“当前所在国家”一起判断。",
            title="设置目标城市", default_text=self.cfg.get("target_city", ""),
            ok="保存", cancel="取消", dimensions=(280, 22))
        resp = w.run()
        if resp.clicked and resp.text.strip():
            city = resp.text.strip()
            self.cfg["target_city"] = city
            self.cfg["city_aliases"] = [city]
            self.cfg["match_level"] = "city"
            if self._last_info and self._last_info.get("country"):
                self.cfg["target_country"] = self._last_info["country"]
            self._apply_config()
            self.refresh()

    def on_cycle_level(self, _):
        self.cfg["match_level"] = LEVEL_CYCLE.get(self.cfg.get("match_level"), "city")
        self._apply_config()
        self.refresh()

    def on_open_config(self, _):
        save_config(self.cfg)
        try:
            subprocess.call(["open", CONFIG_PATH])
        except Exception:
            pass

    def on_reload(self, _):
        self.cfg = load_config()
        self._apply_config()
        self.refresh()

    # ---- 自动恢复 ----
    def _start_recover(self, manual=False):
        if self._recovering:
            return
        self._recovering = True
        self._recover_times.append(time.time())
        self._force_check_at = time.time() + int(self.cfg.get("recover_verify_after_sec", 25) or 25)
        self._notify("正在自动恢复…", "已在路由器上执行恢复命令，稍后复查。")
        _log("recover trigger (manual=%s) host=%s" % (manual, self.cfg.get("router_host")))
        t = threading.Thread(target=self._do_recover, daemon=True)
        t.start()

    def _do_recover(self):
        try:
            cmd = build_recover_cmd(self.cfg)
            out = subprocess.run(cmd, capture_output=True, timeout=120,
                                  encoding="utf-8", errors="replace")
            _log("recover rc=%s\nSTDOUT:%s\nSTDERR:%s" %
                 (out.returncode, (out.stdout or "")[-800:], (out.stderr or "")[-800:]))
        except Exception as e:
            _log("recover error: %s" % e)
        finally:
            self._recovering = False

    # ---- 配置向导：SSH 执行助手 ----
    def _expect_ssh(self, user, host, port, password, remote_cmd):
        """用一次性密码经 expect 执行 remote_cmd。返回 (rc, stdout)。
        密码经环境变量传入，不落盘/不入 argv；日志脱敏。"""
        expect_bin = "/usr/bin/expect"
        if not os.path.exists(expect_bin):
            return (127, "expect-not-found")
        script = build_expect_script(user, host, port, remote_cmd)
        env = dict(os.environ)
        env["IPMON_PW"] = password
        try:
            out = subprocess.run([expect_bin, "-"], input=script, env=env,
                                 capture_output=True, encoding="utf-8",
                                 errors="replace", timeout=90)
            _log("expect rc=%s\n%s" % (out.returncode,
                                       redact((out.stdout or "")[-1200:], [password])))
            return (out.returncode, out.stdout or "")
        except Exception as e:
            _log("expect error: %s" % redact(str(e), [password]))
            return (1, "")

    def _key_run(self, cmd):
        """已装公钥后，用密钥免密在路由器上执行命令，返回 stdout。"""
        key = os.path.expanduser(self.cfg.get("router_ssh_key", "~/.ssh/id_ed25519"))
        argv = ["ssh", "-i", key, "-p", str(self.cfg.get("router_ssh_port", 22) or 22),
                "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
                "-o", "ConnectTimeout=10",
                "%s@%s" % (self.cfg.get("router_user", "admin"), self.cfg.get("router_host", "")),
                cmd]
        try:
            out = subprocess.run(argv, capture_output=True, encoding="utf-8",
                                 errors="replace", timeout=30)
            return out.stdout or ""
        except Exception:
            return ""

    def _geo_of(self, server):
        """对节点 server（域名或 IP）测国家/城市，返回简短标注字符串。"""
        ip = server
        try:
            parts = server.split(".")
            if not (len(parts) == 4 and all(p.isdigit() for p in parts)):
                ip = socket.gethostbyname(server)
        except Exception:
            pass
        try:
            r = requests.get("https://api.ip.sb/geoip/%s" % ip, timeout=6,
                             headers={"User-Agent": "ip-location-monitor/2.7"})
            d = r.json()
            return "%s %s" % (d.get("country") or "?", d.get("city") or "")
        except Exception:
            return "?"

    def _maybe_pin_node(self, update_cmd):
        """探测到 fancyss 后询问是否钉节点；返回最终 recover_cmd。失败/取消退回 update_cmd。"""
        ans = rumps.alert("更可靠的恢复（推荐）",
                          "是否钉住某个固定节点？\n选「是」可在故障转移后可靠拉回目标节点；选「否」仅更新订阅。",
                          ok="是，选节点", cancel="否，仅更新订阅")
        if ans != 1:
            return update_cmd
        order = self._key_run("dbus get fss_node_order").strip()
        nodes = parse_fancyss_nodes(order, lambda i: self._key_run("dbus get fss_node_%s | base64 -d" % i))
        if not nodes:
            rumps.alert("未读到节点", "无法读取节点列表，先用『仅更新订阅』。", ok="好")
            return update_cmd
        labels = []
        for idx, n in enumerate(nodes):
            geo = self._geo_of(n["server"])
            labels.append("%d. %s  [%s]" % (idx + 1, n["name"] or n["server"], geo))
        pick = self._ask("选择目标节点",
                         "输入目标节点序号（看 [] 里的国家，选你要固定的，如日本/Osaka）：\n\n" + "\n".join(labels),
                         "1")
        if not pick:
            return update_cmd
        try:
            sel = nodes[int(pick) - 1]
        except Exception:
            rumps.alert("序号无效", "未选择有效节点，先用『仅更新订阅』。", ok="好")
            return update_cmd
        kind, val = node_match_key(sel)
        if not val:
            return update_cmd
        return build_pin_recover_cmd(update_cmd, kind, val)

    # ---- 核心刷新 ----
    def refresh(self):
        self._last_check = time.time()
        info = get_current_location(self.cfg.get("providers"), self.cfg.get("ipinfo_token", ""))
        self.item_time.title = "更新时间：" + time.strftime("%H:%M:%S")
        if info is None:
            self.title = "🌐 无网络"
            self.item_current.title = "当前：获取失败（网络错误）"
            return
        self._last_info = info
        ok, degraded = evaluate_location(info, target_of(self.cfg), self.cfg["match_level"], self.aliases)
        flag = country_flag(info.get("country"))
        place = info.get("city") or info.get("country") or "未知"
        suffix = "?" if degraded else ""
        self.title = ("%s %s%s" % (flag, place, suffix)) if ok else ("⚠️ %s%s" % (place, suffix))

        self.item_current.title = "当前：" + ", ".join(
            x for x in (info.get("city"), info.get("region"), info.get("country")) if x)
        self.item_ip.title = "IP：%s" % (info.get("ip") or "—")
        self.item_region.title = "地区：%s" % (info.get("region") or "—")
        self.item_org.title = "网络：%s" % (info.get("org") or "—")
        src = info.get("source") or "—"
        if degraded:
            src += "（仅国家级）"
        self.item_source.title = "数据源：%s" % src

        cur_place = info.get("city") or info.get("country") or "?"
        if not ok:
            self._miss_streak += 1
            if self._last_ok is not False or self._last_place != cur_place:
                if self.cfg.get("auto_recover"):
                    # 自动恢复模式：非阻塞通知，避免模态框卡住事件循环导致永不触发
                    self._notify("⚠️ 位置异常，正在自动恢复",
                                 "当前 %s，目标 %s" % (cur_place, target_summary(self.cfg)))
                else:
                    self._popup_alert(info, degraded)
            # 满足防抖条件则触发自动恢复
            if should_recover(time.time(), self._miss_streak, self.cfg, self._recover_times) \
                    and not self._recovering:
                self._start_recover()
        else:
            self._miss_streak = 0
            if self._last_ok is False and self.cfg.get("notify_when_back", True):
                self._notify("已回到 %s" % place, "当前位置与目标一致。")
        self._last_ok = ok
        self._last_place = cur_place

    def _popup_alert(self, info, degraded):
        lines = [
            "当前所在地与目标位置不一致！", "",
            "目标：%s" % target_summary(self.cfg),
            "当前城市：%s" % (info.get("city") or "（未知）"),
            "当前地区：%s" % (info.get("region") or "（未知）"),
            "当前国家：%s" % (info.get("country") or "（未知）"),
            "IP 地址：%s" % (info.get("ip") or "—"),
            "网络：%s" % (info.get("org") or "—"),
            "数据源：%s" % (info.get("source") or "—"),
        ]
        if degraded:
            lines += ["", "注意：当前数据源只提供国家级信息，未能核对城市。"]
        if self.cfg.get("auto_recover") and self.cfg.get("recover_cmd"):
            lines += ["", "（已开启自动恢复，将尝试自动拉回目标位置）"]
        rumps.alert(title="⚠️ IP 位置异常", message="\n".join(lines), ok="知道了")

    def _notify(self, subtitle, message):
        try:
            rumps.notification("IP 位置监控", subtitle, message)
        except Exception:
            pass


def _force_menubar_agent():
    try:
        from AppKit import NSApplication
        NSApplication.sharedApplication().setActivationPolicy_(1)
    except Exception:
        pass


if __name__ == "__main__":
    import traceback
    try:
        app = IPLocationMonitor()
        _force_menubar_agent()
        app.run()
    except Exception:
        _log("crash:\n" + traceback.format_exc())
        raise
