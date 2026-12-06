#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
猫眼电影 IMAX 开票监测器 —— 《沙丘3》 / 上海 / 2027-01-01 ~ 01-03

设计要点：
  1. 直接读猫眼 H5 接口 m.maoyan.com/ajax/cinemaDetail?cinemaId=xxx，
     一次返回该影院全部在排影片、日期与场次，不需要登录、不需要 key。
  2. 只关心 config.json 里的目标日期 + 含 IMAX 的影厅/制式。
  3. 首次运行只写基线，不报警；之后按“场次 seqNo”做差集：
       - 新场次          -> 新增告警
       - ticketStatus 变 -> 状态变化告警（预售转可售等）
       - 影院首次上架影片 -> 上架告警（你就能提前知道预售要开了）
  4. 同一场次只提醒一次；撤下再上架也不重复提醒。
  5. 邮件为主通道，可选 PushPlus / Server酱；连续抓取失败 3/10/30 次各告警一次。
  6. pythonw 后台常驻，start.bat / stop.bat 启停，state.json 跨重启保存基线。

用法：
  python monitor.py                 常驻轮询
  python monitor.py --once          只检查一次（更新状态并发送告警）
  python monitor.py --once --dry-run  只检查并打印，不写状态、不发通知
  python monitor.py --setup         交互式配置邮箱/推送
  python monitor.py --test-notify   发一条测试通知
  python monitor.py --self-check    离线自检差集逻辑，生成示例告警邮件
  python monitor.py --status        查看当前基线与目标日期场次
"""

import argparse
import html
import json
import logging
import os
import re
import smtplib
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from email.header import Header
from email.mime.text import MIMEText
from logging.handlers import RotatingFileHandler

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STATE_PATH = os.path.join(BASE_DIR, "state.json")
PID_PATH = os.path.join(BASE_DIR, "monitor.pid")
LOG_DIR = os.path.join(BASE_DIR, "logs")
LOCK_PORT = 47823
API_URL = "https://m.maoyan.com/ajax/cinemaDetail?cinemaId={cid}"
UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
      "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
      "Mobile/15E148 Safari/604.1")

DEFAULT_CONFIG = {
    "movie": {
        "id": 1503101,
        "names": ["沙丘3", "沙丘：第三部", "沙丘第三部", "Dune: Part Three"],
    },
    "city": "上海",
    "cinemas": [
        {"id": "37534", "name": "MOViE MOViE 影城（前滩太古里店）"},
        {"id": "42020", "name": "正大乐影城（上海正大广场IMAX店）"},
    ],
    "dates": ["2027-01-01", "2027-01-02", "2027-01-03"],
    "hall_keywords": ["IMAX"],
    "poll_interval_sec": 300,
    "night": {"start": "01:00", "end": "07:00", "interval_sec": 900},
    "http": {"timeout": 15, "retries": 3, "user_agent": UA},
    "notify": {
        "email": {
            "enabled": True,
            "smtp_host": "smtp.qq.com",
            "smtp_port": 465,
            "use_ssl": True,
            "username": "",
            "password": "",
            "to": [],
        },
        "push": {"provider": "none", "token": ""},
    },
    "notify_on_listing": True,
    "log": {"max_bytes": 2097152, "backup_count": 3},
}

STATUS_LABEL = {
    0: "可购票",
    1: "预售/待开售",
    2: "停售",
    3: "已满",
}


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------

def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_dirs():
    os.makedirs(LOG_DIR, exist_ok=True)


def load_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception:
        return default


def save_json_atomic(path, obj):
    """先写 .tmp 再 os.replace，避免断电/被杀时留下半截 JSON。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def norm(s):
    return re.sub(r"[\s:：·\-—_]", "", s or "").lower()


def deep_merge(base, override):
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def apply_env_overrides(cfg):
    """CI（GitHub Actions）用环境变量注入邮件凭据，配置里不落授权码。"""
    e = cfg.setdefault("notify", {}).setdefault("email", {})
    env = os.environ
    if env.get("MAOYAN_SMTP_USER"):
        e["username"] = env["MAOYAN_SMTP_USER"].strip()
    if env.get("MAOYAN_SMTP_PASS"):
        e["password"] = env["MAOYAN_SMTP_PASS"].strip()
    if env.get("MAOYAN_SMTP_HOST"):
        e["smtp_host"] = env["MAOYAN_SMTP_HOST"].strip()
    if env.get("MAOYAN_SMTP_PORT"):
        try:
            e["smtp_port"] = int(env["MAOYAN_SMTP_PORT"])
        except ValueError:
            pass
    raw_to = env.get("MAOYAN_SMTP_TO")
    if raw_to:
        e["to"] = [x.strip() for x in raw_to.replace(";", ",").split(",") if x.strip()]
    return cfg


def load_config():
    cfg = load_json(CONFIG_PATH)
    if cfg is None:
        save_json_atomic(CONFIG_PATH, DEFAULT_CONFIG)
        cfg = DEFAULT_CONFIG
    cfg = deep_merge(DEFAULT_CONFIG, cfg)
    return apply_env_overrides(cfg)


def setup_logging(cfg):
    ensure_dirs()
    log_cfg = cfg.get("log", {})
    logger = logging.getLogger("maoyan")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s",
                            datefmt="%Y-%m-%d %H:%M:%S")
    fh = RotatingFileHandler(
        os.path.join(LOG_DIR, "monitor.log"),
        maxBytes=int(log_cfg.get("max_bytes", 2097152)),
        backupCount=int(log_cfg.get("backup_count", 3)),
        encoding="utf-8",
    )
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
        ch = logging.StreamHandler(stream=sys.stdout)
        ch.setFormatter(fmt)
        logger.addHandler(ch)
    return logger


# --------------------------------------------------------------------------
# 抓取与解析
# --------------------------------------------------------------------------

def http_get(url, cfg, log):
    http_cfg = cfg.get("http", {})
    timeout = int(http_cfg.get("timeout", 15))
    retries = max(1, int(http_cfg.get("retries", 3)))
    ua = http_cfg.get("user_agent", UA)
    headers = {
        "User-Agent": ua,
        "Referer": "https://m.maoyan.com/",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            return raw
        except Exception as e:  # noqa: BLE001 - 网络错误统一重试
            last_err = e
            log.warning("请求失败(%s/%s) %s: %s", attempt, retries, url, e)
            if attempt < retries:
                time.sleep(min(2 ** attempt, 10))
    raise RuntimeError("请求失败: %s" % last_err)


def decode_body(raw):
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def movie_matches(title, movie_id, movie_cfg):
    want_id = movie_cfg.get("id")
    if want_id not in (None, "", 0) and str(movie_id) == str(want_id):
        return True
    t = norm(title)
    for name in movie_cfg.get("names") or []:
        n = norm(name)
        if n and n in t:
            return True
    return False


def hall_matches(hall, fmt, keywords):
    hay = (hall or "") + " " + (fmt or "")
    up = hay.upper()
    return any(k.upper() in up for k in keywords)


def collect_cinema(cinema_cfg, cfg, log):
    """返回该影院在目标日期内的 IMAX 场次快照。"""
    cid = str(cinema_cfg["id"])
    raw = http_get(API_URL.format(cid=cid), cfg, log)
    data = json.loads(decode_body(raw))
    show_data = data.get("showData") or {}
    cinema_name = show_data.get("cinemaName") or cinema_cfg.get("name") or cid
    movies = show_data.get("movies") or []

    movie = None
    for m in movies:
        if movie_matches(m.get("nm"), m.get("id"), cfg.get("movie", {})):
            movie = m
            break

    target_dates = set(cfg.get("dates") or [])
    keywords = cfg.get("hall_keywords") or ["IMAX"]
    shows = {}
    all_dates = []

    if movie is not None:
        for group in movie.get("shows") or []:
            show_date = group.get("showDate")
            if show_date:
                all_dates.append(show_date)
            if show_date not in target_dates:
                continue
            for p in group.get("plist") or []:
                hall = p.get("th") or ""
                fmt = p.get("tp") or ""
                if not hall_matches(hall, fmt, keywords):
                    continue
                seq = str(p.get("seqNo") or "")
                key = "%s:%s" % (cid, seq or "%s|%s|%s" % (show_date, p.get("tm"), hall))
                shows[key] = {
                    "date": show_date,
                    "time": p.get("tm") or "",
                    "hall": hall,
                    "format": fmt,
                    "status": p.get("ticketStatus"),
                    "status_text": p.get("ticketStatusContent") or "",
                    "price": str(p.get("vipPrice") or ""),
                    "seq": seq,
                }

    return {
        "cid": cid,
        "name": cinema_name,
        "movie_found": movie is not None,
        "movie_title": (movie or {}).get("nm") or "",
        "movie_id": (movie or {}).get("id"),
        "all_dates": sorted(set(all_dates)),
        "shows": shows,
    }


# --------------------------------------------------------------------------
# 差集与状态
# --------------------------------------------------------------------------

def status_label(code):
    try:
        return STATUS_LABEL.get(int(code), "状态%s" % code)
    except (TypeError, ValueError):
        return "状态%s" % code


def compute_events(state, snapshot, cfg):
    """对比上次快照与本次快照，产出待通知事件。"""
    events = []
    notified = state.setdefault("notified", {})
    prev_cinemas = state.setdefault("cinemas", {})
    notify_listing = bool(cfg.get("notify_on_listing", True))

    for cid, cur in snapshot.items():
        prev = prev_cinemas.get(cid, {})
        was_found = bool(prev.get("movie_found"))
        listed_notified = bool(prev.get("listed_notified"))

        if cur["movie_found"] and notify_listing and not was_found and not listed_notified:
            events.append({
                "kind": "listed",
                "cid": cid,
                "cinema": cur["name"],
                "dates": cur["all_dates"],
                "movie": cur["movie_title"],
            })

        for key, show in cur["shows"].items():
            last = notified.get(key)
            if last is None:
                events.append(dict(show, kind="new", cid=cid, cinema=cur["name"], key=key))
            elif str(last) != str(show.get("status")):
                old_show = (prev.get("shows") or {}).get(key, {})
                events.append(dict(
                    show, kind="status", cid=cid, cinema=cur["name"], key=key,
                    old_status=old_show.get("status", last),
                ))

    events.sort(key=lambda e: (
        0 if e["kind"] == "listed" else 1,
        e.get("cid", ""),
        e.get("date", ""),
        e.get("time", ""),
    ))
    return events


def apply_notified(state, events):
    notified = state.setdefault("notified", {})
    for e in events:
        if e["kind"] == "listed":
            state["cinemas"].setdefault(e["cid"], {})["listed_notified"] = True
        else:
            notified[e["key"]] = str(e.get("status"))


def save_snapshot(state, snapshot):
    cinemas = state.setdefault("cinemas", {})
    for cid, cur in snapshot.items():
        entry = cinemas.setdefault(cid, {})
        entry.update({
            "name": cur["name"],
            "movie_found": cur["movie_found"],
            "movie_title": cur["movie_title"],
            "movie_id": cur["movie_id"],
            "all_dates": cur["all_dates"],
            "shows": cur["shows"],
            "updated_at": now_str(),
        })


# --------------------------------------------------------------------------
# 通知
# --------------------------------------------------------------------------

def send_email(cfg, subject, body_html, log):
    e = cfg.get("notify", {}).get("email", {})
    if not e.get("enabled"):
        return False, "邮件通道未启用"
    username = (e.get("username") or "").strip()
    password = (e.get("password") or "").strip()
    to_list = [x.strip() for x in (e.get("to") or []) if x and x.strip()]
    if not (username and password and to_list):
        return False, "邮件未配置完整（用户名/授权码/收件人）"

    msg = MIMEText(body_html, "html", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = username
    msg["To"] = ", ".join(to_list)

    host = e.get("smtp_host", "smtp.qq.com")
    port = int(e.get("smtp_port", 465))
    try:
        if e.get("use_ssl", True):
            ctx = ssl.create_default_context()
            with smtplib.SMTP_SSL(host, port, timeout=25, context=ctx) as s:
                s.login(username, password)
                s.sendmail(username, to_list, msg.as_string())
        else:
            with smtplib.SMTP(host, port, timeout=25) as s:
                s.starttls(context=ssl.create_default_context())
                s.login(username, password)
                s.sendmail(username, to_list, msg.as_string())
        log.info("邮件已发送 -> %s", ", ".join(to_list))
        return True, "ok"
    except Exception as ex:  # noqa: BLE001
        log.error("邮件发送失败: %s", ex)
        return False, str(ex)


def send_push(cfg, subject, body_html, log):
    p = cfg.get("notify", {}).get("push", {})
    provider = (p.get("provider") or "none").lower()
    token = (p.get("token") or "").strip()
    if provider == "none" or not token:
        return False, "未启用"

    try:
        if provider == "pushplus":
            url = "https://www.pushplus.plus/send"
            payload = json.dumps({
                "token": token,
                "title": subject,
                "content": body_html,
                "template": "html",
            }).encode("utf-8")
            req = urllib.request.Request(url, data=payload, headers={
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0",
            })
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8", "replace")
            log.info("PushPlus 返回: %s", raw[:200])
            return True, raw[:200]
        if provider == "serverchan":
            url = "https://sctapi.ftqq.com/%s.send" % token
            data = urllib.parse.urlencode({
                "title": subject,
                "desp": body_html,
            }).encode("utf-8")
            req = urllib.request.Request(url, data=data, headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "Mozilla/5.0",
            })
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8", "replace")
            log.info("Server酱 返回: %s", raw[:200])
            return True, raw[:200]
        return False, "未知推送方式: %s" % provider
    except Exception as ex:  # noqa: BLE001
        log.error("推送发送失败(%s): %s", provider, ex)
        return False, str(ex)


def notify_all(cfg, subject, body_html, log):
    ok_email, msg_email = send_email(cfg, subject, body_html, log)
    ok_push, msg_push = send_push(cfg, subject, body_html, log)
    if ok_email or ok_push:
        return True
    log.error("所有通知通道均失败: email=%s push=%s", msg_email, msg_push)
    return False


def render_alert(events, cfg, run_time):
    movie = (cfg.get("movie", {}).get("names") or ["影片"])[0]
    dates = cfg.get("dates") or []
    new_events = [e for e in events if e["kind"] == "new"]
    status_events = [e for e in events if e["kind"] == "status"]
    listed_events = [e for e in events if e["kind"] == "listed"]

    parts = []
    if new_events:
        parts.append("新增 %d 场" % len(new_events))
    if status_events:
        parts.append("状态变化 %d 条" % len(status_events))
    if listed_events:
        parts.append("新上架 %d 家影院" % len(listed_events))
    subject = "【猫眼开票】%s IMAX：%s" % (movie, "，".join(parts))

    rows = []
    for e in events:
        if e["kind"] == "listed":
            dates_txt = "、".join(e["dates"][:6]) or "暂无排片"
            rows.append(
                "<tr><td>%s</td><td colspan=\"6\">影院已上架《%s》，当前可见日期：%s。"
                "目标日期一有场次会立即再通知。</td></tr>" % (
                    html.escape(e["cinema"]), html.escape(e["movie"]), html.escape(dates_txt))
            )
            continue
        if e["kind"] == "new":
            change = "<b style=\"color:#c0392b\">新增场次</b>"
        else:
            change = "状态变化：%s → %s" % (
                html.escape(status_label(e.get("old_status"))),
                html.escape(status_label(e.get("status"))),
            )
        rows.append(
            "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                html.escape(e["cinema"]),
                html.escape(e.get("date", "")),
                html.escape(e.get("time", "")),
                html.escape(e.get("hall", "")),
                html.escape(e.get("format", "")),
                html.escape(status_label(e.get("status"))),
                change,
            )
        )

    cinema_links = "".join(
        "<li><a href=\"https://www.maoyan.com/cinema/%s\">%s</a></li>" % (
            html.escape(str(c["id"])), html.escape(c["name"]))
        for c in cfg.get("cinemas", [])
    )

    body = """<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="font-family:-apple-system,'Microsoft YaHei',sans-serif;color:#222;line-height:1.6">
<h2 style="margin:0 0 8px">%s</h2>
<p style="color:#666;margin:0 0 12px">检查时间：%s<br>
监测范围：%s，%s ~ %s，%s</p>
<table cellspacing="0" cellpadding="6" border="1"
       style="border-collapse:collapse;border-color:#ddd;font-size:14px">
<thead style="background:#f5f5f5"><tr>
<th>影院</th><th>日期</th><th>时间</th><th>影厅</th><th>制式</th><th>状态</th><th>变化</th>
</tr></thead>
<tbody>%s</tbody></table>
<p style="margin-top:16px">购票入口：</p><ul>%s</ul>
<p style="color:#999;font-size:12px">由猫眼开票监测器自动发送。状态码含义按接口实测推断：0=可购票，1=预售/待开售。</p>
</body></html>""" % (
        html.escape(subject),
        html.escape(run_time),
        html.escape(cfg.get("city", "上海")),
        html.escape(dates[0] if dates else ""),
        html.escape(dates[-1] if dates else ""),
        html.escape("、".join(cfg.get("hall_keywords") or [])),
        "".join(rows),
        cinema_links,
    )
    return subject, body


def render_baseline(snapshot, cfg, run_time):
    movie = (cfg.get("movie", {}).get("names") or ["影片"])[0]
    total = sum(len(v["shows"]) for v in snapshot.values())
    subject = "【猫眼】%s 监测已启动：目标日期当前已有 %d 场 IMAX" % (movie, total)
    rows = []
    for cid, cur in snapshot.items():
        if not cur["shows"]:
            continue
        for show in cur["shows"].values():
            rows.append(
                "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                    html.escape(cur["name"]), html.escape(show["date"]),
                    html.escape(show["time"]), html.escape(show["hall"]),
                    html.escape(status_label(show["status"])),
                )
            )
    body = """<!DOCTYPE html><html><head><meta charset="utf-8"></head>
<body style="font-family:-apple-system,'Microsoft YaHei',sans-serif">
<h2>%s</h2>
<p>检查时间：%s。这是首次运行，已把下表作为基线；之后只会在新增场次、开票状态变化或影院新上架时提醒。</p>
<table cellspacing="0" cellpadding="6" border="1" style="border-collapse:collapse">
<thead style="background:#f5f5f5"><tr><th>影院</th><th>日期</th><th>时间</th><th>影厅</th><th>状态</th></tr></thead>
<tbody>%s</tbody></table></body></html>""" % (
        html.escape(subject), html.escape(run_time), "".join(rows))
    return subject, body


def render_failure(cinema_name, count, err, cfg):
    subject = "【猫眼监测】%s 抓取连续失败 %d 次" % (cinema_name, count)
    body = """<!DOCTYPE html><html><head><meta charset="utf-8"></head>
<body style="font-family:-apple-system,'Microsoft YaHei',sans-serif">
<h2>%s</h2><p>时间：%s</p><p>最近一次错误：<code>%s</code></p>
<p>程序仍在重试。若持续失败，请检查网络或猫眼接口，日志见 logs/monitor.log。</p>
</body></html>""" % (
        html.escape(subject), html.escape(now_str()), html.escape(str(err)))
    return subject, body


# --------------------------------------------------------------------------
# 核心检查
# --------------------------------------------------------------------------

def next_interval(cfg):
    night = cfg.get("night") or {}
    try:
        start = datetime.strptime(night.get("start", "01:00"), "%H:%M").time()
        end = datetime.strptime(night.get("end", "07:00"), "%H:%M").time()
        now = datetime.now().time()
        in_night = (start <= now < end) if start <= end else (now >= start or now < end)
        if in_night:
            return int(night.get("interval_sec", 900))
    except Exception:
        pass
    return int(cfg.get("poll_interval_sec", 300))


def run_once(cfg, log, dry_run=False):
    """抓取一轮；返回 (snapshot, events, failures, notes)。"""
    snapshot = {}
    failures = {}
    notes = []
    for cinema in cfg.get("cinemas", []):
        cid = str(cinema["id"])
        try:
            cur = collect_cinema(cinema, cfg, log)
            snapshot[cid] = cur
            log.info("抓取成功 %s(%s) 影片上架=%s 目标场次=%d 可见日期=%s",
                     cur["name"], cid, cur["movie_found"], len(cur["shows"]),
                     ",".join(cur["all_dates"][:10]))
        except Exception as ex:  # noqa: BLE001
            failures[cid] = str(ex)
            notes.append("%s 抓取失败: %s" % (cinema.get("name", cid), ex))
            log.error("抓取失败 %s(%s): %s", cinema.get("name", cid), cid, ex)

    state = load_json(STATE_PATH, {}) or {}
    state.setdefault("version", 1)
    state.setdefault("cinemas", {})
    state.setdefault("notified", {})
    state.setdefault("failures", {})

    first_run = not state.get("initialized")
    events = []
    if snapshot:
        events = compute_events(state, snapshot, cfg)

    if dry_run:
        log.info("[dry-run] 首次=%s 事件=%d 失败=%d", first_run, len(events), len(failures))
        return snapshot, events, failures, notes, first_run

    # 失败计数与分级告警
    for cid in failures:
        f = state["failures"].setdefault(cid, {"count": 0, "last_alert": 0})
        f["count"] = int(f.get("count", 0)) + 1
        for threshold in (3, 10, 30):
            if f["count"] >= threshold and int(f.get("last_alert", 0)) < threshold:
                name = next((c["name"] for c in cfg.get("cinemas", [])
                             if str(c["id"]) == cid), cid)
                subject, body = render_failure(name, f["count"], failures[cid], cfg)
                notify_all(cfg, subject, body, log)
                f["last_alert"] = threshold
    for cid in snapshot:
        f = state["failures"].setdefault(cid, {"count": 0, "last_alert": 0})
        f["count"] = 0
        f["last_alert"] = 0

    notify_ok = True
    if first_run and not snapshot:
        log.warning("本轮没有任何影院抓取成功，基线尚未建立，下一轮继续按首跑处理")
    elif first_run:
        save_snapshot(state, snapshot)
        state["initialized"] = True
        state["initialized_at"] = now_str()
        target_total = sum(len(v["shows"]) for v in snapshot.values())
        if target_total > 0:
            subject, body = render_baseline(snapshot, cfg, now_str())
            notify_ok = notify_all(cfg, subject, body, log)
        else:
            log.info("首次运行：目标日期暂无 IMAX 场次，基线已建立（不发送启动邮件）")
        if notify_ok:
            # 基线场次视为已通知，避免下一轮重复报“新增”
            for cid, cur in snapshot.items():
                for key in cur["shows"]:
                    state["notified"][key] = str(cur["shows"][key].get("status"))
                if cur["movie_found"]:
                    state["cinemas"].setdefault(cid, {})["listed_notified"] = True
    else:
        save_snapshot(state, snapshot)
        if events:
            subject, body = render_alert(events, cfg, now_str())
            notify_ok = notify_all(cfg, subject, body, log)
            if notify_ok:
                apply_notified(state, events)
                log.info("已发送告警：%s", subject)
            else:
                log.warning("告警发送失败，下一轮重试")
        else:
            log.info("无变化，静默")

    if snapshot:
        state["last_ok"] = now_str()
    state["last_error"] = failures or None
    if os.environ.get("MAOYAN_CI") == "1":
        # CI 靠提交 state.json 持久化：剥掉每次都会变的时间戳，
        # 只有真正影响判断的变化（已通知场次、上架标记、失败计数）才产生提交。
        state.pop("last_ok", None)
        for cur in state.get("cinemas", {}).values():
            cur.pop("updated_at", None)
    save_json_atomic(STATE_PATH, state)
    return snapshot, events, failures, notes, first_run


# --------------------------------------------------------------------------
# 常驻
# --------------------------------------------------------------------------

def acquire_lock():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", LOCK_PORT))
        s.listen(1)
        return s
    except OSError:
        s.close()
        return None


def write_pid():
    with open(PID_PATH, "w", encoding="ascii") as f:
        f.write(str(os.getpid()))


def remove_pid():
    try:
        os.remove(PID_PATH)
    except OSError:
        pass


def run_loop(cfg, log):
    lock = acquire_lock()
    if lock is None:
        log.error("已有实例在运行（端口 %d 被占用），本次退出", LOCK_PORT)
        return 2
    write_pid()
    log.info("监测启动 pid=%d 间隔=%ds 夜间=%ds", os.getpid(),
             int(cfg.get("poll_interval_sec", 300)),
             int((cfg.get("night") or {}).get("interval_sec", 900)))
    try:
        while True:
            try:
                run_once(cfg, log)
            except Exception as ex:  # noqa: BLE001 - 常驻进程绝不能因为一轮异常退出
                log.exception("本轮检查异常: %s", ex)
            sleep_sec = next_interval(cfg)
            log.info("休眠 %d 秒后继续", sleep_sec)
            time.sleep(sleep_sec)
    except KeyboardInterrupt:
        log.info("收到中断，退出")
    finally:
        remove_pid()
        try:
            lock.close()
        except Exception:
            pass
    return 0


# --------------------------------------------------------------------------
# 命令
# --------------------------------------------------------------------------

def cmd_status(cfg, log):
    print("配置文件: %s" % CONFIG_PATH)
    print("监测影片: %s (id=%s)" % (
        "、".join(cfg["movie"].get("names") or []), cfg["movie"].get("id")))
    print("目标日期: %s" % "、".join(cfg.get("dates") or []))
    print("影厅过滤: %s" % "、".join(cfg.get("hall_keywords") or []))
    state = load_json(STATE_PATH, {}) or {}
    print("状态文件: %s" % ("已存在，初始化于 %s" % state.get("initialized_at", "?")
                          if state.get("initialized") else "不存在（尚未首跑）"))
    print("-" * 72)
    for cinema in cfg.get("cinemas", []):
        cid = str(cinema["id"])
        entry = (state.get("cinemas") or {}).get(cid, {})
        shows = entry.get("shows") or {}
        print("%s (%s)" % (cinema["name"], cid))
        if entry:
            print("  上次成功: %s  影片上架: %s %s  可见日期: %s" % (
                entry.get("updated_at", "?"),
                "是" if entry.get("movie_found") else "否",
                entry.get("movie_title", ""),
                ",".join(entry.get("all_dates") or []) or "-"))
        else:
            print("  尚无基线数据")
        if shows:
            for show in sorted(shows.values(), key=lambda s: (s["date"], s["time"])):
                print("   %s %s  %s  %s  [%s]" % (
                    show["date"], show["time"], show["hall"], show["format"],
                    status_label(show.get("status"))))
        else:
            print("  目标日期暂无可售 IMAX 场次")
    print("-" * 72)
    print("已记录通知场次: %d" % len(state.get("notified") or {}))
    print("日志: %s" % os.path.join(LOG_DIR, "monitor.log"))


def cmd_setup(cfg, log):
    print("=== 猫眼监测器 通知配置 ===")
    e = cfg["notify"]["email"]
    cur_user = e.get("username") or ""
    v = input("QQ 邮箱地址%s: " % (" [%s]" % cur_user if cur_user else "")).strip()
    if v:
        e["username"] = v
    if e.get("username"):
        pwd = input("SMTP 授权码（QQ邮箱 设置-账户 开启 SMTP 后生成，不是登录密码）: ").strip()
        if pwd:
            e["password"] = pwd
    default_to = ", ".join(e.get("to") or ([e["username"]] if e.get("username") else []))
    v = input("收件人邮箱，多个用逗号分隔%s: " % (" [%s]" % default_to if default_to else "")).strip()
    if v:
        e["to"] = [x.strip() for x in re.split(r"[,，;；]", v) if x.strip()]
    elif not e.get("to") and e.get("username"):
        e["to"] = [e["username"]]
    e["enabled"] = True

    print("可选微信推送：1) 不用  2) PushPlus  3) Server酱")
    choice = input("选择 [1]: ").strip() or "1"
    push = cfg["notify"]["push"]
    if choice == "2":
        push["provider"] = "pushplus"
        push["token"] = input("PushPlus token: ").strip() or push.get("token", "")
    elif choice == "3":
        push["provider"] = "serverchan"
        push["token"] = input("Server酱 SendKey: ").strip() or push.get("token", "")
    else:
        push["provider"] = "none"

    save_json_atomic(CONFIG_PATH, cfg)
    print("已保存 %s" % CONFIG_PATH)
    if e.get("username") and e.get("password") and e.get("to"):
        ans = input("现在发送一封测试邮件？[Y/n]: ").strip().lower()
        if ans in ("", "y", "yes"):
            subject = "【猫眼】测试邮件"
            body = "<p>如果你看到这封邮件，通知通道工作正常。</p>"
            ok, msg = send_email(cfg, subject, body, log)
            print("测试邮件: %s %s" % ("成功" if ok else "失败", msg))


def cmd_test_notify(cfg, log):
    subject = "【猫眼】测试通知 %s" % now_str()
    body = ("<p>这是一条测试通知。若你收到它，说明告警通道可用。</p>"
            "<p>监测：沙丘3 / 上海两家影院 / 2027-01-01 ~ 01-03 / IMAX。</p>")
    ok = notify_all(cfg, subject, body, log)
    print("通知发送: %s" % ("成功" if ok else "失败，请检查 config.json 或看日志"))
    return 0 if ok else 1


def cmd_self_check(cfg, log):
    """离线验证差集逻辑，并生成一封示例告警邮件。"""
    ensure_dirs()
    state = {"version": 1, "cinemas": {}, "notified": {}, "failures": {}}
    snap1 = {
        "37534": {"cid": "37534", "name": "MOViE MOViE 影城（前滩太古里店）",
                  "movie_found": False, "movie_title": "", "movie_id": None,
                  "all_dates": [], "shows": {}},
        "42020": {"cid": "42020", "name": "正大乐影城（上海正大广场IMAX店）",
                  "movie_found": False, "movie_title": "", "movie_id": None,
                  "all_dates": [], "shows": {}},
    }
    events0 = compute_events(state, snap1, cfg)
    assert events0 == [], events0
    save_snapshot(state, snap1)

    snap2 = json.loads(json.dumps(snap1))
    snap2["42020"]["movie_found"] = True
    snap2["42020"]["movie_title"] = "沙丘3"
    snap2["42020"]["movie_id"] = 1503101
    snap2["42020"]["all_dates"] = ["2026-12-19", "2026-12-20", "2027-01-01"]
    snap2["42020"]["shows"] = {
        "TESTSEQ001": {"date": "2027-01-01", "time": "19:30", "hall": "激光IMAX厅",
                       "format": "IMAX2D", "status": 1, "status_text": "",
                       "price": "", "seq": "TESTSEQ001"},
    }
    events1 = compute_events(state, snap2, cfg)
    kinds = sorted(e["kind"] for e in events1)
    assert kinds == ["listed", "new"], kinds

    subject, body = render_alert(events1, cfg, now_str())
    sample = os.path.join(LOG_DIR, "sample_alert.html")
    with open(sample, "w", encoding="utf-8") as f:
        f.write(body)
    print("自检通过：首轮无事件，第二轮识别出 %s" % kinds)
    print("示例告警邮件已写入: %s" % sample)
    print("示例邮件主题: %s" % subject)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="猫眼电影 IMAX 开票监测器")
    parser.add_argument("--once", action="store_true", help="只检查一次")
    parser.add_argument("--dry-run", action="store_true", help="只检查并打印，不写状态不发通知")
    parser.add_argument("--setup", action="store_true", help="交互式配置通知")
    parser.add_argument("--test-notify", action="store_true", help="发送测试通知")
    parser.add_argument("--self-check", action="store_true", help="离线自检并生成示例邮件")
    parser.add_argument("--status", action="store_true", help="查看当前基线")
    args = parser.parse_args(argv)

    cfg = load_config()
    log = setup_logging(cfg)

    if args.setup:
        cmd_setup(cfg, log)
        return 0
    if args.test_notify:
        return cmd_test_notify(cfg, log)
    if args.self_check:
        return cmd_self_check(cfg, log)
    if args.status:
        cmd_status(cfg, log)
        return 0
    if args.once or args.dry_run:
        snapshot, events, failures, notes, first_run = run_once(cfg, log, dry_run=args.dry_run)
        print("-" * 60)
        print("首次运行: %s" % ("是" if first_run else "否"))
        for cid, cur in snapshot.items():
            print("%s: 影片上架=%s 目标场次=%d 可见日期=%s" % (
                cur["name"], cur["movie_found"], len(cur["shows"]),
                ",".join(cur["all_dates"][:8]) or "-"))
        for e in events:
            if e["kind"] == "listed":
                print("  [上架] %s 可见日期 %s" % (e["cinema"], ",".join(e["dates"])))
            else:
                print("  [%s] %s %s %s %s -> %s" % (
                    "新增" if e["kind"] == "new" else "状态",
                    e["cinema"], e["date"], e["time"], e["hall"],
                    status_label(e["status"])))
        for cid, err in failures.items():
            print("  [失败] %s: %s" % (cid, err))
        if args.dry_run:
            print("dry-run：未写入 state.json，未发送通知")
        return 0

    return run_loop(cfg, log)


if __name__ == "__main__":
    sys.exit(main())
