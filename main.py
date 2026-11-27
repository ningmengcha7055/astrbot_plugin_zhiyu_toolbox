"""知喻工具箱 —— 自制多功能插件。

当前内置功能
1. 运行状态查询：管理员问「查状态/跑多久了/今天用了多少」等，直接发状态卡片，不进模型、不写会话历史、不进记忆库。
2. 发言清洗：发送前删占位词、括号动作、复述与拼贴，压波浪号、限长、去重，防刷屏防复读。
3. 发送节流：全局 60 秒窗口插话上限（口令「群聊上限N」）+ 单群随机间隔（口令「聊天间隔A-B」），被@不计数。
4. 群聊总闸：口令「关闭群聊/开启群聊」一键静默/恢复所有群。
5. 群聊主动接话：每条群消息由判定模型决定接不接，接了就走正常模型链路用人格回复（原生实现，不再依赖主动陪伴插件）。

设计要点
1. 不用斜杠命令：框架内置管理员命令已关闭，改由模型通过「工具调用」理解自然语言。
   模型负责辨认「对方是不是在问运行状态」，插件负责硬校验「对方是不是管理员」。
   两层必须分开，否则群里有人用话术就能骗模型泄露运行数据。
2. 这是「多功能工具箱」，状态查询只是里面第一个工具。以后加功能都加在本文件里，
   不新建插件、不重装：采集函数放「采集函数区」，本类里再加一个 @filter.llm_tool 方法，
   复用 self._check() 做权限校验即可。面板上的管理员名单和群聊开关是全工具箱通用的。
3. 状态查询的数据全部来自本机文件，不调用模型、不联网、不消耗字数；不输出密钥、地址、文件路径。
"""

import asyncio
import json
import os
import random
import difflib
import hashlib
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from importlib.metadata import version as pkg_version

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from astrbot.api.event.filter import CustomFilter
from typing import Any

try:  # 主动接话注入上下文用；拿不到就退回为不注入
    from astrbot.core.agent.message import TextPart
except Exception:  # pragma: no cover
    TextPart = None  # type: ignore[assignment]

try:  # 判断消息里的 @ 段用；拿不到就退回类名判断
    from astrbot.core.message.components import At
except Exception:  # pragma: no cover
    At = None  # type: ignore[assignment]

# ------------------------------------------------------------------ 常量区
# 数据目录自动定位：本插件装在 <data>/plugins/<本插件>/ 下，往上两级就是 data。
# 不写死 /AstrBot/data，Linux 容器、Windows、任意部署方式都能对上。
DATA = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
INFO_FILE = os.path.join(DATA, "snowluma_info.json")


def _find_db_file() -> str:
    """自动找 data 目录里最新的 data*.db，避免框架升级换库名后统计静默变 0。"""
    try:
        cands = [
            os.path.join(DATA, n)
            for n in os.listdir(DATA)
            if n.startswith("data") and n.endswith(".db")
            and os.path.isfile(os.path.join(DATA, n))
            and os.path.getsize(os.path.join(DATA, n)) > 0
        ]
        if cands:
            return max(cands, key=os.path.getmtime)
    except Exception:
        pass
    return os.path.join(DATA, "data_v4.db")


DB_FILE = _find_db_file()
CFG_FILE = os.path.join(DATA, "cmd_config.json")
LOG_FILE = os.path.join(DATA, "logs", "astrbot.log")
CST = timezone(timedelta(hours=8))
# 版本号单一来源：注册、控制台接口都读这里；metadata.yaml 由启动自检比对
PLUGIN_VERSION = "1.11.10"
# 插件自有数据目录（市场审查要求：插件状态不得写进 data/config/）
PLUGIN_DATA_DIR = os.path.join(DATA, "plugin_data", "astrbot_plugin_zhiyu_toolbox")
GROUP_REPLY_OFF_FLAG = os.path.join(PLUGIN_DATA_DIR, ".zhiyu_group_reply_off")
GROUP_ALLOW_FILE = os.path.join(PLUGIN_DATA_DIR, ".zhiyu_group_allow")
SEEN_GROUPS_FILE = os.path.join(PLUGIN_DATA_DIR, "seen_groups.json")
FALLBACK_ADMINS = set()  # 兜底管理员：留空=完全跟随主配置

# -------------------------------------------------------------- 采集函数区
def _load_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return {}


def _duration(seconds) -> str:
    """完整写成「2天1小时5分钟」这种，方便和旧状态卡片对照。"""
    seconds = max(0, int(seconds or 0))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    parts = []
    if days:
        parts.append(f"{days}天")
    if hours:
        parts.append(f"{hours}小时")
    parts.append(f"{rest // 60}分钟")
    return "".join(parts)


def _curr_selected_model_id() -> str:
    """用户在面板「模型提供商」里选择的当前使用模型（db preferences.curr_provider）。

    没选/读不到返回空串。这是运行时真正生效的对话模型来源，
    cmd_config 里 agent_runner.model 只是启动兜底，会被面板选择覆盖。
    """
    try:
        con = sqlite3.connect(f"file:{DB_FILE}?mode=ro", uri=True, timeout=5)
        try:
            row = con.execute("select value from preferences where key='curr_provider'").fetchone()
        finally:
            con.close()
        val = row[0] if row else ""
        if isinstance(val, str) and val.strip():
            obj = json.loads(val) if val.strip().startswith("{") else {"val": val.strip()}
            return str(obj.get("val", "") or "")
        return ""
    except Exception:
        return ""


def _model_display() -> dict:
    """当前使用模型的统一显示结果：collect() 与 web_console_get() 共用这一份，
    全流程只读一次数据库，避免「两处各读一次、各叫一个名字」。

    返回字段：
      id        去首尾空格后的完整原始 ID（仅「未登记」态展示给用户），空则 ""
      label     给用户看的中文文案，绝不含英文尾串
      status    hit / unregistered / unselected / read_fail 四态
      read_fail 是否读取失败（数据库异常），与业务状态分开，不再被吞成空串
    """
    try:
        con = sqlite3.connect(f"file:{DB_FILE}?mode=ro", uri=True, timeout=5)
        try:
            row = con.execute("select value from preferences where key='curr_provider'").fetchone()
        finally:
            con.close()
        val = row[0] if row else ""
        if isinstance(val, str) and val.strip():
            s = val.strip()
            if s.startswith("{"):
                obj = json.loads(s)
                raw = obj.get("val", "") if isinstance(obj, dict) else ""
            else:
                raw = s
        else:
            raw = ""
    except Exception:
        return {"id": "", "label": "暂未获取到模型", "status": "read_fail", "read_fail": True}

    rid = ("" if raw is None else str(raw)).strip()
    if (not rid) or rid == "关闭":
        return {"id": "", "label": "未选择模型", "status": "unselected", "read_fail": False}

    # 直接显示用户在「模型提供商」里选中的那个模型（完整模型名/ID），
    # 不再用「快速模型」这类中文别名代号代替，避免一进界面看不出选的是谁。
    return {"id": rid, "label": rid, "status": "hit", "read_fail": False}


def _effective_model(disp: dict, pid: str) -> dict:
    """状态栏显示的模型 = 第三关判断实际使用的模型。

    与陪伴插件 gate3 的解析口径一致（proactive_companion/main.py:1021-1044）：
      具体 ID -> 直接用；"@current" -> 跟随主对话 curr_provider；空 -> 不判定。
    """
    pid = str(pid or "").strip()
    if pid == "@current":
        return dict(disp or {})
    if pid:
        return {"id": pid, "label": pid, "status": "hit", "read_fail": False}
    return {"id": "", "label": "未选择模型", "status": "unselected", "read_fail": False}


def _framework_version() -> str:
    try:
        return pkg_version("astrbot")
    except Exception:
        return "读不到"


def _container_uptime() -> str:
    """用进程 1 的启动时刻算容器已运行多久，不依赖外部命令。"""
    try:
        with open("/proc/1/stat", encoding="utf-8") as f:
            parts = f.read().split()
        ticks = int(parts[21])
        hz = os.sysconf("SC_CLK_TCK") or 100
        with open("/proc/uptime", encoding="utf-8") as f:
            up = float(f.read().split()[0])
        return _duration(up - ticks / hz)
    except Exception:
        return "读不到"


def _uptime_from(raw) -> str:
    """把状态文件里的世界时时间戳换算成「几天几小时几分钟」。"""
    stamp = str(raw or "")[:19]
    if not stamp:
        return "读不到"
    try:
        dt = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        return _duration((datetime.now(timezone.utc) - dt).total_seconds())
    except Exception:
        return "读不到"


def _qq_uptime_session(info: dict) -> str:
    """本次连续运行：按容器最近一次启动时间算，中途停过就重新开始。"""
    return _uptime_from(info.get("started_at"))


def _plugin_count() -> int:
    try:
        root = os.path.join(DATA, "plugins")
        return sum(1 for x in os.listdir(root) if os.path.isdir(os.path.join(root, x)))
    except Exception:
        return 0


_FONT_CACHE = {}


def _recent_errors():
    """只统计当天日志里的 [ERRO]：从文件末尾倒着读，读到昨天就停。

    日志每行开头有日期（[2026-11-27 15:35:04.572]），所以能精确只算当天。
    不再把整个 10MB 日志读进内存，控制台每 30 秒刷新也不会再整读一遍。
    """
    try:
        today = datetime.now(CST).strftime("%Y-%m-%d")
        count = 0
        with open(LOG_FILE, "rb") as f:
            f.seek(0, os.SEEK_END)
            pos = f.tell()
            carry = b""
            while pos > 0:
                step = min(65536, pos)
                pos -= step
                f.seek(pos)
                block = f.read(step) + carry
                parts = block.split(b"\n")
                if pos > 0:
                    carry = parts[0]
                    parts = parts[1:]
                else:
                    carry = b""
                for raw in reversed(parts):
                    if not raw:
                        continue
                    line = raw.decode("utf-8", "replace")
                    m = re.match(r"\[(\d{4}-\d{2}-\d{2}) ", line)
                    if not m:
                        continue
                    day = m.group(1)
                    if day == today:
                        if "[ERRO]" in line:
                            count += 1
                    elif day < today:
                        return count
        return count
    except Exception:
        return None


_CME = None  # current_message_event ContextVar 缓存（老版本框架没有时为 False）


def _current_event():
    """取 AstrBot 当前正在处理的消息事件（ContextVar），取不到返回 None。"""
    global _CME
    if _CME is None:
        try:
            from astrbot.core.platform.astr_message_event import current_message_event as _cme
            _CME = _cme
        except Exception:
            _CME = False
    return _CME or None


_PS_HAS_AGENT_TYPE = None  # provider_stats 是否有 agent_type 列（结果缓存）


def _provider_stats_has_agent_type() -> bool:
    """provider_stats 表是否有 agent_type 列；没有则退回旧口径（全表统计）。"""
    global _PS_HAS_AGENT_TYPE
    if _PS_HAS_AGENT_TYPE is None:
        try:
            con = sqlite3.connect(f"file:{DB_FILE}?mode=ro", uri=True, timeout=5)
            try:
                cols = {row[1] for row in con.execute("pragma table_info(provider_stats)")}
            finally:
                con.close()
            _PS_HAS_AGENT_TYPE = "agent_type" in cols
        except Exception:
            _PS_HAS_AGENT_TYPE = False
    return _PS_HAS_AGENT_TYPE


def _today_stats() -> dict:
    now = datetime.now(CST)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start_utc = start.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    expr = "coalesce(token_input_other,0)+coalesce(token_input_cached,0)+coalesce(token_output,0)"
    empty = {
        "calls": 0, "total": 0, "kinds": {}, "by_model": [],
        "kind_calls": {}, "avg_kinds": {},
        "cached": 0, "input_total": 0, "hit_rate": 0.0,
        "rpm": 0.0, "now": now,
    }
    # 2026-11-18：调用/总耗/RPM 改为「全部真实模型调用」口径 —— 只统计 external 行
    #（消息链路、插件直连的接话判定、上下文压缩、媒体理解等每一次调用都会被记录器写入）。
    # 2026-11-24：缓存命中率改为「主对话链路」口径 —— 只统计框架消息链路的 internal 行
    #（真正聊天回复的调用），不再被接话判定/上下文压缩/媒体理解等辅助调用稀释。
    # 群聊/私聊/均句同样按 internal 行统计，两类行不会重复计数。
    has_at = _provider_stats_has_agent_type()
    all_where = "created_at>=?" + (" and agent_type='external'" if has_at else "")
    reply_where = "created_at>=?" + (" and agent_type='internal'" if has_at else "")
    try:
        con = sqlite3.connect(f"file:{DB_FILE}?mode=ro", uri=True, timeout=5)
        try:
            calls, total, other, cached = con.execute(
                f"select count(*), coalesce(sum({expr}),0), "
                f"coalesce(sum(token_input_other),0), coalesce(sum(token_input_cached),0) "
                f"from provider_stats where {all_where}",
                (start_utc,),
            ).fetchone()
            m_other, m_cached = con.execute(
                f"select coalesce(sum(token_input_other),0), coalesce(sum(token_input_cached),0) "
                f"from provider_stats where {reply_where}",
                (start_utc,),
            ).fetchone()
            kinds = dict(con.execute(
                f"select case when umo like '%GroupMessage%' then '群聊' "
                f"when umo like '%FriendMessage%' then '私聊' else '其它' end, "
                f"coalesce(sum({expr}),0) from provider_stats where {reply_where} group by 1",
                (start_utc,),
            ).fetchall())
            kind_calls = dict(con.execute(
                "select case when instr(umo,'GroupMessage')>0 then '群聊' "
                "when instr(umo,'FriendMessage')>0 then '私聊' else '其它' end, "
                f"count(*) from provider_stats where {reply_where} group by 1",
                (start_utc,),
            ).fetchall())
            by_model = con.execute(
                f"select provider_model, coalesce(sum({expr}),0) from provider_stats "
                f"where {all_where} group by 1 order by 2 desc limit 5",
                (start_utc,),
            ).fetchall()
        finally:
            con.close()
    except Exception:
        return empty
    minutes = max(1, int((now - start).total_seconds() // 60))
    input_total = int(m_other or 0) + int(m_cached or 0)
    hit_rate = (int(m_cached or 0) / input_total * 100) if input_total else 0.0
    return {
        "calls": int(calls or 0),
        "total": int(total or 0),
        "kinds": kinds,
        "kind_calls": kind_calls,
        "avg_kinds": {k: int(kinds.get(k, 0) / n) for k, n in kind_calls.items() if n},
        "by_model": by_model,
        "cached": int(m_cached or 0),
        "input_total": input_total,
        "hit_rate": hit_rate,
        "rpm": (calls or 0) / minutes,
        "now": now,
    }


def _astrbot_proc_uptime() -> str:
    """AstrBot 主进程运行时长（读 /proc），取不到时退回容器时长。"""
    try:
        import os as _os
        clk = _os.sysconf("SC_CLK_TCK")
        with open("/proc/uptime", encoding="utf-8") as f:
            up = float(f.read().split()[0])
        best = None
        for pid in _os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    cmd = f.read().decode("utf-8", "replace")
            except Exception:
                continue
            if "astrbot" not in cmd.lower():
                continue
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as f:
                fields = f.read().split()
            st = int(fields[21]) / clk
            age = up - st
            if best is None or age > best:
                best = age
        if best is None:
            return _container_uptime()
        return _duration(best)
    except Exception:
        pass
    try:
        import psutil
        import datetime as _dt
        best = None
        for pr in psutil.process_iter(["pid", "name", "cmdline", "create_time"]):
            try:
                cmd = " ".join(pr.info.get("cmdline") or [])
                name = str(pr.info.get("name") or "")
                if "astrbot" not in cmd.lower() and "astrbot" not in name.lower():
                    continue
                age = (_dt.datetime.now(_dt.timezone.utc) - _dt.datetime.fromtimestamp(pr.info["create_time"], _dt.timezone.utc)).total_seconds()
                if best is None or age > best:
                    best = age
            except Exception:
                continue
        if best is None:
            return "读不到"
        return _duration(best)
    except Exception:
        return _container_uptime()


# [2026-11-15] WebUI 控制台视图：允许在线修改的配置键与类型钳制
CONSOLE_CONFIG_KEYS = (
    "admin_ids", "allow_group",
    "clean_enabled", "clean_scope", "clean_block_phrases", "clean_bracket_keywords",
    "clean_strip_all_brackets", "clean_strip_unclosed_brackets", "clean_strip_markup_tags",
    "clean_dedupe_seconds", "clean_max_lines", "clean_wave_max", "clean_min_chars",
    "clean_max_chars", "clean_custom_rules", "clean_extra_strip_words",
    "clean_max_chars_private", "clean_max_lines_private", "clean_min_chars_private",
    "clean_skip_prefixes", "clean_verbose_log",
    "send_rate_enabled", "send_rate_window", "send_rate_max",
    "group_gap_enabled", "group_gap_min_seconds", "group_gap_max_seconds",
    "reply_judge_max_per_min", "reply_judge_timeout_sec", "judge_block_topics",
    "proactive_reply_min_length", "proactive_reply_cooldown_minutes", "proactive_reply_context_messages",
    "gate_scope_mode", "gate_group_ids",
    "status_keywords", "status_push_enabled", "status_push_times",
    "status_push_groups", "status_push_users", "status_push_umos",
    "silent_allow_at", "silent_enabled", "silent_hours",
)
_CONSOLE_INT_RANGE = {
    "clean_dedupe_seconds": (0, 86400),
    "clean_max_lines": (0, 20),
    "clean_wave_max": (0, 10),
    "clean_min_chars": (0, 100),
    "clean_max_chars": (0, 2000),
    "clean_max_chars_private": (-1, 2000),
    "clean_max_lines_private": (-1, 20),
    "clean_min_chars_private": (-1, 100),
    "send_rate_window": (1, 3600),
    "send_rate_max": (1, 999),
    "group_gap_min_seconds": (0, 3600),
    "group_gap_max_seconds": (0, 3600),
    "reply_judge_max_per_min": (1, 30),
    "reply_judge_timeout_sec": (5, 60),
    "proactive_reply_min_length": (0, 100),
    "proactive_reply_cooldown_minutes": (0, 120),
    "proactive_reply_context_messages": (2, 30),
}
_CONSOLE_BOOL_KEYS = {
    "allow_group", "clean_enabled", "clean_strip_all_brackets",
    "clean_strip_unclosed_brackets", "clean_strip_markup_tags", "clean_verbose_log",
    "send_rate_enabled", "group_gap_enabled", "silent_allow_at", "status_push_enabled", "silent_enabled",
}
_CONSOLE_ENUM = {
    "clean_scope": ("all", "group", "private"),
    "gate_scope_mode": ("all", "list"),
}

# 新开关在旧配置里不存在时按「开」处理，保持升级前的原有行为。
_CONSOLE_BOOL_DEFAULT = {
    "send_rate_enabled": True,
    "group_gap_enabled": True,
    "status_push_enabled": False,
    "silent_allow_at": True,
    "silent_enabled": False,
}
# 控制台字符串配置缺省值（配置里没写时给 UI 一个合理初值）
_CONSOLE_STR_DEFAULT = {
    "gate_scope_mode": "all",
    "gate_group_ids": "",
    "status_keywords": "",  # 空 = 用代码里的默认词表 DEFAULT_STATUS_KEYWORDS
    "status_push_times": "09:00",
    "status_push_groups": "",
    "status_push_users": "",
    "status_push_umos": "",
    "silent_hours": "02:00-10:00",
    "judge_block_topics": "",
}


def _console_sanitize(key, val):
    """按 schema 类型钳制控制台提交来的配置值；不合法返回 None（不覆盖）。"""
    try:
        if key in _CONSOLE_BOOL_KEYS:
            return bool(val)
        if key in _CONSOLE_INT_RANGE:
            lo, hi = _CONSOLE_INT_RANGE[key]
            return max(lo, min(hi, int(val)))
        s = str(val)
        if key in _CONSOLE_ENUM:
            return s if s in _CONSOLE_ENUM[key] else None
        return s
    except Exception:
        return None


_SILENT_JITTER_MIN = 10  # 静默时段起止每天随机偏移的上限（分钟）


def _hhmm_to_min(s):
    h, m = s.strip().split(":")
    return int(h) * 60 + int(m)


def _silent_jitter(day_str, idx, which):
    """对同一天、同一时段边界生成稳定随机的 -10~+10 分钟偏移（无状态，隔天自动换）。"""
    digest = hashlib.md5(("%s|%d|%s" % (day_str, idx, which)).encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % (2 * _SILENT_JITTER_MIN + 1) - _SILENT_JITTER_MIN


def _silent_windows(ranges_raw, now=None):
    """解析静默时段，并把起止时间按天加随机偏移，返回 [(起, 止, 是否跨午夜), ...]。"""
    raw = str(ranges_raw or "").strip()
    if not raw:
        return []
    if now is None:
        now = datetime.now(CST)
    day = now.strftime("%Y-%m-%d")
    wins = []
    for idx, part in enumerate(raw.replace("，", ",").split(",")):
        seg = part.strip()
        if not seg or "-" not in seg:
            continue
        a, b = seg.split("-", 1)
        try:
            t1 = _hhmm_to_min(a)
            t2 = _hhmm_to_min(b)
        except Exception:
            continue
        cross = t1 > t2
        # 跨午夜窗口（如 23:30-07:00）的跨度要绕回一天计算，否则 span 为负数，
        # 随机偏移条件永远不成立——跨午夜时段就失去了每天 ±10 分钟的浮动。
        span = (t2 + 1440) - t1 if cross else t2 - t1
        # 短窗口（< 20 分钟）不加随机偏移：否则起止各 ±10 分钟容易把窗口挤没
        if span >= 2 * _SILENT_JITTER_MIN:
            t1 += _silent_jitter(day, idx, "s")
            t2 += _silent_jitter(day, idx, "e")
            if not cross and t1 > t2:
                t1 = t2  # 偏移把短窗口翻折时收拢为一点
        # 偏移后把边界钳制在 [0,1439]，避免越过 0/1440 导致起止判定失效
        t1 = max(0, min(1439, t1))
        t2 = max(0, min(1439, t2))
        wins.append((t1, t2, cross))
    return wins


def _silent_window_str(ranges_raw, now=None):
    """今天的实际静默窗口文本，用于日志展示。"""
    if now is None:
        now = datetime.now(CST)
    fmt = lambda m: "%02d:%02d" % (int(m) // 60 % 24, int(m) % 60)
    return ", ".join("%s-%s" % (fmt(t1), fmt(t2)) for t1, t2, _cross in _silent_windows(ranges_raw, now)) or "无"


def _in_silent_hours(ranges_raw, now=None) -> bool:
    """判断当前时间是否落在静默时段内（起止带每天 ±10 分钟随机偏移）。"""
    if now is None:
        now = datetime.now(CST)
    cur = now.hour * 60 + now.minute
    for t1, t2, cross in _silent_windows(ranges_raw, now):
        if cross:
            if cur >= t1 or cur < t2:  # 跨午夜，如 23:00-07:00
                return True
        elif t1 <= cur < t2:
            return True
    return False


def collect() -> dict:
    """汇总所有状态数据。以后加新功能时，可复用这里的采集结果。"""
    info = _load_json(INFO_FILE)
    disp = _model_display()
    return {
        "has_sl": bool(info),
        "framework": _framework_version(),
        "qq_version": info.get("version") or "读不到",
        "qq_platform": info.get("platform") or "读不到",
        "system_uptime": _uptime_from(info.get("system_booted_at")),
        "qq_uptime_session": _qq_uptime_session(info),
        "container_uptime": _container_uptime(),
        "astrbot_uptime": _astrbot_proc_uptime(),
        "plugins": _plugin_count(),
        "model_display": disp,
        "errors": _recent_errors(),
        "stats": _today_stats(),
    }


# [2026-11-11] 管理员查状态直出：命中问法且是管理员时直接发卡片并终止事件，
# 不进模型、不写会话历史、不进记忆库。关键词从严，没命中原样放行。
# 触发关键词改为可在控制台配置（status_keywords，逗号分隔），留空用默认词表。
DEFAULT_STATUS_KEYWORDS = (
    "查下状态", "查一下状态", "查状态", "看下状态", "看看状态", "查看状态",
    "状态卡", "运行状态", "跑了多久", "跑得多久", "跑多久", "跑了多久了",
    "运行多久了", "跑得怎么样", "用了多少token", "用了多少 token", "用了多少字",
    "装了几个插件", "服务还正常", "有没有报错", "限流次数", "哪个模型最费",
    "今天用了多少", "现在用的是哪个模型",
)
_STATUS_RE_CACHE = {"key": None, "re": None}


def status_direct_re(config=None):
    """按配置 status_keywords 动态编译触发正则；逗号分隔，留空用默认词表。"""
    raw = ""
    try:
        raw = str((config or {}).get("status_keywords") or "").strip()
    except Exception:
        raw = ""
    words = [w.strip() for w in raw.replace("，", ",").split(",") if w.strip()]
    if not words:
        words = list(DEFAULT_STATUS_KEYWORDS)
    key = "|".join(words)
    if _STATUS_RE_CACHE["key"] != key:
        try:
            _STATUS_RE_CACHE["re"] = re.compile("|".join(re.escape(w) for w in words))
        except Exception:
            _STATUS_RE_CACHE["re"] = re.compile("|".join(re.escape(w) for w in DEFAULT_STATUS_KEYWORDS))
        _STATUS_RE_CACHE["key"] = key
    return _STATUS_RE_CACHE["re"]


def _parse_id_list(raw) -> set:
    """把逗号/空格分隔的 ID 串解析成去重集合。"""
    if isinstance(raw, (list, tuple)):
        items = [str(x) for x in raw]
    else:
        items = str(raw or "").replace("，", ",").replace(" ", ",").split(",")
    out = set()
    for x in items:
        x = x.strip()
        if x:
            out.add(x)
    return out


def _parse_time_list(raw) -> list:
    """解析每日发送时间，形如 08:00,20:00；最多 8 个，非法项忽略。"""
    if isinstance(raw, (list, tuple)):
        items = [str(x) for x in raw]
    else:
        items = str(raw or "").replace("，", ",").replace("；", ",").replace(" ", ",").split(",")
    out = []
    for x in items:
        x = x.strip()
        m = re.match(r"^(\d{1,2}):(\d{1,2})$", x)
        if not m:
            continue
        hh, mm = int(m.group(1)), int(m.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            s = "%02d:%02d" % (hh, mm)
            if s not in out:
                out.append(s)
    return out[:8]

def format_card(d: dict) -> str:
    # 2026-11-12 用户样板 v2：带分隔线，新增群/私聊次数与 LLM 调用次数。
    # 2026-11-18：去掉 LLM 行；「调用」= 今日 00:00 起所有真实发生的模型调用次数（含消息链路、
    #             插件直连的接话判定、上下文压缩、媒体理解等每一次调用，即 provider_stats 的
    #             agent_type='external' 行，由本插件给所有 provider 打的用量记录器逐次写入）；
    #             「总耗」= 这些调用的全部 token。群聊/私聊/均句仍按消息链路（internal）口径。
    # 均句消耗 = 该会话类型今日总 token 除以该类型请求次数，纯数量平均，不按缓存价格折算。
    # 数字列对齐：带「万」的宽值用单制表符，窄值用双制表符，token 列自动对齐。
    s = d["stats"]
    kind_calls = s.get("kind_calls") or {}
    avg = s.get("avg_kinds") or {}

    def _t(n) -> str:
        n = int(n or 0)
        return f"{n / 10000:.2f}万" if n >= 10000 else f"{n:,}"

    def _avg(k):
        return _t(avg.get(k) or 0)

    def _row(label, val):
        sep = "\t" if "万" in val else "\t\t"
        return f"{label}：{val}{sep}tokens"

    hh = f"{s['now'].hour:02d}"
    mm = f"{s['now'].minute:02d}"
    pct = chr(37)
    EQ = "=" * 23
    DASH = "-" * 40
    head = ["SL 状态" if d.get("has_sl") else "运行状态", EQ]
    if d.get("has_sl"):
        head += [f"版本: SL {d['qq_version']}", f"平台: {d['qq_platform']}"]
    head.append(f"系统运行: {d['system_uptime']}")
    if d.get("has_sl"):
        head.append(f"SL 进程: {d['qq_uptime_session']}")
    head += [
        f"AS状态: {d.get('astrbot_uptime') or d['container_uptime']}",
        EQ,
    ]
    return "\n".join(head + [
        "今日token用量：",
        f"（直至 {hh}:{mm}）",
        f"群聊次数：{int(kind_calls.get('群聊', 0))}次",
        f"私聊次数：{int(kind_calls.get('私聊', 0))}次",
        DASH,
        _row("群聊一共消耗", _t(s['kinds'].get('群聊', 0))),
        _row("群聊均句消耗", _avg('群聊')),
        _row("私聊一共消耗", _t(s['kinds'].get('私聊', 0))),
        _row("私聊均句消耗", _avg('私聊')),
        DASH,
        f"总用量： {_t(s['total'])}\ttokens",
        f"调用：{int(s['calls'])}次",
        f"主对话缓存命中率： {s['hit_rate']:.1f}" + pct,
        f"RPM： {s['rpm']:.1f}",
        EQ,
    ])



def render_status_image(d: dict):
    """用 Pillow 把状态卡画成田字格表格图片，返回 PNG 字节；PIL 不可用时返回 None。

    纯本地绘图：数据来自 collect()，不调用模型、不联网、不耗 token。
    字体用容器自带的 Noto Sans CJK；对齐为像素级，不受 QQ 字体影响。
    """
    try:
        from io import BytesIO
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        return None
    s = d["stats"]
    kind_calls = s.get("kind_calls") or {}
    avg = s.get("avg_kinds") or {}

    def _t(n) -> str:
        n = int(n or 0)
        return f"{n / 10000:.2f}万" if n >= 10000 else f"{n:,}"

    rows_a = []
    if d.get("has_sl"):
        rows_a.append(("版本", f"SL {d['qq_version']}"))
        rows_a.append(("平台", str(d["qq_platform"])))
    rows_a.append(("系统运行", str(d["system_uptime"])))
    if d.get("has_sl"):
        rows_a.append(("SL 进程", str(d["qq_uptime_session"])))
    rows_a.append(("AS状态", str(d.get("astrbot_uptime") or d["container_uptime"])))
    rows_a.append(("插件", str(d["plugins"])))
    rows_b = [
        ("群聊", f"{int(kind_calls.get('群聊') or 0)} 次 · {_t(s['kinds'].get('群聊', 0))} tokens"),
        ("私聊", f"{int(kind_calls.get('私聊') or 0)} 次 · {_t(s['kinds'].get('私聊', 0))} tokens"),
        ("均句", f"群 {_t(avg.get('群聊', 0))} · 私 {_t(avg.get('私聊', 0))}"),
        ("调用", f"{int(s['calls'])} 次"),
        ("主对话缓存", f"{s['hit_rate']:.1f}%"),
        ("RPM", f"{s['rpm']:.1f}"),
        ("总耗", f"{_t(s['total'])} tokens"),
    ]
    hh = f"{s['now'].hour:02d}"
    mm = f"{s['now'].minute:02d}"

    W, M = 680, 20
    col1 = 190
    row_h, head_h, title_h, foot_h = 54, 58, 84, 46
    rows = rows_a + rows_b
    H = title_h + head_h + row_h * len(rows) + foot_h
    img = Image.new("RGB", (W, H), "#0b0e13")
    dr = ImageDraw.Draw(img)
    def _font(size):
        if size in _FONT_CACHE:
            return _FONT_CACHE[size]
        bundled = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
        if os.path.isdir(bundled):
            for n in sorted(os.listdir(bundled)):
                if n.lower().endswith((".ttf", ".otf", ".ttc")):
                    try:
                        f = ImageFont.truetype(os.path.join(bundled, n), size)
                        _FONT_CACHE[size] = f
                        return f
                    except Exception:
                        continue
        names = [
            "NotoSansCJK-Bold.ttc", "NotoSansCJKsc-Bold.otf",
            "NotoSansCJK-Regular.ttc", "NotoSansCJKsc-Regular.otf",
            "msyhbd.ttc", "msyh.ttc", "simhei.ttf", "simsun.ttc",
        ]
        dirs = [
            "/usr/share/fonts/opentype/noto/",
            "/usr/share/fonts/truetype/noto/",
            "/usr/share/fonts/noto-cjk/",
            "C:/Windows/Fonts/",
            os.path.expanduser("~/AppData/Local/Microsoft/Windows/Fonts/"),
        ]
        for d in dirs:
            for n in names:
                fp = d + n
                if os.path.exists(fp):
                    try:
                        f = ImageFont.truetype(fp, size)
                        _FONT_CACHE[size] = f
                        return f
                    except Exception:
                        continue
        _FONT_CACHE[size] = None
        return None
    f_title = _font(38)
    f_head = _font(27)
    f_cell = _font(26)
    f_small = _font(22)
    if not (f_title and f_head and f_cell and f_small):
        return None

    dr.text((W // 2, 18), "机器人运行状态", font=f_title, fill="#f8fafc", anchor="ma")

    ty = title_h - 12
    tw = W - M * 2
    bh = head_h + row_h * len(rows)
    dr.rectangle([M, ty, M + tw, ty + bh], fill="#151a21")
    dr.rectangle([M, ty, M + tw, ty + head_h], fill="#232a33")

    line = "#566171"
    dr.line([M, ty, M + tw, ty], fill=line, width=2)
    dr.line([M, ty + bh, M + tw, ty + bh], fill=line, width=2)
    dr.line([M, ty + head_h, M + tw, ty + head_h], fill=line, width=2)
    split_y = ty + head_h + row_h * len(rows_a)
    dr.line([M, split_y, M + tw, split_y], fill=line, width=3)
    vx = M + col1
    dr.line([vx, ty, vx, ty + bh], fill=line, width=2)

    def cell(x, cy, text, font, color="#e5e7eb"):
        dr.text((x, cy), text, font=font, fill=color, anchor="lm")

    cy = ty + head_h // 2
    cell(M + 16, cy, "项目", f_head, "#9aa4b2")
    cell(vx + 16, cy, "当前", f_head, "#9aa4b2")
    for i, (k, v) in enumerate(rows):
        ry = ty + head_h + row_h * i
        if i:
            dr.line([M, ry, M + tw, ry], fill="#2c3440", width=1)
        cy = ry + row_h // 2
        cell(M + 16, cy, k, f_cell, "#9aa4b2")
        cell(vx + 16, cy, v, f_cell, "#f8fafc")

    dr.text((W // 2, ty + bh + (H - ty - bh) // 2), f"截至 {hh}:{mm}", font=f_small, fill="#9aa4b2", anchor="ma")

    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()



# ---------------------------------------------- 第三个功能：发言清洗（发送前）
# 全部规则都能在面板「知喻工具箱」设置里改，改完立即生效，不用重启。
_CLEAN_BLOCK_DEFAULT = (
    "（安静旁听，不回复）,（安静旁听）,（不回）,（不回复）,安静旁听，不回复,"
    "我选择不回复,（沉默）,保持沉默"
)
_CLEAN_BRACKET_DEFAULT = (
    "探头,旁听,不回,安静,沉默,笑,摊手,挠头,歪头,眨眼,小声,轻声,顿了顿,愣,叹气,"
    "脸红,害羞,凑近,转身,抱膝,趴,嘟囔,嘀咕,扶额,摇头,点头"
)
_CLEAN_SKIP_DEFAULT = ""
_CLEAN_EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF]")
_CLEAN_BRACKET_RE = re.compile(r"[（(【\[][^）)】\]]{0,40}[）)】\]]")
_CLEAN_STAR_RE = re.compile(r"\*[^*\n]{1,40}\*")
_CLEAN_PUNCT_RE = re.compile(r"[\s，,。.!！?？~～、；;…·\-—]+")
_CLEAN_REFUSE_RE = re.compile(r"</?\s*refuse\s*/?>", re.I)
# 模型偶尔自造的包裹标签（如 <reply>…</reply>）：开/闭、成对/半截都删，
# 防止字面标签发进 QQ、再写进会话历史被模型照抄扩散。
_CLEAN_FAKE_TAG_RE = re.compile(r"</?\s*(?:reply|think|thought|output|response|answer|speech|say|msg|message)\s*/?>", re.I)
_CLEAN_DEDUPE_JUNK_RE = re.compile(r"[（）()\[\]【】\"'“”‘’:：#*&^/\\|]+")


def _dedupe_key(text: str) -> str:
    """把一句话压成比较用的骨架：去掉表情、标点和波浪号，只留实质内容。

    这样「好呀~」「好呀！😊」「好 呀」会算同一句，但意思不同的话不会误判。
    """
    s = _CLEAN_EMOJI_RE.sub("", str(text or ""))
    s = s.replace("\ufe0f", "").replace("\u200d", "")
    s = _CLEAN_DEDUPE_JUNK_RE.sub("", s)
    return _CLEAN_PUNCT_RE.sub("", s).lower()


def _clean_words(raw, default: str) -> list:
    """把设置框里用逗号或换行分隔的词，拆成干净的词表。"""
    return [x.strip() for x in re.split(r"[,\n]+", str(raw if raw is not None else default)) if x.strip()]


def _clean_int(cfg, key: str, default: int, low: int, high: int) -> int:
    try:
        value = int(cfg.get(key, default))
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def clean_outgoing_text(text: str, cfg: dict) -> tuple:
    """纯函数：清洗一条发言。返回 (清洗后文本, 动作列表)；空文本代表整条不发送。

    只处理文字，不碰图片等其它消息组件；不调用模型、不联网、不写文件。
    """
    actions = []
    s = str(text or "").strip()
    if not s:
        return "", actions
    for prefix in _clean_words(cfg.get("clean_skip_prefixes"), _CLEAN_SKIP_DEFAULT):
        if s.startswith(prefix):
            return s, actions  # 状态卡片等结构化内容原样放行

    # 0.5) <refuse/> 标签：模型自主选择这轮不说话；去掉标签后无实质内容就不发送
    refuse_rest = _CLEAN_REFUSE_RE.sub("", s)
    if refuse_rest != s and not _CLEAN_PUNCT_RE.sub("", refuse_rest):
        return "", ["<refuse/> 主动拒答"]

    # 0.6) 删模型自造的包裹标签（见 _CLEAN_FAKE_TAG_RE 注释）
    s2 = _CLEAN_FAKE_TAG_RE.sub("", s)
    if s2 != s:
        s = s2.strip()
        actions.append("删自造标签")

    # 1) 占位词：整条只是「不回复」的意思时，直接不发
    blocks = _clean_words(cfg.get("clean_block_phrases"), _CLEAN_BLOCK_DEFAULT)
    probe = s
    for word in blocks:
        probe = probe.replace(word, "")
    if not _CLEAN_PUNCT_RE.sub("", probe):
        return "", ["占位不发送"]
    for word in blocks:
        if word in s:
            s = s.replace(word, "")
            actions.append("去占位")

    # 2) 括号 / 星号包着的动作神态
    strip_all = bool(cfg.get("clean_strip_all_brackets", False))
    keywords = _clean_words(cfg.get("clean_bracket_keywords"), _CLEAN_BRACKET_DEFAULT)

    def _bracket_sub(match):
        chunk = match.group(0)
        return "" if (strip_all or any(k in chunk for k in keywords)) else chunk

    s2 = _CLEAN_BRACKET_RE.sub(_bracket_sub, s)
    if s2 != s:
        s = s2
        actions.append("删括号动作")
    s2 = _CLEAN_STAR_RE.sub("", s)
    if s2 != s:
        s = s2
        actions.append("删星号动作")
    # 没写完的半截括号动作（如「(笑死」），只在整条末尾时才删，避免误伤正文
    if bool(cfg.get("clean_strip_unclosed_brackets", True)):
        s2 = re.sub(r"[（(【\[][^）)】\]]{0,20}$", "", s)
        if s2 != s:
            s = s2
            actions.append("删半截括号")
    # 表情包插件的分类标签（完整 &&happy&& 或残缺 &&see），用本地正则清，
    # 不交给陪伴插件的正则执行器（那边有执行预算，长文本会超时导致发送失败）。
    if bool(cfg.get("clean_strip_markup_tags", True)):
        s2 = re.sub(r"&&[A-Za-z0-9_-]*&{0,2}", "", s)
        if s2 != s:
            s = s2
            actions.append("删配图标签")

    # 3) 自己写的替换规则：每行「查找=>替换」，替换留空就是删掉
    for line in re.split(r"[;\n]+", str(cfg.get("clean_custom_rules") or "")):
        if "=>" not in line:
            continue
        find, replace = (part.strip() for part in line.split("=>", 1))
        if find and find in s:
            s = s.replace(find, replace)
            actions.append(f"自定义:{find}")

    # 3.5) 用户自定义清洗词/标签：命中直接删（普通词或 <标签> 都行）
    extra_words = _clean_words(cfg.get("clean_extra_strip_words"), "")
    if extra_words:
        s2 = s
        for w in extra_words:
            s2 = s2.replace(w, "")
        if s2 != s:
            s = s2.strip()
            actions.append("删自定义词")

    # 4) 空行合并 + 最多几行
    s = re.sub(r"[ \t]*\n[ \t]*", "\n", s)
    s2 = re.sub(r"\n{2,}", "\n", s)
    if s2 != s:
        s = s2
        actions.append("并空行")
    lines = [part.strip() for part in s.split("\n") if part.strip()]
    max_lines = _clean_int(cfg, "clean_max_lines", 2, 0, 10)
    if max_lines and len(lines) > max_lines:
        if max_lines == 1:
            lines = [" ".join(lines)]
        else:
            lines = [" ".join(lines[: max_lines - 1]), " ".join(lines[max_lines - 1 :])]
        actions.append("并段")
    s = "\n".join(lines).strip()

    # 5) 波浪号只留前 N 个
    wave_max = _clean_int(cfg, "clean_wave_max", 1, 0, 10)
    kept, buf = 0, []
    for ch in s:
        if ch in "~～":
            kept += 1
            if kept <= wave_max:
                buf.append(ch)
            elif "压波浪号" not in actions:
                actions.append("压波浪号")
        else:
            buf.append(ch)
    s = re.sub(r"[ \t]{2,}", " ", "".join(buf)).strip()

    # 5.5) 人设要求句末不写句号：只剥结尾的一个句号，不动句中标点
    s = s.rstrip()
    if s.endswith("。"):
        s = s[:-1].rstrip()
        actions.append("剥句尾句号")


    # 6) 一条最多多少字：超了优先保留完整的第一句，再不行才硬截
    max_chars = _clean_int(cfg, "clean_max_chars", 50, 0, 500)
    if max_chars and len(s) > max_chars:
        cut = s[:max_chars]
        stop = re.search(r"[。！？!?]", cut)
        if stop and stop.end() >= 10:
            s = cut[: stop.end()]
        else:
            # 人设卡要求句末不写句号，句号断点经常不存在；退一步在最后一个
            # 逗号/顿号/分号处断开，保住完整分句，避免把话切在半截。
            breaks = [cut.rfind(ch) for ch in "，,、；;"]
            comma = max(breaks) if breaks else -1
            if comma >= 15:
                s = cut[:comma]
            else:
                s = cut.rstrip("，,、；; ")
        actions.append(f"限长{max_chars}字")

    # 7) 太短 / 清洗后没内容，就不发
    min_chars = _clean_int(cfg, "clean_min_chars", 0, 0, 50)
    plain = _CLEAN_PUNCT_RE.sub("", s)
    if not plain:
        return "", actions + ["清洗后为空不发送"]
    if min_chars and len(plain) < min_chars:
        return "", actions + [f"短于{min_chars}字不发送"]
    return s, actions


# ------------------------------------------------ 群聊主动接话（原生，不依赖陪伴插件）
# 准入过滤器：同步、无 IO、绝不抛异常；真正的「接不接」由模型判定决定。
_AUTO_REPLY_KEY = "zhiyu_toolbox_auto_reply_umo"
# 管理员命令的回复：不做清洗、不占限流额度、不参与去重
_ADMIN_CMD_KEY = "zhiyu_toolbox_admin_cmd_reply"
_AUTO_REPLY_CMD_RE = re.compile(
    r"^(查状态|查询状态|跑多久|运行多久|今天用|关闭群聊|开启群聊|群聊上限|"
    r"聊天间隔|关闭聊天间隔|查看聊天间隔|状态播报|测试播报|播报状态)"
)
_TOOLBOX_REF = None  # type: ignore[var-annotated]
# 被补丁改过的 provider 类，terminate() 时按这份名单还原
_PATCHED_PROVIDER_CLASSES = []
# 被补丁改过的平台事件类（流式发送防线），terminate() 时同样还原
_PATCHED_STREAM_CLASSES = []


class GroupAutoReplyFilter(CustomFilter):
    """群聊主动接话准入：filter 通过才进入 group_auto_reply 处理器。"""

    def filter(self, event: AstrMessageEvent, cfg: Any) -> bool:
        plugin = _TOOLBOX_REF
        if plugin is None:
            return False
        try:
            return bool(plugin.auto_reply_preflight(event))
        except Exception as exc:
            logger.warning(f"[zhiyu_toolbox] 主动接话准入判定失败: {exc!r}")
            return False


# ---------------------------------------------------------------- 插件主体
@register(
    "astrbot_plugin_zhiyu_toolbox",
    "知喻",
    "知喻的多功能工具箱：状态查询、发言清洗、发送节流、群聊总闸，支持聊天口令直改，带 WebUI 控制台视图",
    PLUGIN_VERSION,
)



class ZhiyuToolbox(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        # 合规迁移：旧版把总闸/白名单标记写在 data/config/，按审查要求挪到 plugin_data/
        try:
            os.makedirs(PLUGIN_DATA_DIR, exist_ok=True)
            for _old, _new in (
                (os.path.join(DATA, "config", ".zhiyu_group_reply_off"), GROUP_REPLY_OFF_FLAG),
                (os.path.join(DATA, "config", ".zhiyu_group_allow"), GROUP_ALLOW_FILE),
            ):
                if os.path.exists(_old) and not os.path.exists(_new):
                    os.replace(_old, _new)
        except Exception as exc:
            logger.warning("[zhiyu_toolbox] 标记文件迁移失败: " + repr(exc))
        # 复述检测用的短期记忆：按会话记最近收到的原话、自己发出去的原话
        self._recent_src_text = {}
        self._recent_own_text = {}
        # send_message_to_user 走框架旁路直发，普通回复的节流闸管不到它，这里补上
        self._patch_smtu_throttle()
        # 群聊主动接话（原生）：内存账本与全局引用
        global _TOOLBOX_REF
        _TOOLBOX_REF = self
        self._auto_reply_times = {}    # umo -> 上次主动接话时间戳
        self._auto_reply_msg_ids = {}  # message_id -> 时间戳（去重）
        self._auto_ctx_msgs = {}       # gid -> [(ts, sender, text)] 最近群聊记录
        self._auto_send_times = []     # 判定预检：全局发送窗口
        self._auto_last_gap = {}       # 判定预检：单群上次接话
        self._auto_gap_wait = {}       # 判定预检：本群这一段应等的随机秒数（发出时抽定）
        self._gap_wait = {}            # 普通回复/工具直发：本群这一段应等的随机秒数
        # WebUI 控制台视图（views/console/index.html）的后端接口
        self._register_console_api()
        # 全局模型用量采集：给所有 provider 打记录器（状态卡「调用/总耗」数据源）
        self._usage_rec_warned = False
        self._install_usage_recorder()
        self._install_stream_guard()
        self._check_metadata_version()

    # ------------------------------------------------------------------
    # 全局模型用量采集（2026-11-18）
    # 给所有 chat provider 的 text_chat / text_chat_stream 套一层记录器：
    # 每一次真实发生的模型调用（消息链路、插件直连的接话判定、上下文压缩、
    # 媒体理解、知识库修复等）都逐次写入 provider_stats（agent_type='external'）。
    # 框架消息链路自己仍会记 agent_type='internal'（按消息轮聚合），两者独立：
    # 状态卡的「调用/总耗/缓存/RPM/哪个模型最费」读 external 行，
    # 「群聊/私聊/均句」仍读 internal 行，互不重复计数。
    # ------------------------------------------------------------------

    def _install_usage_recorder(self) -> int:
        """给当前已加载的所有 chat provider 类打补丁，返回本次新接管的类数。"""
        pm = getattr(self.context, "provider_manager", None)
        insts = list(getattr(pm, "provider_insts", None) or [])
        patched = 0
        for prov in insts:
            cls = type(prov)
            if getattr(cls, "_zhiyu_usage_patched", False):
                continue
            try:
                # 原始方法挂在类上，terminate() 才能还原；重载不会丢，也不会钉住旧实例
                if not hasattr(cls, "_zhiyu_orig_chat"):
                    cls._zhiyu_orig_chat = cls.text_chat
                    cls._zhiyu_orig_stream = cls.text_chat_stream
                cls.text_chat = self._make_usage_chat_wrapper(cls._zhiyu_orig_chat)
                cls.text_chat_stream = self._make_usage_stream_wrapper(cls._zhiyu_orig_stream)
                cls._zhiyu_usage_patched = True
                if cls not in _PATCHED_PROVIDER_CLASSES:
                    _PATCHED_PROVIDER_CLASSES.append(cls)
                patched += 1
            except Exception as exc:
                logger.warning(f"[zhiyu_toolbox] 用量统计接管 {cls.__name__} 失败: {exc!r}")
        if patched:
            logger.info(f"[zhiyu_toolbox] 全局模型用量统计已接管 {patched} 个 provider 类")
        return patched

    # ------------------------------------------------------------------
    # 版本号自检：代码常量与控制台接口共用 PLUGIN_VERSION；
    # metadata.yaml 是框架要求的独立文件，启动时比对，漏改会打警告日志。
    # ------------------------------------------------------------------

    def _check_metadata_version(self) -> None:
        try:
            meta_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "metadata.yaml")
            meta_ver = ""
            with open(meta_path, encoding="utf-8") as fh:
                for line in fh:
                    if line.strip().startswith("version:"):
                        meta_ver = line.split(":", 1)[1].strip().strip("'\"")
                        break
            if meta_ver and meta_ver != PLUGIN_VERSION:
                logger.warning(
                    f"[zhiyu_toolbox] 版本号不一致：代码 {PLUGIN_VERSION}，metadata {meta_ver}，请同步"
                )
        except Exception as exc:
            logger.warning(f"[zhiyu_toolbox] 版本号自检失败: {exc!r}")

    # ------------------------------------------------------------------
    # 流式输出防线（2026-11-27）
    # QQ 适配器的 send_streaming 会把分片直接交给平台，不经过 on_decorating_result，
    # 所以流式一开，清洗/限流/去重全部失效。这里在发送前把整条流收齐，
    # 复用 clean_outgoing 同一套规则处理，再交给原发送逻辑。
    # QQ 本身不支持真流式，适配器按句子分段发，观感基本不变。
    # ------------------------------------------------------------------

    def _install_stream_guard(self) -> None:
        try:
            from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
                AiocqhttpMessageEvent,
            )
        except Exception as exc:
            logger.warning(f"[zhiyu_toolbox] 流式防线跳过：找不到 QQ 事件类（{exc!r}）")
            return
        cls = AiocqhttpMessageEvent
        if getattr(cls, "_zhiyu_stream_patched", False):
            if cls not in _PATCHED_STREAM_CLASSES:
                _PATCHED_STREAM_CLASSES.append(cls)
            return
        try:
            cls._zhiyu_orig_send_streaming = cls.send_streaming
            cls.send_streaming = self._make_stream_guard(cls._zhiyu_orig_send_streaming)
            cls._zhiyu_stream_patched = True
            _PATCHED_STREAM_CLASSES.append(cls)
            logger.info("[zhiyu_toolbox] 已接管流式发送：清洗/限流/去重同样生效")
        except Exception as exc:
            logger.warning(f"[zhiyu_toolbox] 流式防线安装失败: {exc!r}")

    def _make_stream_guard(self, orig):
        async def guarded_stream(event_self, generator, use_fallback=False):
            tb = _TOOLBOX_REF
            if tb is None:
                return await orig(event_self, generator, use_fallback=use_fallback)
            return await tb._send_streaming_guarded(event_self, generator, orig, use_fallback)

        return guarded_stream

    async def _send_streaming_guarded(self, event, generator, orig, use_fallback):
        if event.get_extra(_ADMIN_CMD_KEY) or not bool(self.config.get("clean_enabled", True)):
            return await orig(event, generator, use_fallback=use_fallback)
        try:
            from astrbot.api.event import MessageChain, MessageEventResult
        except ImportError:  # pragma: no cover
            from astrbot.core.message.message_event_result import (
                MessageChain,
                MessageEventResult,
            )
        parts = []
        try:
            async for chunk in generator:
                if chunk is None:
                    continue
                typ = getattr(chunk, "type", None)
                if typ == "break":
                    continue
                if typ and typ not in ("llm_result", "general_result", "plain", ""):
                    # 工具提示、思考过程等非正文分片：照原样即时发出，不混进正文清洗
                    try:
                        await event.send(chunk)
                    except Exception as exc:
                        logger.warning(f"[zhiyu_toolbox] 流式非正文分片发送失败: {exc!r}")
                    continue
                if getattr(chunk, "chain", None):
                    parts.extend(chunk.chain)
        except Exception:
            raise
        if not parts:
            return None
        chain = MessageChain(chain=list(parts))
        try:
            chain.squash_plain()
        except Exception:
            pass
        saved = event.get_result()
        tmp = MessageEventResult(chain=list(chain.chain))
        event.set_result(tmp)
        try:
            # 复用普通发送的最后一道：清洗、单群间隔、每分钟上限、重复句去重
            await self.clean_outgoing(event)
            kept = list(tmp.chain)
        finally:
            if saved is not None:
                event.set_result(saved)
            else:
                event.clear_result()
        if not kept:
            return None

        async def one_chunk():
            yield MessageChain(chain=kept)

        return await orig(event, one_chunk(), use_fallback=use_fallback)

    def _make_usage_chat_wrapper(self, orig):
        async def usage_chat(provider_self, *args, **kwargs):
            t0 = time.time()
            resp = None
            err = None
            try:
                resp = await orig(provider_self, *args, **kwargs)
                return resp
            except Exception as exc:
                err = exc
                raise
            finally:
                # 永远指向当前实例：插件重载后不会继续用已卸载的旧对象
                tb = _TOOLBOX_REF
                if tb is not None:
                    await tb._record_external_usage(provider_self, resp, err, t0)

        return usage_chat

    def _make_usage_stream_wrapper(self, orig):
        async def usage_stream(provider_self, *args, **kwargs):
            t0 = time.time()
            last = None
            err = None
            try:
                async for chunk in orig(provider_self, *args, **kwargs):
                    last = chunk
                    yield chunk
            except Exception as exc:
                err = exc
                raise
            finally:
                tb = _TOOLBOX_REF
                if tb is not None:
                    await tb._record_external_usage(provider_self, last, err, t0)

        return usage_stream

    async def _record_external_usage(self, provider, resp, err, t0) -> None:
        """把一次模型调用的用量写入 provider_stats（agent_type='external'）。"""
        try:
            usage = getattr(resp, "usage", None)
            tu = {
                "input_other": int(getattr(usage, "input_other", 0) or 0) if usage else 0,
                "input_cached": int(getattr(usage, "input_cached", 0) or 0) if usage else 0,
                "output": int(getattr(usage, "output", 0) or 0) if usage else 0,
            }
            ev = None
            cme = _current_event()
            if cme is not None:
                try:
                    ev = cme.get(None)
                except Exception:
                    ev = None
            umo = getattr(ev, "unified_msg_origin", "") if ev is not None else ""
            pc = getattr(provider, "provider_config", None) or {}
            try:
                pid = pc.get("id", "") or provider.meta().id
            except Exception:
                pid = ""
            try:
                model = provider.get_model() or ""
            except Exception:
                model = ""
            db = self.context.conversation_manager.db
            await db.insert_provider_stat(
                umo=umo or "external",
                provider_id=pid or "unknown",
                provider_model=model,
                status="error" if err else "completed",
                stats={"token_usage": tu, "start_time": t0, "end_time": time.time()},
                agent_type="external",
            )
        except Exception as exc:
            if not getattr(self, "_usage_rec_warned", False):
                self._usage_rec_warned = True
                logger.warning(f"[zhiyu_toolbox] 模型用量写入 provider_stats 失败（仅提示一次）: {exc!r}")

    async def _usage_rescan_loop(self) -> None:
        """provider 支持热重载：定期补接管新出现的 provider 类。"""
        while True:
            try:
                await asyncio.sleep(60)
                self._install_usage_recorder()
            except asyncio.CancelledError:
                return
            except Exception:
                pass

    def _patch_smtu_throttle(self):
        """接管框架工具 send_message_to_user：它不经过 on_decorating_result，
        普通回复的频率/间隔闸管不到；这里在工具入口前做同样的节流判定。"""
        try:
            from astrbot.core.tools.message_tools import SendMessageToUserTool
        except Exception as exc:
            logger.warning(f"[zhiyu_toolbox] 未能导入 send_message_to_user，节流未接管: {exc!r}")
            return
        # 原始方法挂在框架类上：插件重载/禁用时能还原，不会一直连着旧实例
        if not hasattr(SendMessageToUserTool, "_zhiyu_orig_call"):
            SendMessageToUserTool._zhiyu_orig_call = SendMessageToUserTool.call
        original_call = SendMessageToUserTool._zhiyu_orig_call

        async def throttled_call(tool_self, context, **kwargs):
            tb = _TOOLBOX_REF  # 每次调用都取当前实例，重载后不会用旧配置
            if tb is not None:
                ok, reason = tb._smtu_throttle_check(context, kwargs)
                if not ok:
                    return f"error: {reason}"
            return await original_call(tool_self, context, **kwargs)

        SendMessageToUserTool.call = throttled_call
        SendMessageToUserTool._zhiyu_throttled = True
        logger.info("[zhiyu_toolbox] 已接管 send_message_to_user：群聊插话同样受频率/间隔限制")

    # ------------------------------------------------------------ 第三关判定
    def _judge_provider(self, provider_id: str):
        """解析判定模型：具体ID / @current(跟随面板当前模型) / 空=不判定。"""
        provider_id = str(provider_id or "").strip()
        if provider_id == "@current":
            provider_id = (_curr_selected_model_id() or "").strip()
        if not provider_id:
            return None
        try:
            provider = self.context.get_provider_by_id(provider_id)
        except Exception:
            provider = None
        if provider is None or not hasattr(provider, "text_chat"):
            return None
        return provider

    def _judge_block_terms(self) -> list:
        """解析「不接的词语/话题」：逗号/顿号/分号/换行分隔，去空去重。"""
        terms = []
        raw = str(self.config.get("judge_block_topics", "") or "")
        for ch in "，、；;":
            raw = raw.replace(ch, ",")
        raw = raw.replace(chr(13), ",").replace(chr(10), ",")
        for part in raw.split(","):
            t = part.strip()
            if t and t not in terms:
                terms.append(t)
        return terms

    async def judge_group_message(self, event: AstrMessageEvent) -> bool:
        """第三关判定：问一次模型「这句值不值得接」。True=放行，False=这轮沉默。

        概率海选已移除：工具箱原生监听对每条候选群消息都会调用这里
        （主动陪伴插件若被启用也会桥接到这里），由判定模型统一决定接不接。
        判定提示词、模型选择、日志都在工具箱，
        并自带每分钟判定次数上限（滑动窗口），避免把模型打到 429。
        没配判定模型 → 群聊不接话（返回 False）；
        主裁判超时/报错/输出看不懂 → 自动换「备用裁判模型」再判一次；
        两个都失败 → 默认放行，绝不影响正常聊天。
        """
        provider = self._judge_provider(self.config.get("gate3_provider_id", ""))
        if provider is None:
            # 概率海选已移除：没有判定模型就不再随机放行，群聊保持沉默
            logger.info("[zhiyu_toolbox] 第三关判定：没配置判定模型，这条群消息不接话")
            return False
        # 不接的词语/话题：先本地硬筛（不花判定次数、不调模型），再进限流与模型判定
        try:
            sender = event.get_sender_name() or ""
        except Exception:
            sender = ""
        text = str(getattr(event, "message_str", "") or "").strip()[:200]
        block_terms = self._judge_block_terms()
        if block_terms:
            low = text.lower()
            hit = next((t for t in block_terms if t.lower() in low), None)
            if hit:
                logger.info(f"[zhiyu_toolbox] 第三关判定：命中不接词「{hit}」，这条群消息不接话")
                return False
        cap = _clean_int(self.config, "reply_judge_max_per_min", 10, 1, 30)
        now = time.monotonic()
        q = getattr(self, "_judge_times", None)
        if q is None:
            q = []
            self._judge_times = q
        while q and now - q[0] > 60:
            q.pop(0)
        if len(q) >= cap:
            logger.info(f"[zhiyu_toolbox] 第三关判定：本分钟已到上限{cap}次，本条不接话")
            return False
        q.append(now)
        prompt = (
            "你是群聊观察员，判断机器人要不要接下面这句群消息。\n"
            "接：有具体内容、带情绪、玩梗可接、或在跟机器人说话。\n"
            "不接：纯灌水、无实义、刷屏、明显说给别人听、接了也只是凑数。\n"
        )
        if block_terms:
            prompt += "另外，出现以下词语或聊到以下话题一律不接：" + "、".join(block_terms) + "\n"
        prompt += '只输出 JSON：{"reply": true} 或 {"reply": false}\n\n'
        prompt += f"发送者：{sender}\n消息：{text}"
        timeout = _clean_int(self.config, "reply_judge_timeout_sec", 20, 5, 60)

        # 主裁判失败/超时/输出解析不了 → 自动换备用裁判（控制台可单独选）
        chain = [provider]
        fb_id = str(self.config.get("gate3_fallback_provider_id", "") or "").strip()
        if fb_id:
            fb = self._judge_provider(fb_id)
            if fb is not None and fb is not provider:
                chain.append(fb)
        for idx, prov in enumerate(chain):
            label = "主裁判" if idx == 0 else "备用裁判"
            use_timeout = timeout if idx == 0 else max(5, min(timeout, 10))
            try:
                resp = await asyncio.wait_for(prov.text_chat(prompt=prompt), timeout=use_timeout)
            except Exception as exc:
                logger.warning(
                    f"[zhiyu_toolbox] 第三关{label}调用失败（{use_timeout}s）: {exc!r}"
                )
                continue
            out = str(getattr(resp, "completion_text", "") or "")
            verdict = self._parse_judge_verdict(out)
            if verdict is None:
                logger.warning(f"[zhiyu_toolbox] 第三关{label}输出看不懂: {out[:60]!r}")
                continue
            logger.info(f"[zhiyu_toolbox] 第三关判定（{label}）: reply={verdict} raw={out[:60]!r}")
            return verdict
        logger.warning("[zhiyu_toolbox] 第三关判定：主裁判和备用裁判都没成功，本条默认放行")
        return True

    @staticmethod
    def _parse_judge_verdict(out: str):
        """解析裁判输出。优先读 JSON 里的 reply 字段，其次严格匹配 "reply: true/false"。

        只要没法确定是「接」还是「不接」就返回 None，交给备用裁判再判；
        不再用「回复里出现 true 就算接」这种模糊判断，避免把 false 读成 true。
        """
        s = str(out or "").strip()
        if not s:
            return None
        m = re.search(r"\{.*?\}", s, re.S)
        if m:
            try:
                data = json.loads(m.group(0))
                if isinstance(data, dict) and "reply" in data:
                    val = data["reply"]
                    if isinstance(val, bool):
                        return val
                    if isinstance(val, (int, float)):
                        return bool(val)
                    t = str(val).strip().lower()
                    if t in ("true", "yes", "1", "接", "是"):
                        return True
                    if t in ("false", "no", "0", "不接", "否"):
                        return False
            except Exception:
                pass
        m2 = re.search(r"\breply\b\s*[:：]\s*(true|false|yes|no|1|0)\b", s, re.I)
        if m2:
            return m2.group(1).lower() in ("true", "yes", "1")
        return None

    # ---------------- 群聊主动接话（工具箱原生） ----------------

    # ----------------------------------- 消息段 / @ 识别（跨平台稳健版） ----
    def _message_segments(self, event: AstrMessageEvent) -> list:
        """拿到消息里的全部消息段。优先用框架的 get_messages()，失败再退回读 message_obj。"""
        try:
            segs = event.get_messages()
            if segs:
                return list(segs)
        except Exception:
            pass
        return getattr(getattr(event, "message_obj", None), "message", None) or []

    def _at_qq(self, event: AstrMessageEvent):
        """返回消息里@到的 QQ 号（字符串）。@全体返回 'all'；没有@返回 None。

        用框架的 isinstance(mc, At) 判断，不依赖类名，跨平台更稳；
        某些适配器没暴露 At 类时退回类名/属性名判断。
        """
        for mc in self._message_segments(event):
            if At is not None and isinstance(mc, At):
                return str(getattr(mc, "qq", "") or "")
            # 兼容：某些适配器没暴露 At 类时退回类名判断
            if type(mc).__name__ in ("At", "AtComponent", "Mention"):
                qq = str(
                    getattr(mc, "qq", "")
                    or getattr(mc, "target", "")
                    or getattr(mc, "user_id", "")
                    or ""
                )
                if qq:
                    return qq
        return None

    def _mentions_other(self, event: AstrMessageEvent) -> bool:
        """消息在@别人（不是机器人也不是全体）→ 不插嘴。"""
        self_id = str(event.get_self_id() or "")
        for mc in self._message_segments(event):
            if At is not None and isinstance(mc, At):
                qq = str(getattr(mc, "qq", "") or "")
                if qq and qq != "all" and qq != self_id:
                    return True
            elif type(mc).__name__ in ("At", "AtComponent", "Mention"):
                qq = str(
                    getattr(mc, "qq", "")
                    or getattr(mc, "target", "")
                    or getattr(mc, "user_id", "")
                    or ""
                )
                if qq and qq != "all" and qq != self_id:
                    return True
        return False

    def _looks_like_command(self, text: str) -> bool:
        t = str(text or "").strip()
        if not t or t.startswith(("/", "!", "！", "#", "。")):
            return True
        return bool(_AUTO_REPLY_CMD_RE.match(t))

    def _capture_group_message(self, event: AstrMessageEvent) -> None:
        """记录每个群最近的消息（内存、限量），主动接话时注入上下文。"""
        try:
            gid = str(event.get_group_id() or "")
            text = str(getattr(event, "message_str", "") or "").strip()
            if not gid or not text:
                return
            try:
                sender = str(event.get_sender_name() or "")[:20]
            except Exception:
                sender = ""
            buf = self._auto_ctx_msgs.get(gid)
            if buf is None:
                buf = []
                self._auto_ctx_msgs[gid] = buf
            buf.append((time.time(), sender, text[:120]))
            if len(buf) > 24:
                del buf[:-24]
            if len(self._auto_ctx_msgs) > 200:
                keep = sorted(
                    self._auto_ctx_msgs.items(),
                    key=lambda kv: kv[1][-1][0] if kv[1] else 0.0,
                    reverse=True,
                )[:100]
                self._auto_ctx_msgs = dict(keep)
        except Exception:
            pass

    def _gap_seconds_for(self, gid: str, wait_map: dict) -> int:
        """取本群这一段等待应等的随机秒数。

        关键：随机值在「上一次真正发出去」时就抽定并保存，之后每次判定都用同一个值，
        不再每来一条消息重抽一次——否则隔 16 秒可能放行、隔 26 秒反而被丢。
        """
        gmin = _clean_int(self.config, "group_gap_min_seconds", 0, 0, 3600)
        gmax = _clean_int(self.config, "group_gap_max_seconds", 0, 0, 3600)
        if gmax < gmin:
            gmax = gmin
        if not gmin or not gid:
            return 0
        val = wait_map.get(gid)
        if val is None:
            val = random.randint(gmin, gmax)
            wait_map[gid] = val
        return int(val)

    def _pick_next_gap(self, gid: str, wait_map: dict) -> None:
        """一条消息真正发出去后调用：抽定下一次要等的随机秒数。"""
        gmin = _clean_int(self.config, "group_gap_min_seconds", 0, 0, 3600)
        gmax = _clean_int(self.config, "group_gap_max_seconds", 0, 0, 3600)
        if gmax < gmin:
            gmax = gmin
        if not gmin or not gid:
            wait_map.pop(gid, None)
            return
        wait_map[gid] = random.randint(gmin, gmax)

    def _auto_throttle_ok(self, umo: str) -> bool:
        """判定前的节流预检（只读不记账）：全局窗口或单群间隔没到就不浪费判定。"""
        win = _clean_int(self.config, "send_rate_window", 60, 1, 3600)
        cap = _clean_int(self.config, "send_rate_max", 4, 1, 999)
        now = time.monotonic()
        q = self._auto_send_times
        while q and now - q[0] > win:
            q.pop(0)
        if len(q) >= cap:
            return False
        gid = str(umo).rsplit(":", 1)[-1]
        if gid:
            gap = self._gap_seconds_for(gid, self._auto_gap_wait)
            if gap and now - self._auto_last_gap.get(gid, 0.0) < gap:
                return False
        return True

    def auto_reply_preflight(self, event: AstrMessageEvent) -> bool:
        """主动接话准入预检（同步）。通过后还要过模型判定才真的接。"""
        if not bool(self.config.get("proactive_reply_enabled", False)):
            return False
        if not bool(self.config.get("gate3_enabled", True)):
            return False
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if "GroupMessage" not in umo:
            return False
        if getattr(event, "is_at_or_wake_command", False):
            return False
        try:
            if str(event.get_sender_id() or "") == str(event.get_self_id() or ""):
                return False
        except Exception:
            pass
        self._capture_group_message(event)  # 无条件记录，回复时好注入上下文
        text = str(getattr(event, "message_str", "") or "").strip()
        min_len = _clean_int(self.config, "proactive_reply_min_length", 2, 0, 100)
        if len(text) < min_len:
            return False
        if self._mentions_other(event) or self._looks_like_command(text):
            return False
        mid = ""
        try:
            mid = str(getattr(event.message_obj, "message_id", "") or "")
        except Exception:
            mid = ""
        now = time.time()
        if mid:
            if mid in self._auto_reply_msg_ids:
                return False
            self._auto_reply_msg_ids[mid] = now
            if len(self._auto_reply_msg_ids) > 500:
                cut = now - 600
                self._auto_reply_msg_ids = {
                    k: v for k, v in self._auto_reply_msg_ids.items() if v > cut
                }
        cooldown = _clean_int(self.config, "proactive_reply_cooldown_minutes", 10, 0, 120)
        if cooldown > 0 and now - self._auto_reply_times.get(umo, 0.0) < cooldown * 60:
            return False
        if not self._auto_throttle_ok(umo):
            return False
        return True

    @filter.custom_filter(GroupAutoReplyFilter)
    async def group_auto_reply(self, event: AstrMessageEvent):
        """群聊主动接话：模型判定说「值得接」→ 交给正常 LLM 链路用人格回复。"""
        try:
            umo = str(event.unified_msg_origin or "")
            if not await self.judge_group_message(event):
                mid = ""
                try:
                    mid = str(getattr(event.message_obj, "message_id", "") or "")
                except Exception:
                    mid = ""
                if mid:
                    self._auto_reply_msg_ids.pop(mid, None)
                return
            self._auto_reply_times[umo] = time.time()
            self._auto_send_times.append(time.monotonic())
            gid = umo.rsplit(":", 1)[-1]
            self._auto_last_gap[gid] = time.monotonic()
            self._pick_next_gap(gid, self._auto_gap_wait)
            event.set_extra(_AUTO_REPLY_KEY, umo)
            event.is_at_or_wake_command = True
            logger.info(f"[zhiyu_toolbox] 主动接话判定通过，交给模型回复: {umo}")
        except Exception as exc:
            logger.warning(f"[zhiyu_toolbox] 主动接话处理失败（不影响正常聊天）: {exc!r}")

    @filter.on_llm_request()
    async def inject_auto_reply_context(self, event: AstrMessageEvent, req: Any) -> None:
        """主动接话触发时，把最近群聊上下文临时注入本次请求（不进历史）。"""
        try:
            if TextPart is None:
                return
            umo = event.get_extra(_AUTO_REPLY_KEY)
            if not umo:
                return
            gid = str(umo).rsplit(":", 1)[-1]
            msgs = self._auto_ctx_msgs.get(gid) or []
            limit = _clean_int(self.config, "proactive_reply_context_messages", 12, 2, 30)
            recent = msgs[-limit:]
            if not recent:
                return
            body = "\n".join(f"{s or '群友'}：{t}" for _ts, s, t in recent)
            if len(body) > 1200:
                body = "…\n" + body[-1200:]
            block = (
                "<chat_context>\n以下是本群最近的聊天记录，帮助你理解上下文；"
                "不要逐条复述，也不要提及这些记录本身：\n" + body + "\n</chat_context>\n"
                "<reply_hint>\n你现在是在群聊里主动接话（没有人@你）。"
                "请用平时的语气自然地接一句，简短（一般不超过40个字），"
                "别抢话、别突兀、别重复别人刚说过的话。\n</reply_hint>"
            )
            req.extra_user_content_parts.append(TextPart(text=block).mark_as_temp())
        except Exception as exc:
            logger.warning(f"[zhiyu_toolbox] 注入群聊上下文失败: {exc!r}")

    def _smtu_throttle_check(self, context, kwargs) -> tuple[bool, str]:
        """send_message_to_user 的节流判定，与普通回复共用同一套窗口/间隔账本。
        返回 (是否放行, 拦截原因)。"""
        try:
            event = context.context.event
            umo = str(event.unified_msg_origin or "")
        except Exception:
            return True, ""
        if "GroupMessage" not in umo:
            return True, ""
        try:
            self_id = str(event.get_self_id() or "")
            msgs = getattr(getattr(event, "message_obj", None), "message", None) or []
            for mc in msgs:
                if type(mc).__name__ == "At" and str(getattr(mc, "qq", "")) == self_id:
                    return True, ""
        except Exception:
            pass
        gid = umo.rsplit(":", 1)[-1]
        session = str(kwargs.get("session") or "")
        if session and ":" in session:
            parts = session.split(":")
            if len(parts) >= 3 and "GroupMessage" in parts[1]:
                gid = parts[-1]
        win = _clean_int(self.config, "send_rate_window", 60, 1, 3600)
        cap = _clean_int(self.config, "send_rate_max", 4, 1, 999)
        now = time.monotonic()
        gap = self._gap_seconds_for(gid, self._gap_wait) if gid else 0
        lastg = getattr(self, "_last_gap_send", None)
        if lastg is None:
            lastg = {}
            self._last_gap_send = lastg
        if gap and gid and now - lastg.get(gid, 0.0) < gap:
            logger.info(f"[zhiyu_toolbox] send_message_to_user 拦截：单群间隔未到（{gid}）")
            return False, "群聊插话间隔未到，本条未发送，请稍后再试"
        # 恢复原顺序：工具直发先记单群间隔，再查全局窗口（按需求保留原行为）
        if gap and gid:
            lastg[gid] = now
            self._pick_next_gap(gid, self._gap_wait)
        q = getattr(self, "_send_times", None)
        if q is None:
            q = []
            self._send_times = q
        while q and now - q[0] > win:
            q.pop(0)
        if len(q) >= cap:
            logger.info(f"[zhiyu_toolbox] send_message_to_user 拦截：插话超速（{win}s内{cap}条）")
            return False, "群聊发言频率已达上限，本条未发送，请稍后再试"
        q.append(now)
        return True, ""

    def _admins(self) -> set[str]:
        """优先用插件配置，留空则跟随主配置的管理员名单。"""
        raw = str(self.config.get("admin_ids") or "").strip()
        if raw:
            return {x.strip() for x in raw.split(",") if x.strip()}
        ids = _load_json(CFG_FILE).get("admins_id") or []
        return {str(x) for x in ids} or set(FALLBACK_ADMINS)

    def _check(self, event: AstrMessageEvent, scope: str = "admin", allow_in_group=None):
        """工具箱通用权限硬校验，以后每个新功能开头都调它，绝不交给模型判断。

        scope：
          admin    —— 默认。只认管理员，身份用真实 QQ 号比对，模型说了不算。
          everyone —— 所有人都能用，只给不带任何运行数据的功能（如闲聊小工具）。
        allow_in_group：
          None     —— 默认。跟随面板上「允许在群里使用管理工具」这个总开关。
          True/False —— 单个功能要强制指定时才传，一般不用。
        """
        if scope != "admin":
            return True, ""
        sender = str(event.get_sender_id() or "")
        if sender not in self._admins():
            return False, "对方不是管理员"
        group = str(event.get_group_id() or "")
        allow = bool(self.config.get("allow_group", False)) if allow_in_group is None else bool(allow_in_group)
        if group and not allow:
            return False, "当前设置只允许私聊使用"
        return True, ""

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=400000)
    async def group_reply_gate(self, event: AstrMessageEvent):
        # 群聊回复总闸：
        # 1) .zhiyu_group_reply_off 存在 → 总闸关闭；gate_group_ids 里勾选的是豁免群：
        #    豁免群照常聊天，其余群全部静默。
        # 2) .zhiyu_group_allow 存在 → 只放行文件里列出的群号，其余群消息直接终止。
        # priority 400000 高于陪伴插件 240000 与状态卡 300000。
        # 顺带记录见过的群（群号→会话ID/群名），供控制台选群、定时状态播报解析目标。
        try:
            gid = str(event.get_group_id() or "")
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            if gid and umo:
                self._note_seen_group(gid, umo, event)
            if self._silent_active():
                # 静默时段：群里不主动接话、不回复（管理员口令在 450000 已先处理）。
                # silent_allow_at 开启时，被@机器人的消息仍然放行，走正常回复链路。
                if bool(self.config.get("silent_allow_at", True)) and self._at_self(event):
                    return
                event.stop_event()
                _ts = time.time()
                if _ts - float(getattr(self, "_silent_last_log", 0) or 0) > 60:
                    self._silent_last_log = _ts
                    if bool(self.config.get("silent_allow_at", True)):
                        logger.info("[zhiyu_toolbox] 静默时段（今日实际 %s）：仅暂停主动接话，被@仍回复" % _silent_window_str(self.config.get("silent_hours")))
                    else:
                        logger.info("[zhiyu_toolbox] 静默时段（今日实际 %s）：已暂停所有群聊回复" % _silent_window_str(self.config.get("silent_hours")))
                return
            if os.path.exists(GROUP_REPLY_OFF_FLAG):
                ids = _parse_id_list(self.config.get("gate_group_ids"))
                if gid and gid in ids:
                    return  # 豁免群：总闸关闭也照常聊天
                event.stop_event()
                return
            if os.path.exists(GROUP_ALLOW_FILE):
                try:
                    with open(GROUP_ALLOW_FILE, encoding="utf-8") as fh:
                        allowed = {ln.strip() for ln in fh if ln.strip()}
                except Exception:
                    allowed = None
                if allowed:
                    if gid and gid not in allowed:
                        event.stop_event()
        except Exception:
            pass


    @filter.event_message_type(filter.EventMessageType.ALL, priority=450000)
    async def group_gate_switch(self, event: AstrMessageEvent):
        # 管理员口令入口(450000 先于总闸 400000 执行):
        # 1) 关闭群聊/开启群聊 → 增删总闸 flag 文件(总闸读闸的写入口)。
        # 2) 聊天间隔A-B / 聊天间隔A → 设置单群随机插话间隔(秒),立即生效并落盘。
        # 3) 关闭聊天间隔 → 单群间隔置 0;查看聊天间隔 → 报当前区间。
        try:
            raw = str(event.get_message_str() or "")
            text = re.sub(r"\[.*?\]", "", raw).strip()
            # 群聊里的管理口令必须真实@机器人；没@就当作普通聊天，不执行也不吞消息
            if str(event.get_group_id() or "") and not self._at_self(event):
                return
            m = re.match(r"^聊天间隔\s*(\d+)(?:\s*-\s*(\d+))?$", text)
            if text in ("关闭聊天间隔", "聊天间隔关闭"):
                ok, _ = self._check(event)
                if not ok:
                    return
                event.set_extra(_ADMIN_CMD_KEY, True)
                self.config["group_gap_min_seconds"] = 0
                self.config["group_gap_max_seconds"] = 0
                self._persist_config()
                await event.send(event.plain_result("单群插话间隔已关闭,恢复固定节奏~"))
                event.stop_event()
                logger.info("[zhiyu_toolbox] 聊天间隔调整: 关闭")
                return
            if text in ("查看聊天间隔", "聊天间隔多少"):
                ok, _ = self._check(event)
                if not ok:
                    return
                event.set_extra(_ADMIN_CMD_KEY, True)
                lo = _clean_int(self.config, "group_gap_min_seconds", 0, 0, 3600)
                hi = _clean_int(self.config, "group_gap_max_seconds", 0, 0, 3600)
                if lo <= 0:
                    msg = "当前没有单群间隔限制(已关闭)~"
                else:
                    msg = "当前单群插话间隔:%d~%d 秒(随机)~" % (lo, hi)
                await event.send(event.plain_result(msg))
                event.stop_event()
                return
            if m:
                ok, _ = self._check(event)
                if not ok:
                    return
                event.set_extra(_ADMIN_CMD_KEY, True)
                lo = int(m.group(1))
                hi = int(m.group(2)) if m.group(2) else lo
                if hi < lo:
                    lo, hi = hi, lo
                if lo <= 0:
                    self.config["group_gap_min_seconds"] = 0
                    self.config["group_gap_max_seconds"] = 0
                    msg = "单群插话间隔已关闭,恢复固定节奏~"
                else:
                    self.config["group_gap_min_seconds"] = lo
                    self.config["group_gap_max_seconds"] = hi
                    msg = "单群插话间隔已设为 %d~%d 秒(随机)~" % (lo, hi)
                self._persist_config()
                await event.send(event.plain_result(msg))
                event.stop_event()
                logger.info("[zhiyu_toolbox] 聊天间隔调整: " + msg)
                return
            # 群聊每分钟硬上限口令：群聊上限N 设置;查看群聊上限/群聊上限多少 报当前值
            mcap = re.match(r"^群聊上限\s*(\d+)$", text)
            if mcap:
                ok, _ = self._check(event)
                if not ok:
                    return
                event.set_extra(_ADMIN_CMD_KEY, True)
                cap = max(1, min(999, int(mcap.group(1))))
                self.config["send_rate_max"] = cap
                self._persist_config()
                await event.send(event.plain_result("群聊每分钟插话上限已设为 %d 条~" % cap))
                event.stop_event()
                logger.info("[zhiyu_toolbox] 群聊上限调整: %d 条/分钟" % cap)
                return
            if text in ("查看群聊上限", "群聊上限多少"):
                ok, _ = self._check(event)
                if not ok:
                    return
                event.set_extra(_ADMIN_CMD_KEY, True)
                cap = _clean_int(self.config, "send_rate_max", 4, 1, 999)
                win = _clean_int(self.config, "send_rate_window", 60, 1, 3600)
                await event.send(event.plain_result(
                    "当前群聊插话上限:%d 条/%d 秒(所有群共享,被@不计数)~" % (cap, win)))
                event.stop_event()
                return
            if text not in ("关闭群聊", "开启群聊", "打开群聊"):
                return
            ok, _ = self._check(event)
            if not ok:
                return
            event.set_extra(_ADMIN_CMD_KEY, True)
            if text == "关闭群聊":
                with open(GROUP_REPLY_OFF_FLAG, "w", encoding="utf-8") as fh:
                    fh.write("off")
                await event.send(event.plain_result("群聊总闸已关闭,除勾选豁免群外全部静默~"))
            else:
                if os.path.exists(GROUP_REPLY_OFF_FLAG):
                    os.remove(GROUP_REPLY_OFF_FLAG)
                await event.send(event.plain_result("群聊总闸已开启,恢复群聊~"))
            event.stop_event()
            logger.info("[zhiyu_toolbox] 群聊总闸开关: " + text)
        except Exception as exc:
            logger.warning("[zhiyu_toolbox] 总闸开关失败: " + repr(exc))

    def _persist_config(self):
        # 把 self.config 当前值写回配置文件,改完重启也不丢。
        # 统一走框架 save_config() 正规途径,不再手写 data/config 文件(市场审查要求)。
        try:
            if hasattr(self.config, "save_config"):
                self.config.save_config()
            else:
                logger.warning("[zhiyu_toolbox] 当前框架 config 不支持 save_config(),配置未落盘")
        except Exception as exc:
            logger.warning("[zhiyu_toolbox] 配置落盘失败: " + repr(exc))


    # ------------------------------------------------- WebUI 控制台视图
    def _register_console_api(self):
        # 视图页通过 bridge 调 /api/v1/plugins/extensions/<插件名>/console；
        # 同时注册全名与短名路由，兼容不同入口的 pluginName 传参。
        routes = {
            "/astrbot_plugin_zhiyu_toolbox/console",
            "/zhiyu_toolbox/console",
        }
        try:
            for route in routes:
                self.context.register_web_api(
                    route, self.web_console_get, ["GET"], "工具箱控制台：读状态与配置")
                self.context.register_web_api(
                    route, self.web_console_post, ["POST"], "工具箱控制台：保存配置/总闸开关")
            logger.info("[zhiyu_toolbox] 控制台视图 API 已注册: " + ", ".join(sorted(routes)))
        except Exception as exc:
            logger.warning("[zhiyu_toolbox] 控制台视图 API 注册失败: " + repr(exc))

    def _chat_model_options(self):
        """全部对话模型实例（provider/model），供裁判模型下拉选择。"""
        out = []
        try:
            pm = getattr(self.context, "provider_manager", None)
            for inst in list(getattr(pm, "provider_insts", None) or []):
                try:
                    m = inst.meta()
                    mid = str(getattr(m, "id", "") or "")
                    if mid:
                        out.append({"id": mid, "label": mid})
                except Exception:
                    continue
        except Exception:
            pass
        out.sort(key=lambda x: x["id"])
        return out

    async def _list_known_umos(self):
        """AstrBot 全部对话来源：会话 + 发件人 + 别名三张表去重，按最近活跃排序。"""
        db = self.context.conversation_manager.db
        try:
            from sqlalchemy import select, func
            from sqlmodel import col
            from astrbot.core.db.po import ConversationV2, UmoSender, UmoAlias
            sources = (
                select(col(ConversationV2.user_id).label("umo"), col(ConversationV2.updated_at).label("updated_at"))
                .union_all(
                    select(col(UmoSender.umo).label("umo"), col(UmoSender.updated_at).label("updated_at")),
                    select(col(UmoAlias.umo).label("umo"), col(UmoAlias.updated_at).label("updated_at")),
                )
                .subquery()
            )
            async with db.get_db() as session:
                result = await session.execute(
                    select(sources.c.umo)
                    .where(sources.c.umo.is_not(None), sources.c.umo != "")
                    .group_by(sources.c.umo)
                    .order_by(func.max(sources.c.updated_at).desc(), sources.c.umo.asc())
                )
                raw = [str(row[0]) for row in result.fetchall()]
        except Exception:
            convs = await db.get_all_conversations(page=1, page_size=500)
            raw = []
            for c in convs:
                u = str(getattr(c, "user_id", "") or "")
                if u and u not in raw:
                    raw.append(u)
        out = []
        for umo in raw:
            parts = umo.split(":")
            if len(parts) < 3:
                continue
            plat = parts[0] or ""
            # webchat 是 WebUI 聊天页的临时会话（每次访问生成一个 uuid），不是真实聊天对象，不进选择列表
            if plat.lower() == "webchat":
                continue
            mtype = (parts[1] or "").lower()
            if "group" in mtype:
                kind = "group"
            elif "friend" in mtype or "private" in mtype:
                kind = "private"
            else:
                kind = "other"
            out.append((umo, kind, ":".join(parts[2:]), plat))
        return out

    async def web_console_get(self):
        try:
            snap = collect()
            st = snap.get("stats")
            if isinstance(st, dict) and st.get("now") is not None:
                st["now"] = str(st["now"])
            cfg = {k: self.config.get(k, _CONSOLE_STR_DEFAULT.get(k, _CONSOLE_BOOL_DEFAULT.get(k))) for k in CONSOLE_CONFIG_KEYS}
            # 模型判定 + 主动接话总开关已原生挪进工具箱配置，不再依赖主动陪伴插件。
            gate3 = {"found": True, "enabled": bool(self.config.get("gate3_enabled", True)),
                     "provider_id": str(self.config.get("gate3_provider_id", "") or ""),
                     "fallback_provider_id": str(self.config.get("gate3_fallback_provider_id", "") or ""),
                     "block_topics": str(self.config.get("judge_block_topics", "") or "")}
            proactive = {
                "enabled": bool(self.config.get("proactive_reply_enabled", False)),
            }
            disp = snap.get("model_display") or {}
            gate3["current_model_id"] = disp.get("id", "")
            gate3["current_model_label"] = disp.get("label") or "暂未获取到模型"

            # 状态栏「当前使用模型」与第三关判断模型同源，规则见 _effective_model()。
            _eff = _effective_model(disp, gate3.get("provider_id", ""))
            snap["model_display"] = _eff
            gate3["effective_model_id"] = _eff.get("id", "")
            gate3["effective_model_label"] = _eff.get("label", "")

            if gate3["provider_id"] == "@current":
                gate3["provider_display"] = "当前使用模型（" + gate3["current_model_label"] + "）"
            elif gate3["provider_id"]:
                gate3["provider_display"] = gate3["provider_id"]
            else:
                gate3["provider_display"] = ""
            # 见过的群：给「总闸生效范围」和「定时播报选群」用，最近活跃的排前面。
            seen = getattr(self, "_seen_groups", None)
            if not seen:
                seen = self._load_seen_groups()
            seen_list = []
            try:
                for _gid, _ent in sorted(seen.items(), key=lambda kv: int(kv[1].get("last_seen", 0)), reverse=True):
                    seen_list.append({
                        "id": str(_gid),
                        "name": str(_ent.get("name", "")),
                        "last_seen": int(_ent.get("last_seen", 0)),
                    })
            except Exception:
                seen_list = []
            return {"status": "ok", "data": {
                "version": PLUGIN_VERSION,
                "gate_off": os.path.exists(GROUP_REPLY_OFF_FLAG),
                "snapshot": snap,
                "config": cfg,
                "gate3": gate3,
                "proactive": proactive,
                "models": self._chat_model_options(),
                "seen_groups": seen_list,
            }}
        except Exception as exc:
            return {"status": "error", "message": repr(exc)}

    async def web_console_post(self):
        try:
            from astrbot.api.web import request as _webreq
            body = await _webreq.json({}) or {}
            action = str(body.get("action") or "save_config")
            if action == "gate":
                off = bool(body.get("off"))
                if off:
                    with open(GROUP_REPLY_OFF_FLAG, "w", encoding="utf-8") as fh:
                        fh.write("off")
                elif os.path.exists(GROUP_REPLY_OFF_FLAG):
                    os.remove(GROUP_REPLY_OFF_FLAG)
                logger.info("[zhiyu_toolbox] 控制台总闸开关: " + ("关闭" if off else "开启"))
                return {"status": "ok", "data": {"gate_off": off}}
            if action == "toggle":
                # 统一开关：按 key 写回真正生效的那份配置，切换后立即起效。
                key = str(body.get("key") or "").strip()
                val = bool(body.get("value"))
                if key == "gate":
                    # 勾选 = 允许群聊（删掉静默标记）
                    if val:
                        if os.path.exists(GROUP_REPLY_OFF_FLAG):
                            os.remove(GROUP_REPLY_OFF_FLAG)
                    else:
                        with open(GROUP_REPLY_OFF_FLAG, "w", encoding="utf-8") as fh:
                            fh.write("off")
                    logger.info("[zhiyu_toolbox] 统一开关 群聊总闸: " + ("开启" if val else "关闭"))
                    return {"status": "ok", "data": {"key": key, "value": val}}
                if key in ("send_rate_enabled", "group_gap_enabled", "clean_enabled", "silent_enabled", "silent_allow_at"):
                    self.config[key] = val
                    self._persist_config()
                    logger.info("[zhiyu_toolbox] 统一开关 " + key + ": " + str(val))
                    return {"status": "ok", "data": {"key": key, "value": val}}
                if key in ("gate3_enabled", "proactive_reply_enabled"):
                    self.config[key] = val
                    self._persist_config()
                    logger.info("[zhiyu_toolbox] 统一开关 " + key + ": " + str(val))
                    return {"status": "ok", "data": {"key": key, "value": val}}
                return {"status": "error", "message": "未知开关：" + key}
            if action == "save_gate3":
                valid = {m["id"] for m in self._chat_model_options()} | {"", "@current"}
                pid = str(body.get("provider_id") or "").strip()
                fb = str(body.get("fallback_provider_id") or "").strip()
                if pid not in valid:
                    return {"status": "error", "message": "未知模型，未保存：" + pid}
                if fb not in valid:
                    return {"status": "error", "message": "未知备用模型，未保存：" + fb}
                self.config["gate3_provider_id"] = pid
                self.config["gate3_fallback_provider_id"] = fb
                if "block_topics" in body:
                    self.config["judge_block_topics"] = str(body.get("block_topics") or "").strip()
                self._persist_config()
                logger.info("[zhiyu_toolbox] 控制台设置第三关裁判模型: " + (pid or "(留空=不判定)")
                            + "；备用裁判: " + (fb or "(未设置)")
                            + "；不接词/话题: " + (str(self.config.get("judge_block_topics", "") or "") or "(空)"))
                return {"status": "ok", "data": {"provider_id": pid,
                                                 "fallback_provider_id": fb,
                                                 "block_topics": str(self.config.get("judge_block_topics", "") or "")}}
            if action == "save_gate_scope":
                # 群聊总闸豁免群：总闸关闭时，名单里的群不静默、照常聊天
                ids = str(body.get("group_ids") or "").strip()
                self.config["gate_scope_mode"] = "all"
                self.config["gate_group_ids"] = ids
                self._persist_config()
                logger.info("[zhiyu_toolbox] 群聊总闸豁免群: " + (ids or "(空)"))
                return {"status": "ok", "data": {"group_ids": ids}}
            if action == "save_status":
                # 状态卡：触发关键词 + 定时播报设置
                patch = {
                    "status_keywords": str(body.get("keywords") or "").strip(),
                    "status_push_enabled": bool(body.get("push_enabled")),
                    "status_push_times": str(body.get("push_times") or "").strip(),
                    "status_push_groups": str(body.get("push_groups") or "").strip(),
                    "status_push_users": str(body.get("push_users") or "").strip(),
                    "status_push_umos": str(body.get("push_umos") or "").strip(),
                }
                for k, v in patch.items():
                    self.config[k] = v
                self._persist_config()
                logger.info("[zhiyu_toolbox] 状态卡设置已更新（触发关键词/定时播报）")
                return {"status": "ok", "data": patch}
            if action == "list_sessions":
                # 选择对话来源：列出 AstrBot 会话库的全部对话来源（会话+发件人+别名去重，按最近活跃排序）
                try:
                    umos = await self._list_known_umos()
                except Exception as exc:
                    return {"status": "error", "message": "读取会话失败: " + repr(exc)}
                seen_groups = getattr(self, "_seen_groups", None) or self._load_seen_groups()
                alias_map = {}
                try:
                    _db = self.context.conversation_manager.db
                    _al = await _db.get_umo_aliases([u for u, _k, _i, _p in umos])
                    for _a in (_al or []):
                        _u = str(getattr(_a, "umo", "") or "")
                        # UmoAlias 的真实字段：user_alias（用户起的）/ auto_name（自动生成）
                        _nm = str(
                            getattr(_a, "user_alias", "")
                            or getattr(_a, "auto_name", "")
                            or ""
                        )
                        if _u and _nm:
                            alias_map[_u] = _nm
                except Exception:
                    alias_map = {}
                sess = []
                for umo, kind, sid, plat in umos:
                    nm = ""
                    if kind == "group" and isinstance(seen_groups, dict):
                        ent = seen_groups.get(sid) or {}
                        nm = str(ent.get("name", "") or "")
                    if not nm:
                        nm = alias_map.get(umo, "")
                    sess.append({"umo": umo, "kind": kind, "id": sid, "name": nm, "platform": plat})
                return {"status": "ok", "data": {"sessions": sess}}
            if action == "status_push_test":
                targets = self._status_push_targets()
                if not targets:
                    return {"status": "error", "message": "还没填发送目标（群号/QQ号）"}
                sent = await self._status_push_once(targets)
                if sent:
                    return {"status": "ok", "data": {"sent": sent}}
                return {"status": "error", "message": "发送失败，请看日志"}
            patch = body.get("config") or {}
            applied = {}
            for key, val in patch.items():
                if key not in CONSOLE_CONFIG_KEYS:
                    continue
                newv = _console_sanitize(key, val)
                if newv is not None:
                    self.config[key] = newv
                    applied[key] = newv
            self._persist_config()
            return {"status": "ok", "data": {"saved": True, "applied": applied}}
        except Exception as exc:
            return {"status": "error", "message": repr(exc)}

    @filter.event_message_type(filter.EventMessageType.ALL, priority=300000)
    async def direct_status_card(self, event: AstrMessageEvent):
        # 管理员明确问运行状态时直接发卡并终止事件。
        # priority 300000 高于陪伴插件 240000、记忆插件 1000，
        # 所以不会进模型、不写会话历史、不会被任何记忆采集钩子记录。
        try:
            raw = str(event.get_message_str() or "")
            text = re.sub(r"\[.*?\]", "", raw).strip()
            if not text or len(text) > 40:
                return
            if not status_direct_re(self.config).search(text):
                return
            group = str(event.get_group_id() or "")
            if group and not self._at_self(event):
                # 群聊里必须真实@机器人才执行管理口令；没@就当作普通聊天，不吞消息
                return
            ok, reason = self._check(event)
            if not ok:
                if group:
                    # 群里权限不够（非管理员/未开放群聊）：不回应，但也不拦截，
                    # 让这条消息照常交给模型，避免一句「查状态」把整条消息吃掉
                    logger.info("[zhiyu_toolbox] 群内查状态权限未通过，交给正常聊天: " + str(reason))
                    return
                # 私聊非管理员：静默不理，不发任何内容、不进模型、不进记忆
                event.stop_event()
                logger.info("[zhiyu_toolbox] 非管理员查状态：静默不理，已跳过模型与记忆")
                return
            event.set_extra(_ADMIN_CMD_KEY, True)  # 管理员命令回复：不洗、不限流、不去重
            data = collect()
            img = None
            try:
                img = render_status_image(data)
            except Exception as exc:
                logger.warning("[zhiyu_toolbox] 状态图渲染失败，回退文本卡: " + repr(exc))
            if img:
                try:
                    from astrbot.api.message_components import Image
                    await event.send(event.chain_result([Image.fromBytes(img)]))
                except Exception as exc:
                    # 图片已经渲染成功，只是发送失败：按需求不再补发文字卡，
                    # 只有「渲染失败」才回退文字卡，避免用户同时收到图和文字两份。
                    logger.warning("[zhiyu_toolbox] 状态图发送失败（不回退文字卡）: " + repr(exc))
            else:
                await event.send(event.plain_result(format_card(data)))
            event.stop_event()
            logger.info("[zhiyu_toolbox] 管理员查状态：直出卡片，已跳过模型与记忆")
        except Exception as exc:
            logger.warning("[zhiyu_toolbox] 直出状态卡失败: " + repr(exc))

    # ------------------------------------------------- 见过的群记录（选群/播报用）
    def _load_seen_groups(self) -> dict:
        try:
            with open(SEEN_GROUPS_FILE, encoding="utf-8-sig") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return {str(k): v for k, v in data.items() if isinstance(v, dict)}
        except Exception:
            pass
        return {}

    def _save_seen_groups(self) -> None:
        try:
            os.makedirs(PLUGIN_DATA_DIR, exist_ok=True)
            tmp = SEEN_GROUPS_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(getattr(self, "_seen_groups", {}) or {}, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, SEEN_GROUPS_FILE)
        except Exception:
            pass

    def _note_seen_group(self, gid: str, umo: str, event: AstrMessageEvent) -> None:
        try:
            m = getattr(self, "_seen_groups", None)
            if m is None:
                m = self._load_seen_groups()
            try:
                name = str(event.get_group_name() or "")
            except Exception:
                name = ""
            ent = m.get(gid) or {}
            ent.update({
                "umo": umo,
                "name": name or str(ent.get("name", "")),
                "last_seen": int(time.time()),
            })
            m[gid] = ent
            self._seen_groups = m
            now = time.monotonic()
            if now - getattr(self, "_seen_flush_at", 0.0) > 120:
                self._seen_flush_at = now
                self._save_seen_groups()
        except Exception:
            pass

    # ------------------------------------------------- 状态卡定时播报（到点推送）
    def _resolve_push_umo(self, kind: str, tid: str) -> str:
        """把发送目标解析成 unified_msg_origin。
        kind: group=群聊, private=私聊。tid 支持纯号码或完整会话ID（带冒号）。"""
        tid = str(tid or "").strip()
        if not tid:
            return ""
        if ":" in tid:
            return tid
        if not tid.isdigit():
            return ""
        if kind == "group":
            umo = ((getattr(self, "_seen_groups", {}) or {}).get(tid) or {}).get("umo", "")
            if umo:
                return umo
        k = "GroupMessage" if kind == "group" else "FriendMessage"
        try:
            # v4.29.4 的 Platform 实例没有 .name 属性，平台唯一标识在 config["id"] 里
            for it in self.context.platform_manager.get_insts():
                cfg = getattr(it, "config", None) or {}
                pid = str(cfg.get("id") or cfg.get("name") or "")
                if pid:
                    return pid + ":" + k + ":" + tid
        except Exception as exc:
            logger.warning("[zhiyu_toolbox] 解析播报目标平台失败: " + repr(exc))
        return ""

    def _status_push_targets(self) -> list:
        # 优先使用弹窗里选好的完整会话来源（umo），旧配置的群号/QQ号兜底
        umos = _parse_id_list(self.config.get("status_push_umos"))
        if umos:
            return [("umo", x) for x in sorted(umos)]
        out = []
        for x in sorted(_parse_id_list(self.config.get("status_push_groups"))):
            out.append(("group", x))
        for x in sorted(_parse_id_list(self.config.get("status_push_users"))):
            out.append(("private", x))
        return out

    async def _status_push_once(self, targets) -> int:
        """把状态卡推送到目标会话。图片优先，渲染失败退回文本卡。返回成功数。"""
        from astrbot.api.message_components import Image
        try:
            from astrbot.api.message_components import MessageChain
        except ImportError:
            from astrbot.api.event import MessageChain
        data = collect()
        img = None
        try:
            img = render_status_image(data)
        except Exception as exc:
            logger.warning("[zhiyu_toolbox] 定时状态播报：渲染状态图失败，改发文本卡: " + repr(exc))
        sent = 0
        for kind, tid in targets:
            if kind == "umo":
                umo = tid
            else:
                umo = self._resolve_push_umo(kind, tid)
            if not umo:
                logger.warning("[zhiyu_toolbox] 定时状态播报：目标解析失败，跳过 " + kind + ":" + tid)
                continue
            try:
                if img:
                    mc = MessageChain()
                    mc.chain.append(Image.fromBytes(img))
                else:
                    mc = MessageChain().message(format_card(data))
                r = await self.context.send_message(umo, mc)
                if r is False:
                    logger.warning("[zhiyu_toolbox] 定时状态播报发送失败(平台拒绝): " + umo)
                else:
                    sent += 1
            except Exception as exc:
                logger.warning("[zhiyu_toolbox] 定时状态播报发送失败(" + umo + "): " + repr(exc))
        if sent:
            logger.info("[zhiyu_toolbox] 定时状态播报已发送到 " + str(sent) + " 个会话")
        return sent

    def _silent_active(self, now=None) -> bool:
        """静默时段开关：启用且当前时间落在 silent_hours 内 → True。"""
        if not bool(self.config.get("silent_enabled", False)):
            return False
        return _in_silent_hours(self.config.get("silent_hours"), now)

    def _at_self(self, event: AstrMessageEvent) -> bool:
        """消息是否真实@了机器人（或带唤醒词）。@全体成员不算。

        主动接话触发的消息不算真实@（它带 _AUTO_REPLY_KEY 标记），
        否则静默时段会被错误放行。
        """
        # 主动接话触发的消息：不是用户真实@，静默时段应拦截
        if event.get_extra(_AUTO_REPLY_KEY):
            return False
        qq = self._at_qq(event)
        if qq is not None:
            return qq != "all"
        # 没有标准 At 段时，才退回看框架的唤醒标记
        return bool(getattr(event, "is_at_or_wake_command", False))

    async def _status_push_loop(self):
        """每 30 秒检查一次是否到了 status_push_times 里的发送时间。
        每个时间点每天只发一次；发送失败自动重试，当天最多 5 次后放弃。"""
        await asyncio.sleep(20)
        while True:
            try:
                if bool(self.config.get("status_push_enabled", False)):
                    targets = self._status_push_targets()
                    times = _parse_time_list(self.config.get("status_push_times"))
                    if targets and times:
                        now = datetime.now(CST)
                        day = now.strftime("%Y-%m-%d")
                        cur = now.strftime("%H:%M")
                        marks = getattr(self, "_push_sent", None)
                        if marks is None:
                            marks = {}
                            self._push_sent = marks
                        for k in [k for k in list(marks) if not k.startswith(day + " ")]:
                            marks.pop(k, None)
                        for tt in times:
                            mk = day + " " + tt
                            if cur >= tt and int(marks.get(mk, 0)) < 5:
                                sent = await self._status_push_once(targets)
                                marks[mk] = 99 if sent else int(marks.get(mk, 0)) + 1
            except Exception as exc:
                logger.warning("[zhiyu_toolbox] 定时状态播报循环异常: " + repr(exc))
            await asyncio.sleep(30)

    def _migrate_auto_reply_config(self) -> None:
        """一次性迁移：判定模型等原来存在陪伴插件配置里，挪到工具箱自己的配置。"""
        try:
            marker = os.path.join(PLUGIN_DATA_DIR, ".auto_reply_migrated")
            if os.path.exists(marker):
                return
            cpath = os.path.join(DATA, "config", "astrbot_plugin_proactive_companion_config.json")
            with open(cpath, encoding="utf-8-sig") as fh:
                ccfg = json.load(fh)
            pid = str(ccfg.get("gate3_provider_id", "") or "")
            if pid:
                self.config["gate3_provider_id"] = pid
            self.config["gate3_enabled"] = bool(ccfg.get("gate3_enabled", True))
            self.config["proactive_reply_enabled"] = bool(ccfg.get("proactive_reply_enabled", False))
            for k in ("proactive_reply_min_length", "proactive_reply_cooldown_minutes", "proactive_reply_context_messages"):
                if ccfg.get(k) is not None:
                    self.config[k] = ccfg[k]
            self._persist_config()
            with open(marker, "w", encoding="utf-8") as fh:
                fh.write("done")
            logger.info(f"[zhiyu_toolbox] 主动接话配置已从陪伴插件迁移到工具箱: 判定模型={pid or '(空)'} 总开关={self.config.get('proactive_reply_enabled')}")
        except Exception as exc:
            logger.warning("[zhiyu_toolbox] 主动接话配置迁移跳过（不影响运行）: " + repr(exc))

    @filter.on_astrbot_loaded()
    async def _start_status_push(self) -> None:
        self._migrate_auto_reply_config()
        t = getattr(self, "_push_task", None)
        if t is None or t.done():
            self._push_task = asyncio.create_task(self._status_push_loop())
            logger.info("[zhiyu_toolbox] 状态卡定时播报任务已启动")
        t2 = getattr(self, "_usage_scan_task", None)
        if t2 is None or t2.done():
            self._usage_scan_task = asyncio.create_task(self._usage_rescan_loop())
            logger.info("[zhiyu_toolbox] 全局模型用量采集已启动（60s 补扫新 provider）")

    async def terminate(self):
        global _TOOLBOX_REF
        self._save_seen_groups()
        # 还原 send_message_to_user 补丁：重载/禁用后不会再拦消息、不会用旧配置
        try:
            from astrbot.core.tools.message_tools import SendMessageToUserTool
            orig = getattr(SendMessageToUserTool, "_zhiyu_orig_call", None)
            if orig is not None:
                SendMessageToUserTool.call = orig
            for attr in ("_zhiyu_throttled", "_zhiyu_orig_call"):
                if hasattr(SendMessageToUserTool, attr):
                    delattr(SendMessageToUserTool, attr)
            logger.info("[zhiyu_toolbox] 已还原 send_message_to_user 原始方法")
        except Exception as exc:
            logger.warning(f"[zhiyu_toolbox] 还原 send_message_to_user 失败: {exc!r}")
        # 还原流式发送补丁
        for cls in list(_PATCHED_STREAM_CLASSES):
            try:
                if hasattr(cls, "_zhiyu_orig_send_streaming"):
                    cls.send_streaming = cls._zhiyu_orig_send_streaming
                    delattr(cls, "_zhiyu_orig_send_streaming")
                if hasattr(cls, "_zhiyu_stream_patched"):
                    delattr(cls, "_zhiyu_stream_patched")
            except Exception as exc:
                logger.warning(f"[zhiyu_toolbox] 还原流式补丁失败 {cls.__name__}: {exc!r}")
        _PATCHED_STREAM_CLASSES.clear()
        # 还原 provider 用量记录补丁
        for cls in list(_PATCHED_PROVIDER_CLASSES):
            try:
                if hasattr(cls, "_zhiyu_orig_chat"):
                    cls.text_chat = cls._zhiyu_orig_chat
                    cls.text_chat_stream = cls._zhiyu_orig_stream
                    delattr(cls, "_zhiyu_orig_chat")
                    delattr(cls, "_zhiyu_orig_stream")
                if hasattr(cls, "_zhiyu_usage_patched"):
                    delattr(cls, "_zhiyu_usage_patched")
            except Exception as exc:
                logger.warning(f"[zhiyu_toolbox] 还原 provider 补丁失败 {cls.__name__}: {exc!r}")
        _PATCHED_PROVIDER_CLASSES.clear()
        if _TOOLBOX_REF is self:
            _TOOLBOX_REF = None
        t3 = getattr(self, "_usage_scan_task", None)
        self._usage_scan_task = None
        if t3 and not t3.done():
            t3.cancel()
            try:
                await t3
            except Exception:
                pass
        t = getattr(self, "_push_task", None)
        self._push_task = None
        if t and not t.done():
            t.cancel()
            try:
                await t
            except Exception:
                pass


    # ------------------------------------------------- 第三个功能：发言清洗
    def _strip_echo(self, text: str, event: AstrMessageEvent) -> tuple:
        """去掉开头照抄对方原话的部分。

        模型常把对方的问题先抄一遍再回答（"用的什么技术？ 插件自带的…"）。
        群聊里的 message_str 往往带发送者前缀（"酒儿: …"）、把多条消息合并、
        或者夹着引用块，所以不能整段比开头。这里按换行、冒号、引用标记切成
        多个候选，逐段和回复开头比对，命中 6 个字以上就认定是复述，
        把这段删掉只留回答；删完太短就保留原样，免得整条消失。
        """
        # 模型偶尔会自造 &&fool&& 这类标记当前缀，先清掉再比对
        text = re.sub(r"&&[a-zA-Z_]{1,20}&&", "", text or "").strip()
        if not text:
            return "", "整条是标记不发送"
        try:
            src = event.get_message_str() or ""
        except Exception:
            return text, ""
        src = re.sub(r"<Quoted Message>.*?</Quoted Message>", " ", src, flags=re.S)
        src = re.sub(r"<system_reminder>.*?</system_reminder>", " ", src, flags=re.S)
        src = src.replace("[引用消息]", " ")

        def norm(s):
            return re.sub(r"[^\w\u4e00-\u9fff]", "", s or "")

        b = norm(text)
        if len(b) < 4:
            return text, ""

        candidates = [
            norm(p)
            for p in re.split(r"[\r\n]+|：|:|\[引用消息\]", src)
            if p and p.strip()
        ]
        # 整条就是对方原话（只改了标点、少个"你"、多了个表情）——不发
        for a in candidates:
            if len(a) >= 4 and len(b) <= len(a) + 3:
                if difflib.SequenceMatcher(None, b, a).ratio() >= 0.85:
                    return "", "整条是复述不发送"

        # 整条是括号旁白（自己嘀咕"我不接话了"，不该发到群里）
        if re.fullmatch(r"[（(][^）)]{1,}[）)]", text.strip()):
            return "", "括号旁白不发送"

        # [2026-11-11 复读治理] 半截括号旁白：模型把「谁刚说了啥、群里在聊啥」
        # 写成很长的（听着… /（看着… 旁白后被长度限制切断，只剩复述原话+背景，
        # 自己要说的那句没了。上面那条只认闭合括号，这里补上未闭合的。
        _s = text.strip()
        if _s.startswith(("（", "(")) and "）" not in _s and ")" not in _s:
            return "", "半截括号旁白不发送"

        # 闭合的「情境复述」旁白：剥掉括号段，只留后面真正要说的那句
        _m = re.match(r"^[（(]([^）)]{1,})[）)](.*)$", _s, flags=re.S)
        if _m:
            _inner, _rest = _m.group(1), _m.group(2).strip()
            if ("听着" in _inner or "看着" in _inner or "瞧着" in _inner) and (
                "结合前面" in _inner or "群里在聊" in _inner or "刚才" in _inner
            ):
                if len(norm(_rest)) < 4:
                    return "", "整条是情境复述不发送"
                return _rest, "删情境旁白"

        best = 0
        whole = False
        for a in candidates:
            n = 0
            limit = min(len(a), len(b), 24)
            while n < limit and a[n] == b[n]:
                n += 1
            if n > best:
                best = n
                # 对方这一整句都被抄走了（短句也算），单独记一笔
                whole = n == len(a) and n >= 4
        if best < 6 and not whole:
            return text, ""

        cnt = 0
        pos = 0
        visible = re.compile(r"[^\w\u4e00-\u9fff]")
        for i, ch in enumerate(text):
            if visible.match(ch):
                continue
            cnt += 1
            if cnt >= best:
                pos = i + 1
                break
        rest = text[pos:].lstrip("，,、；;：: \u3000？?！!。.～~")
        if len(norm(rest)) < 4:
            # 整句被抄走、删完只剩表情：这条没有任何自己的内容，不发
            if whole and best >= 4:
                return "", "整条是复述不发送"
            return text, ""
        return rest, f"删复述{best}字"


    # ---------------------------------------------------------------- 拼贴复述检测
    _ECHO_KEEP = 5

    def _remember_text(self, bucket: str, key: str, text: str) -> None:
        """把一条原话记进环形队列，只留最近 _ECHO_KEEP 条。"""
        if not text or not text.strip():
            return
        store = getattr(self, bucket, None)
        if not isinstance(store, dict):
            store = {}
            setattr(self, bucket, store)
        q = store.setdefault(key, [])
        if q and q[-1] == text:
            return
        q.append(text)
        del q[:-self._ECHO_KEEP]

    @staticmethod
    def _norm_echo(s: str) -> str:
        return re.sub(r"[^\w\u4e00-\u9fff]", "", s or "")

    def _is_copy_piece(self, piece: str, sources, ratio: float = 0.8) -> bool:
        """这一小句的 3 字片段有多少能在某条原话里找到；够多就是搬来的。"""
        s = self._norm_echo(piece)
        if len(s) < 6:
            return False
        grams = {s[i:i + 3] for i in range(len(s) - 2)}
        if not grams:
            return False
        for src in sources:
            t = self._norm_echo(src)
            if len(t) < 4:
                continue
            tg = {t[i:i + 3] for i in range(len(t) - 2)}
            if len(grams & tg) / len(grams) >= ratio:
                return True
        return False

    def _strip_assembled(self, text: str, event, own_sources) -> tuple:
        """把回复按标点切块，逐块查是不是整段搬来的。

        比对三个地方：对方这一条、对方最近几条、自己最近几条。
        全都被判成搬来的就整条不发；只删掉搬来的那几块，剩下的照常发。
        """
        try:
            key = str(event.get_group_id() or "") or "private"
        except Exception:
            key = "private"
        srcs = list((getattr(self, "_recent_src_text", None) or {}).get(key, []))
        try:
            cur = event.get_message_str() or ""
            cur = re.sub(r"<Quoted Message>.*?</Quoted Message>", " ", cur, flags=re.S)
            cur = re.sub(r"<system_reminder>.*?</system_reminder>", " ", cur, flags=re.S)
            if cur.strip():
                srcs.append(cur)
        except Exception:
            pass
        if own_sources:
            srcs.extend(own_sources)

        segments = re.findall(r"[^，。！？、；\n]+[，。！？、；\n]?", text)
        if len(segments) <= 1:
            return text, ""

        kept, dropped = [], 0
        for seg in segments:
            body = seg.strip(" ，,、；;。！？!?\n")
            if len(self._norm_echo(body)) >= 6 and self._is_copy_piece(body, srcs):
                dropped += len(self._norm_echo(body))
                continue
            kept.append(seg)
        result = "".join(kept).strip(" ，,、；;。！？!?\n")
        if not result or len(self._norm_echo(result)) < 4:
            return "", "整条是拼贴不发送"
        if dropped:
            return result, "删拼贴%d字" % dropped
        return text, ""

    @filter.on_decorating_result(priority=-2000000)
    async def clean_outgoing(self, event: AstrMessageEvent):
        """发送前最后一道：清掉占位/括号动作/空行，压波浪号。

        优先级设为最小，保证在陪伴插件、表情包插件都处理完之后，对最终文本动手。
        整条只剩占位时清空消息链——框架遇到空消息链会直接跳过发送。
        """
        try:
            if event.get_extra(_ADMIN_CMD_KEY):
                return  # 管理员命令回复：不洗、不限流、不去重，原样发出
            if not bool(self.config.get("clean_enabled", True)):
                return
            scope = str(self.config.get("clean_scope") or "all")
            group = str(event.get_group_id() or "")
            if scope == "group" and not group:
                return
            if scope == "private" and group:
                return
            result = event.get_result()
            if result is None:
                return
            rct = getattr(result, "result_content_type", None)
            if rct is not None and "STREAMING" in str(rct):
                return  # 流式输出不碰，避免破坏分片
            chain = getattr(result, "chain", None)
            if not isinstance(chain, list) or not chain:
                return
            try:
                from astrbot.api.message_components import Plain
                is_plain = lambda comp: isinstance(comp, Plain)
            except ImportError:
                is_plain = lambda comp: type(comp).__name__ == "Plain"

            chat_key = str(event.get_group_id() or "") or "private"
            # 群聊/私聊分别限长：私聊读取 *_private 配置；-1 或未填 = 跟随群聊值
            eff_cfg = self.config
            if not group:
                _pov = {}
                for _base in ("clean_max_chars", "clean_max_lines", "clean_min_chars"):
                    _pv = self.config.get(_base + "_private")
                    if isinstance(_pv, (int, float)) and not isinstance(_pv, bool) and _pv >= 0:
                        _pov[_base] = int(_pv)
                if _pov:
                    eff_cfg = dict(self.config)
                    eff_cfg.update(_pov)
            try:
                self._remember_text("_recent_src_text", chat_key, event.get_message_str() or "")
            except Exception:
                pass
            actions = []
            base_parts = []
            for comp in chain:
                if not is_plain(comp):
                    continue
                new_text, acts = clean_outgoing_text(getattr(comp, "text", ""), eff_cfg)
                actions.extend(acts)
                if new_text:
                    new_text, echo_act = self._strip_echo(new_text, event)
                    if echo_act:
                        actions.append(echo_act)
                    if new_text:
                        new_text, asm_act = self._strip_assembled(
                            new_text, event, (getattr(self, "_recent_own_text", None) or {}).get(chat_key, [])
                        )
                        if asm_act:
                            actions.append(asm_act)
                    base_parts.append(new_text)  # 用作去重键
                comp.text = new_text

            left = "".join(
                getattr(c, "text", "").strip() for c in chain if is_plain(c)
            )
            has_media = any(
                type(c).__name__ not in ("Plain", "Reply", "At") for c in chain
            )
            # 发送节流：每分钟条数限制与单群插话间隔各自独立开关，互不影响。
            # 被@的回复始终放行，不计入任一限制。
            if (left or has_media) and chain:
                rate_on = bool(self.config.get("send_rate_enabled", True))
                gap_on = bool(self.config.get("group_gap_enabled", True))
                win = _clean_int(self.config, "send_rate_window", 60, 1, 3600)
                cap = _clean_int(self.config, "send_rate_max", 4, 1, 999)
                gid = str(event.get_group_id() or "")
                is_at_reply = False
                try:
                    self_id = str(event.get_self_id() or "")
                    msgs = getattr(getattr(event, "message_obj", None), "message", None) or []
                    for mc in msgs:
                        if type(mc).__name__ == "At" and str(getattr(mc, "qq", "")) == self_id:
                            is_at_reply = True
                            break
                except Exception:
                    is_at_reply = False
                if not gid:
                    # 私聊不限流：不占群聊每分钟名额，也不做单群间隔，绝不吞正常回复
                    pass
                elif is_at_reply:
                    actions.append("被@不计数")
                else:
                    now = time.monotonic()
                    dropped = False
                    # ① 单群插话间隔：独立开关，关掉就完全不等待
                    if gap_on:
                        wait = self._gap_seconds_for(gid, self._gap_wait)
                        lastg = getattr(self, "_last_gap_send", None)
                        if lastg is None:
                            lastg = {}
                            self._last_gap_send = lastg
                        if wait and now - lastg.get(gid, 0.0) < wait:
                            chain.clear()
                            left = ""
                            actions.append("单群间隔未到丢弃")
                            dropped = True
                        elif wait:
                            lastg[gid] = now
                            self._pick_next_gap(gid, self._gap_wait)
                    # ② 每分钟条数限制：独立开关，与间隔互不依赖
                    if not dropped and rate_on and win and cap:
                        q = getattr(self, "_send_times", None)
                        if q is None:
                            q = []
                            self._send_times = q
                        while q and now - q[0] > win:
                            q.pop(0)
                        if len(q) >= cap:
                            chain.clear()
                            left = ""
                            actions.append("插话超速丢弃")
                        else:
                            q.append(now)
            if not left and not has_media:
                chain.clear()
                actions.append("整条不发送")
            elif left:


                # 短时间内重复同一句话就不发：群里消息密集时模型容易复读自己上一句。
                # 按群分开记，带图片的消息也照样比对文字；比较前去掉表情、标点和波浪号，
                # 免得模型加个 🐾 或改个句号就把同一句当成新的。
                dedupe = _clean_int(self.config, "clean_dedupe_seconds", 90, 0, 600)
                if dedupe:
                    now = time.monotonic()
                    scope = str(event.get_group_id() or "") or "private"
                    store = getattr(self, "_recent_sent_by_scope", None) or {}
                    recent = [
                        item for item in store.get(scope, [])
                        if now - item[0] < dedupe
                    ]
                    key = _dedupe_key("".join(base_parts) or left)
                    if key and any(item[1] == key for item in recent):
                        chain.clear()
                        actions.append("重复句不发送")
                    else:
                        if key:
                            recent.append((now, key))
                        store[scope] = recent[-10:]
                        self._recent_sent_by_scope = store
            if left and chain:
                try:
                    self._remember_text("_recent_own_text", chat_key, left)
                except Exception:
                    pass

            if actions and bool(self.config.get("clean_verbose_log", False)):
                logger.info(f"[zhiyu_toolbox] 发言清洗：{'/'.join(actions)}")
        except Exception as exc:
            # 清洗是旁路，任何异常都不能影响正常发消息
            logger.warning(f"[zhiyu_toolbox] 发言清洗异常（已忽略）: {exc!r}")

    # ------------------------------------------------------------ 扩展区
    # 【以后要加新功能，全部加在这个类里，不用新建插件、不用重装、不用动旧功能】
    #
    # 步骤：
    #   1. 需要读文件/配置/数据库，就在上面的「采集函数区」加一个 _ 开头的函数，
    #      复用 _load_json / CFG_FILE / DB_FILE，别在工具方法里堆逻辑。
    #   2. 在本类里加一个 @filter.llm_tool(name="zhiyu_功能名") 的 async 方法；
    #      docstring 写清楚「听到什么样的话就该调它」，模型靠这段描述自己辨认，
    #      不需要斜杠命令，也不需要固定指令词。
    #   3. 方法第一行先 ok, reason = self._check(event) 做硬校验；涉及运行数据、
    #      用量、配置的功能，照抄 direct_status_card 里「权限未通过」那段返回话术。
    #      纯娱乐、不含数据的功能才可以用 self._check(event, scope="everyone")。
    #   4. 结果用 await event.send(event.plain_result(文本)) 直接发，
    #      再 return 一句给模型的短提示，别让模型复述或编数字。
    #   5. 新功能要单独开关，就在 _conf_schema.json 里加一个新键，
    #      用 self.config.get("新键", 默认值) 读；旧键名一律不许改，
    #      否则面板里已保存的设置会丢。
    #
    # 模板（复制后改工具名、docstring 和采集函数即可）：
    #   @filter.llm_tool(name="zhiyu_xxx")
    #   async def xxx(self, event: AstrMessageEvent):
    #       """当用户问「……」时调用本工具，用来做……。"""
    #       ok, reason = self._check(event)
    #       if not ok:
    #           return f"权限校验未通过（{reason}）。只回一句很短、带点歉意的话，不要解释原因。"
    #       text = "……"   # 由采集函数区的新函数生成
    #       await event.send(event.plain_result(text))
    #       return "结果已直接发出，只回一句很短的话，不要复述内容。"
