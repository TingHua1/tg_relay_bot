#!/usr/bin/env python3
"""Minimal Telegram DM relay: strangers -> admin, admin replies in-thread -> user."""
from __future__ import annotations

import json
import os
import sqlite3
import time
import urllib.parse
import urllib.request
from pathlib import Path

TOKEN = os.environ.get("TG_RELAY_BOT_TOKEN", "").strip()
ADMIN_CHAT_ID = os.environ.get("TG_RELAY_ADMIN_CHAT_ID", "").strip()
DB_PATH = Path(os.environ.get("TG_RELAY_DB", "/var/lib/tg-relay-bot/relay.db"))
API = f"https://api.telegram.org/bot{TOKEN}"


def api(method: str, **params):
    data = {k: v for k, v in params.items() if v is not None}
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(f"{API}/{method}", data=body)
    with urllib.request.urlopen(req, timeout=45) as r:
        result = json.load(r)
    if not result.get("ok"):
        raise RuntimeError(f"Telegram {method} failed: {result}")
    return result["result"]


def init_db():
    DB_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.execute("CREATE TABLE IF NOT EXISTS relay_map (admin_message_id INTEGER PRIMARY KEY, user_chat_id INTEGER NOT NULL, created_at INTEGER NOT NULL)")
    con.execute("CREATE TABLE IF NOT EXISTS contacts (user_chat_id INTEGER PRIMARY KEY, label TEXT NOT NULL, first_seen_at INTEGER NOT NULL, last_seen_at INTEGER NOT NULL)")
    columns = {row[1] for row in con.execute("PRAGMA table_info(contacts)")}
    if "last_admin_message_id" not in columns:
        con.execute("ALTER TABLE contacts ADD COLUMN last_admin_message_id INTEGER")
    con.execute("CREATE TABLE IF NOT EXISTS relay_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS ad_quarantine ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, received_at INTEGER NOT NULL, user_chat_id INTEGER NOT NULL, "
        "label TEXT NOT NULL, source_message_id INTEGER NOT NULL, content_type TEXT NOT NULL, "
        "text_preview TEXT NOT NULL, matched_rules TEXT NOT NULL, risk_score INTEGER NOT NULL, "
        "status TEXT NOT NULL DEFAULT 'quarantined', UNIQUE(user_chat_id, source_message_id))"
    )
    con.execute("CREATE INDEX IF NOT EXISTS idx_ad_quarantine_day ON ad_quarantine(received_at, status)")
    # Preserve historical contacts from the old reply map so the first message
    # after this upgrade is correctly marked as returning, not new.
    con.execute(
        "INSERT OR IGNORE INTO contacts (user_chat_id, label, first_seen_at, last_seen_at) "
        "SELECT user_chat_id, '历史联系人（ID ' || user_chat_id || '）', MIN(created_at), MAX(created_at) "
        "FROM relay_map GROUP BY user_chat_id"
    )
    con.execute(
        "UPDATE contacts SET last_admin_message_id = ("
        "SELECT MAX(admin_message_id) FROM relay_map WHERE relay_map.user_chat_id = contacts.user_chat_id"
        ") WHERE last_admin_message_id IS NULL"
    )
    con.commit()
    return con


def user_label(user: dict) -> str:
    name = " ".join(x for x in [user.get("first_name"), user.get("last_name")] if x)
    username = f"@{user['username']}" if user.get("username") else "无用户名"
    return f"{name or '未命名'}｜{username}｜ID {user.get('id', '?')}"


AD_RULES = {
    "gambling": (4, ("分分彩", "时时彩", "下注", "博彩", "赌博", "赌彩平台", "开奖")),
    "solicitation": (3, ("开户员", "代理开户", "致富频道", "稳定挂机", "挂机项目", "自动下注", "人工计划")),
    "bulk_marketing": (2, ("群发器", "免费使用", "稳赚", "躺赚", "日赚", "带单")),
}


def message_text(message: dict) -> str:
    return str(message.get("text") or message.get("caption") or "").strip()


def ad_assessment(message: dict) -> tuple[int, list[str]]:
    text = message_text(message).lower()
    if not text:
        return 0, []
    score, rules = 0, []
    for name, (points, words) in AD_RULES.items():
        hits = [word for word in words if word in text]
        if hits:
            score += points
            rules.append(f"{name}:{','.join(hits)}")
    handles = set(__import__("re").findall(r"(?<![\w@])@[A-Za-z0-9_]{4,}", text))
    if len(handles) >= 2:
        score += 2
        rules.append(f"multi_handle:{len(handles)}")
    links = __import__("re").findall(r"(?:https?://|t\.me/)[^\s]+", text)
    if links and (score >= 3 or len(handles) >= 1):
        score += 1
        rules.append("promotion_link")
    return score, rules


def quarantine_ad(con, message: dict, label: str, score: int, rules: list[str]) -> None:
    text = message_text(message)
    preview = " ".join(text.split())[:500] if text else "[非文本内容]"
    content_type = "text" if message.get("text") else ("caption" if message.get("caption") else "media")
    con.execute(
        "INSERT OR IGNORE INTO ad_quarantine "
        "(received_at,user_chat_id,label,source_message_id,content_type,text_preview,matched_rules,risk_score) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (int(time.time()), message["chat"]["id"], label, message["message_id"], content_type, preview, "; ".join(rules), score),
    )
    con.commit()


def forward_to_admin(con, message: dict):
    user = message.get("from") or {}
    chat_id = message["chat"]["id"]
    label = user_label(user)
    now = int(time.time())
    score, rules = ad_assessment(message)
    known_row = con.execute("SELECT last_admin_message_id FROM contacts WHERE user_chat_id = ?", (chat_id,)).fetchone()
    known = known_row is not None
    previous_message_id = known_row[0] if known_row else None
    active = con.execute("SELECT value FROM relay_state WHERE key = 'active_contact' ").fetchone()
    switched = active is None or active[0] != str(chat_id)

    con.execute(
        "INSERT INTO contacts (user_chat_id, label, first_seen_at, last_seen_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(user_chat_id) DO UPDATE SET label = excluded.label, last_seen_at = excluded.last_seen_at",
        (chat_id, label, now, now),
    )
    con.execute(
        "INSERT INTO relay_state (key, value) VALUES ('active_contact', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(chat_id),),
    )

    # Scores >= 5 require either an explicit gambling/solicitation phrase or
    # several independent spam signals; quarantine without contacting admin.
    if score >= 5:
        quarantine_ad(con, message, label, score, rules)
        return

    if switched:
        prefix = "🆕 新联系人" if not known else "📨 已联系过的联系人"
        header_params = {"chat_id": ADMIN_CHAT_ID, "text": f"{prefix}：{label}\n回复本消息或下方转发消息即可回复对方。"}
        if known and previous_message_id:
            header_params["reply_to_message_id"] = previous_message_id
        header = api("sendMessage", **header_params)
        con.execute("INSERT OR REPLACE INTO relay_map VALUES (?, ?, ?)", (header["message_id"], chat_id, now))

    forwarded = api("forwardMessage", chat_id=ADMIN_CHAT_ID, from_chat_id=chat_id, message_id=message["message_id"])
    con.execute("INSERT OR REPLACE INTO relay_map VALUES (?, ?, ?)", (forwarded["message_id"], chat_id, now))
    con.execute("UPDATE contacts SET last_admin_message_id = ? WHERE user_chat_id = ?", (forwarded["message_id"], chat_id))
    con.commit()


def reply_to_user(con, message: dict):
    reply = message.get("reply_to_message") or {}
    row = con.execute("SELECT user_chat_id FROM relay_map WHERE admin_message_id = ?", (reply.get("message_id"),)).fetchone()
    if not row:
        return False
    text = message.get("text") or message.get("caption")
    if text:
        api("sendMessage", chat_id=row[0], text=text)
    else:
        # Preserve admin media/documents without requiring file downloads.
        api("copyMessage", chat_id=row[0], from_chat_id=message["chat"]["id"], message_id=message["message_id"])
    return True


def admin_ad_command(con, message: dict) -> bool:
    """Handle /ads, /release <id>, and /drop <id> from the administrator."""
    text = (message.get("text") or "").strip()
    command, _, arg = text.partition(" ")
    command = command.lower().split("@", 1)[0]
    arg = arg.strip()
    if command not in {"/ads", "/release", "/drop"}:
        return False
    if command == "/ads":
        try:
            limit = int(arg or "20")
        except ValueError:
            limit = 20
        limit = max(1, min(limit, 50))
        rows = con.execute(
            "SELECT id, received_at, label, text_preview, matched_rules, risk_score FROM ad_quarantine "
            "WHERE status = 'quarantined' ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        if not rows:
            api("sendMessage", chat_id=ADMIN_CHAT_ID, text="🛡️ 当前没有待处理的广告隔离记录。")
            return True
        parts = [f"🛡️ 待处理广告隔离记录（最近 {len(rows)} 条）"]
        for record_id, received_at, label, preview, rules, score in rows:
            when = time.strftime("%m-%d %H:%M", time.localtime(received_at))
            preview = " ".join((preview or "").split())[:120]
            parts.append(f"#{record_id}｜{when}｜风险{score}\n{label}\n{preview}\n规则：{rules}")
        body = "\n\n".join(parts)
        for start in range(0, len(body), 3500):
            api("sendMessage", chat_id=ADMIN_CHAT_ID, text=body[start:start + 3500])
        return True
    if not arg.isdigit():
        api("sendMessage", chat_id=ADMIN_CHAT_ID, text=f"用法：{command} <记录ID>")
        return True
    record_id = int(arg)
    row = con.execute("SELECT user_chat_id, label, source_message_id, status FROM ad_quarantine WHERE id = ?", (record_id,)).fetchone()
    if not row:
        api("sendMessage", chat_id=ADMIN_CHAT_ID, text=f"未找到隔离记录 #{record_id}。")
        return True
    user_chat_id, label, source_message_id, status = row
    if status != "quarantined":
        api("sendMessage", chat_id=ADMIN_CHAT_ID, text=f"记录 #{record_id} 当前状态：{status}。")
        return True
    if command == "/drop":
        con.execute("UPDATE ad_quarantine SET status = 'dropped' WHERE id = ?", (record_id,))
        con.commit()
        api("sendMessage", chat_id=ADMIN_CHAT_ID, text=f"已丢弃隔离记录 #{record_id}（{label}）。")
        return True
    try:
        forwarded = api("forwardMessage", chat_id=ADMIN_CHAT_ID, from_chat_id=user_chat_id, message_id=source_message_id)
    except Exception as exc:
        api("sendMessage", chat_id=ADMIN_CHAT_ID, text=f"放行 #{record_id} 失败：{type(exc).__name__}。原消息可能已不可访问。")
        return True
    now = int(time.time())
    con.execute("INSERT OR REPLACE INTO relay_map VALUES (?, ?, ?)", (forwarded["message_id"], user_chat_id, now))
    con.execute("UPDATE contacts SET last_admin_message_id = ? WHERE user_chat_id = ?", (forwarded["message_id"], user_chat_id))
    con.execute("UPDATE ad_quarantine SET status = 'released' WHERE id = ?", (record_id,))
    con.commit()
    api("sendMessage", chat_id=ADMIN_CHAT_ID, text=f"已放行 #{record_id}（{label}）；回复该转发消息可联系对方。")
    return True

def notify_daily_ad_summary(con) -> None:
    local_day = time.strftime("%Y-%m-%d", time.localtime())
    state_key = "ad_summary_sent:" + local_day
    if con.execute("SELECT 1 FROM relay_state WHERE key = ?", (state_key,)).fetchone():
        return
    start = int(time.mktime(time.strptime(local_day, "%Y-%m-%d")))
    end = start + 86400
    row = con.execute(
        "SELECT COUNT(*), COALESCE(MAX(risk_score),0) FROM ad_quarantine "
        "WHERE received_at >= ? AND received_at < ? AND status = 'quarantined'", (start, end)
    ).fetchone()
    count, max_score = row
    if count:
        api("sendMessage", chat_id=ADMIN_CHAT_ID,
            text=f"🛡️ 广告过滤日报｜{local_day}\n已隔离疑似广告 {count} 条（最高风险分 {max_score}）。")
    con.execute("INSERT OR REPLACE INTO relay_state (key, value) VALUES (?, ?)", (state_key, str(int(time.time()))))
    con.commit()


def main():
    if not TOKEN:
        raise SystemExit("TG_RELAY_BOT_TOKEN is empty; configure /etc/tg-relay-bot.env before starting")
    if not ADMIN_CHAT_ID:
        raise SystemExit("TG_RELAY_ADMIN_CHAT_ID is empty; configure the administrator numeric Telegram chat ID before starting")
    con = init_db()
    offset = 0
    api("deleteWebhook", drop_pending_updates=False)
    me = api("getMe")
    print(f"relay bot @{me.get('username', '?')} started", flush=True)
    while True:
        try:
            # One summary at/after local midnight; no message is sent when no ads were quarantined.
            if time.localtime().tm_hour == 0:
                notify_daily_ad_summary(con)
            updates = api("getUpdates", offset=offset, timeout=35, allowed_updates=json.dumps(["message"]))
            for update in updates:
                offset = update["update_id"] + 1
                message = update.get("message") or {}
                chat = message.get("chat") or {}
                chat_id = str(chat.get("id", ""))
                if chat_id == ADMIN_CHAT_ID:
                    if admin_ad_command(con, message):
                        continue
                    if message.get("text", "").strip() in {"/start", "/help"}:
                        api("sendMessage", chat_id=chat_id, text="回复某条转发消息即可联系对应用户。广告隔离：/ads [数量]、/release <ID>、/drop <ID>。")
                    else:
                        reply_to_user(con, message)
                elif chat.get("type") == "private":
                    if message.get("text", "").strip() == "/start":
                        api("sendMessage", chat_id=chat_id, text="消息已转交管理员，请等待回复。")
                    else:
                        forward_to_admin(con, message)
        except Exception as exc:
            print(f"relay error: {type(exc).__name__}: {exc}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()
