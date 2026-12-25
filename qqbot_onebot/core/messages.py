"""消息存储与被动回复台账.

主动消息限量, 优先被动回复: 群聊每条 msg_id 60 分钟内可回 5 条, 单聊 60 分钟内 4 条,
同一 msg_id 的多条回复用递增 msg_seq 区分. OneBot message_id 为 int32 自增, 起点随机.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time

from ..db import Database
from ..onebot.segments import with_file_ids

logger = logging.getLogger("qqbot.messages")

GROUP_PASSIVE_WINDOW = 3600      # 群消息的 msg_id: 60 分钟
GROUP_PASSIVE_BUDGET = 5
GROUP_EVENT_WINDOW = 300         # 群通知事件的 event_id: 按 5 分钟算(保守值)
C2C_PASSIVE_WINDOW = 3600        # 60 min
C2C_PASSIVE_BUDGET = 4
MID_MIN, MID_MAX = 10**8, 2**31 - 10**6  # int32 内, 起始随机
MID_BLOCK = 200   # 每次预留多少个 id(减少写库次数)
# 按 qq_msg_id 找入站消息时的时间窗(走 idx_msg_ts): 重推 / @ 副本带的是同一个平台时间戳,
# 只在事件缺 timestamp、ts 取了本地时钟时才会有偏差
SEEN_TS_SLACK = 120
# 发送接口文档写明 event_id 能回复的事件. 别的事件(入群欢迎用的 GROUP_MEMBER_ADD 等)也记作凭据,
# 平台回 40034027「该事件不支持回复」且这类事件从没回成过, 就认定整类不行: 同类凭据作废, 以后不记
EVENT_REPLY_DOCUMENTED = {
    # GROUP_MSG_RECEIVE 2026-12-18 下线, 文档改为 GROUP_BOT_RECV_SCOPE_CHANGE
    "group": frozenset({"INTERACTION_CREATE", "GROUP_ADD_ROBOT", "GROUP_BOT_RECV_SCOPE_CHANGE"}),
    "private": frozenset({"INTERACTION_CREATE", "C2C_MSG_RECEIVE", "FRIEND_ADD"}),
}
EVENT_TYPES_KV = "passive_event_types"   # {"ok": [...], "no_reply": [...]}, 元素 "群/私聊:事件名"


MAX_FIELD_CHARS = 512   # 单字段截断长度(base64 图片可达几 MB)
MAX_TEXT_CHARS = 16384  # 文字类字段另算: 截成开头 32 字, get_msg / 引用回查 / 管理台就只剩开头
# (段类型, 字段): 正文性质的字段, 不会是 base64
_TEXT_FIELDS = frozenset({("text", "text"), ("json", "data"), ("xml", "data"),
                          ("markdown", "content")})
MAX_NESTED_ITEMS = 50   # 嵌套 list 保留项数
MAX_TOTAL_CHARS = 32768  # 单条消息落库总上限


def _shrink(value, depth: int = 0, limit: int = MAX_FIELD_CHARS):
    """递归截断长字符串; 须下钻 list/dict, node 段的 data.content 里也有 base64 图."""
    if isinstance(value, str):
        if len(value) > limit:
            keep = 32 if limit == MAX_FIELD_CHARS else limit
            return f"{value[:keep]}…<省略 {len(value) - keep} 字符>"
        return value
    if depth >= 4:                      # 防御畸形/自引用结构
        return "…"
    if isinstance(value, list):
        return [_shrink(v, depth + 1) for v in value[:MAX_NESTED_ITEMS]]
    if isinstance(value, dict):
        if isinstance(value.get("type"), str) and isinstance(value.get("data"), dict):
            # 嵌套的消息段(node 的 content): 同样按段类型放宽文字字段
            return {**{k: _shrink(v, depth + 1) for k, v in value.items() if k != "data"},
                    "data": _shrink_data(value["type"], value["data"], depth + 1)}
        return {k: _shrink(v, depth + 1) for k, v in value.items()}
    return value


def _shrink_data(seg_type: str, data: dict, depth: int = 0) -> dict:
    return {k: _shrink(v, depth, MAX_TEXT_CHARS if (seg_type, k) in _TEXT_FIELDS
                       else MAX_FIELD_CHARS)
            for k, v in data.items()}


def sanitize_segments(segments) -> list[dict]:
    """入库前截断超长字段并限制总长; 媒体本体已在 data/media, 库里只留标记.
    媒体段缺 file_id 的补上: get_msg / 引用回查读的就是库里这份."""
    out: list[dict] = []
    for seg in with_file_ids([seg for seg in segments or [] if isinstance(seg, dict)]):
        seg_type = seg.get("type", "text")
        out.append({"type": seg_type,
                    "data": _shrink_data(str(seg_type), seg.get("data") or {})})
    # 兜底: 段数极多时总量仍可能超限
    encoded = json.dumps(out, ensure_ascii=False)
    if len(encoded) > MAX_TOTAL_CHARS:
        kept, size = [], 0
        for seg in out:
            size += len(json.dumps(seg, ensure_ascii=False))
            if size > MAX_TOTAL_CHARS:
                kept.append({"type": "text", "data": {
                    "text": f"…<超长消息, 省略 {len(out) - len(kept)} 段>"}})
                break
            kept.append(seg)
        return kept
    return out


class MessageStore:
    def __init__(self, db: Database):
        self.db = db
        self._mid_next = 0
        self._mid_reserved = 0
        self._lock = asyncio.Lock()
        # 事件凭据按类学到的结论, 键 "group:GROUP_MEMBER_ADD"
        self._event_ok: set[str] = set()
        self._event_no_reply: set[str] = set()

    async def load(self) -> None:
        raw = await self.db.kv_get(EVENT_TYPES_KV)
        if raw:
            try:
                learned = json.loads(raw)
                self._event_ok = set(learned.get("ok") or [])
                self._event_no_reply = set(learned.get("no_reply") or [])
            except (ValueError, AttributeError):
                logger.warning("事件凭据结论读不出, 从头学: %r", raw[:200])
        stored = await self.db.kv_get("mid_next")
        if stored is None:
            self._mid_next = MID_MIN + secrets.randbelow(10**9)
        else:
            self._mid_next = int(stored)   # 水位线, 从这继续
        self._mid_reserved = self._mid_next

    async def _alloc_mid(self) -> int:
        """按块预留 id, 库里只存水位线; 崩溃最多浪费一块, 省去每条一次写事务."""
        async with self._lock:
            if self._mid_next >= self._mid_reserved:
                self._mid_reserved = self._mid_next + MID_BLOCK
                if self._mid_reserved >= MID_MAX:
                    self._mid_next = MID_MIN
                    self._mid_reserved = MID_MIN + MID_BLOCK
                await self.db.kv_set("mid_next", str(self._mid_reserved))
            mid = self._mid_next
            self._mid_next += 1
            return mid

    async def record_incoming(
        self,
        bot_appid: str,
        chat_type: str,
        peer_openid: str,
        peer_virtual: int,
        user_virtual: int,
        qq_msg_id: str,
        segments: list[dict],
        sender: dict,
        ts: int,
        msg_idx: str = "",
        credential: bool = True,
    ) -> int:
        """credential=False: 不拿它的消息 id 做被动回复凭据."""
        mid = await self._alloc_mid()
        window = GROUP_PASSIVE_WINDOW if chat_type == "group" else C2C_PASSIVE_WINDOW
        budget = GROUP_PASSIVE_BUDGET if chat_type == "group" else C2C_PASSIVE_BUDGET
        await self.db.execute(
            "INSERT INTO messages (mid, bot_appid, direction, chat_type, peer_openid,"
            " peer_virtual, user_virtual, qq_msg_id, msg_idx, content, sender, ts,"
            " passive_expire, passive_budget, seq_used)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
            (
                mid, bot_appid, "in", chat_type, peer_openid, peer_virtual,
                user_virtual, qq_msg_id, msg_idx,
                json.dumps(sanitize_segments(segments), ensure_ascii=False),
                json.dumps(sender, ensure_ascii=False), ts,
                ts + window if credential else 0, budget if credential else 0,
            ),
        )
        return mid

    async def record_outgoing(
        self,
        bot_appid: str,
        chat_type: str,
        peer_openid: str,
        peer_virtual: int,
        bot_virtual: int,
        qq_msg_id: str,
        segments: list[dict],
        ts: int | None = None,
        msg_idx: str = "",
        media_sizes: list[int] | None = None,
        batch_mid: int | None = None,
        batch_self: bool = False,
        sent_text: str = "",
    ) -> int:
        """batch_self=True: 本行是批次首片, batch_mid 直接取自己的 mid."""
        mid = await self._alloc_mid()
        if batch_self:
            batch_mid = mid
        await self.db.execute(
            "INSERT INTO messages (mid, bot_appid, direction, chat_type, peer_openid,"
            " peer_virtual, user_virtual, qq_msg_id, msg_idx, content, sender, ts,"
            " media_sizes, batch_mid, sent_text)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                mid, bot_appid, "out", chat_type, peer_openid, peer_virtual,
                bot_virtual, qq_msg_id, msg_idx,
                json.dumps(sanitize_segments(segments), ensure_ascii=False), "{}",
                ts or int(time.time()),
                json.dumps(media_sizes) if media_sizes else "",
                batch_mid or 0,
                sent_text,
            ),
        )
        return mid

    async def update_content(self, mid: int, segments: list[dict]) -> None:
        await self.db.execute(
            "UPDATE messages SET content=? WHERE mid=?",
            (json.dumps(sanitize_segments(segments), ensure_ascii=False), mid))

    async def seen(self, bot_appid: str, qq_msg_id: str, ts: int) -> bool:
        """这条入站消息是否已落库. ts 为事件时间戳(与入库时同一口径)."""
        row = await self.db.fetchone(
            "SELECT mid FROM messages INDEXED BY idx_msg_ts"
            " WHERE ts BETWEEN ? AND ? AND bot_appid=? AND qq_msg_id=? AND direction='in'"
            " LIMIT 1",
            (ts - SEEN_TS_SLACK, ts + SEEN_TS_SLACK, bot_appid, qq_msg_id),
        )
        return row is not None

    async def get_by_mid(self, mid: int) -> dict | None:
        row = await self.db.fetchone("SELECT * FROM messages WHERE mid=?", (mid,))
        if row is None:
            return None
        record = dict(row)
        record["content"] = json.loads(record["content"])
        record["sender"] = json.loads(record["sender"])
        return record

    async def recent_for_chat(
        self, bot_appid: str, chat_type: str, peer_openid: str, limit: int = 20,
        before_mid: int | None = None,
    ) -> list[dict]:
        sql = (
            "SELECT * FROM messages WHERE bot_appid=? AND chat_type=? AND peer_openid=?"
        )
        args: list = [bot_appid, chat_type, peer_openid]
        if before_mid:
            sql += " AND mid < ?"
            args.append(before_mid)
        sql += " ORDER BY ts DESC LIMIT ?"
        args.append(limit)
        rows = await self.db.fetchall(sql, args)
        out = []
        for row in rows:
            record = dict(row)
            record["content"] = json.loads(record["content"])
            record["sender"] = json.loads(record["sender"])
            out.append(record)
        return list(reversed(out))

    # ---------------- 被动回复选取 ----------------

    async def record_event_credential(
        self, bot_appid: str, chat_type: str, peer_openid: str,
        event_id: str, event_type: str = "", ts: int | None = None,
    ) -> None:
        """记下通知事件的 event_id 作被动凭据(如入群欢迎, 不占主动配额)."""
        if not event_id or f"{chat_type}:{event_type}" in self._event_no_reply:
            return
        ts = ts or int(time.time())
        window = GROUP_EVENT_WINDOW if chat_type == "group" else C2C_PASSIVE_WINDOW
        budget = GROUP_PASSIVE_BUDGET if chat_type == "group" else C2C_PASSIVE_BUDGET
        await self.db.execute(
            "INSERT INTO passive_events (bot_appid, chat_type, peer_openid,"
            " event_id, event_type, ts, expire, budget, seq_used)"
            " VALUES (?,?,?,?,?,?,?,?,0)",
            (bot_appid, chat_type, peer_openid, event_id, event_type,
             ts, ts + window, budget),
        )

    async def _save_event_types(self) -> None:
        await self.db.kv_set(EVENT_TYPES_KV, json.dumps(
            {"ok": sorted(self._event_ok), "no_reply": sorted(self._event_no_reply)},
            ensure_ascii=False))

    async def note_event_reply_ok(self, bot_appid: str, event_id: str) -> None:
        """事件凭据回复成功: 记下这类事件能回复, 以后单个被拒也不整类作废."""
        row = await self.db.fetchone(
            "SELECT chat_type, event_type FROM passive_events"
            " WHERE bot_appid=? AND event_id=? LIMIT 1", (bot_appid, event_id))
        if row is None or not row["event_type"]:
            return
        key = f"{row['chat_type']}:{row['event_type']}"
        if key in self._event_ok:
            return
        self._event_ok.add(key)
        self._event_no_reply.discard(key)
        await self._save_event_types()
        logger.info("事件凭据 %s 回复成功, 记为能回复", key)

    async def revoke_reply_slot(self, bot_appid: str, slot: tuple,
                                chat: tuple[str, str] | None = None,
                                no_reply: bool = False) -> tuple[int, str, bool]:
        """平台拒了这个被动凭据(过期/无效/该事件不能回复): 作废, 之后不再选它.

        返回 (凭据的时间戳, 事件名, 是否刚认定整类不能回复); 消息凭据事件名为空, 找不到时时间戳为 0.
        chat=(chat_type, peer_openid): 平台是按超时拒的, 该会话里更早的消息凭据必然也超时,
        一并作废, 免得一条条试到头.
        no_reply: 平台说该事件不支持回复(40034027). 文档没写能回复、也没回成过的事件类,
        同类凭据(所有 bot)一并作废, 以后不再记; 文档写了的或回成过的只作废这一个.
        """
        credential, _, kind = slot
        if kind == "event":
            learned = False
            async with self._lock:
                row = await self.db.fetchone(
                    "SELECT chat_type, event_type, ts FROM passive_events"
                    " WHERE bot_appid=? AND event_id=? LIMIT 1", (bot_appid, credential))
                await self.db.execute(
                    "UPDATE passive_events SET expire=0 WHERE bot_appid=? AND event_id=?",
                    (bot_appid, credential))
                if row is None:
                    return 0, "", False
                event_type, chat_type = row["event_type"], row["chat_type"]
                key = f"{chat_type}:{event_type}"
                if (no_reply and event_type and key not in self._event_ok
                        and event_type not in EVENT_REPLY_DOCUMENTED.get(chat_type, ())):
                    await self.db.execute(
                        "UPDATE passive_events SET expire=0"
                        " WHERE chat_type=? AND event_type=? AND expire > 0",
                        (chat_type, event_type))
                    if key not in self._event_no_reply:
                        self._event_no_reply.add(key)
                        learned = True
                        await self._save_event_types()
            return row["ts"], event_type, learned
        # 凭据只会取自窗口内的入站消息(passive_expire = ts + 窗口), 按时间窗定位
        since = int(time.time()) - max(GROUP_PASSIVE_WINDOW, C2C_PASSIVE_WINDOW) - SEEN_TS_SLACK
        async with self._lock:
            row = await self.db.fetchone(
                "SELECT ts FROM messages INDEXED BY idx_msg_ts"
                " WHERE ts >= ? AND bot_appid=? AND qq_msg_id=? AND direction='in' LIMIT 1",
                (since, bot_appid, credential))
            await self.db.execute(
                "UPDATE messages INDEXED BY idx_msg_ts SET passive_expire=0"
                " WHERE ts >= ? AND bot_appid=? AND qq_msg_id=? AND direction='in'",
                (since, bot_appid, credential))
            if row is not None and chat is not None:
                await self.db.execute(
                    "UPDATE messages SET passive_expire=0"
                    " WHERE bot_appid=? AND chat_type=? AND peer_openid=?"
                    " AND ts BETWEEN ? AND ? AND direction='in' AND passive_expire > 0",
                    (bot_appid, chat[0], chat[1], since, row["ts"]))
        return (row["ts"] if row is not None else 0), "", False

    async def acquire_reply_slot(
        self,
        bot_appid: str,
        chat_type: str,
        peer_openid: str,
        prefer_mid: int | None = None,
        borrow_user: int = 0,
    ) -> tuple[str, int, str] | None:
        """原子占用一个被动回复名额, 返回 (id, msg_seq, 'msg'|'event'|'group_msg'), 无可用则 None.

        消息与事件凭据取较新者; 指定 prefer_mid 时消息凭据优先.
        borrow_user: 私聊对象的虚拟号. 私聊自己没有凭据时借他在群里发的消息('group_msg'):
        群消息的 msg_id 可以拿来私聊回复它的发送者, 次数与群内回复共用, 所以记在同一行上.
        """
        async with self._lock:
            now = int(time.time())
            row = None
            if prefer_mid is not None:
                row = await self.db.fetchone(
                    "SELECT mid, qq_msg_id, seq_used, passive_budget, ts FROM messages"
                    " WHERE mid=? AND direction='in' AND passive_expire > ?"
                    " AND seq_used < passive_budget"
                    " AND bot_appid=? AND chat_type=? AND peer_openid=?",
                    (prefer_mid, now, bot_appid, chat_type, peer_openid),
                )
            if row is None:
                row = await self.db.fetchone(
                    "SELECT mid, qq_msg_id, seq_used, passive_budget, ts FROM messages"
                    " WHERE bot_appid=? AND chat_type=? AND peer_openid=?"
                    " AND direction='in' AND passive_expire > ?"
                    " AND seq_used < passive_budget"
                    " ORDER BY ts DESC LIMIT 1",
                    (bot_appid, chat_type, peer_openid, now),
                )
            # 事件凭据
            event_row = await self.db.fetchone(
                "SELECT id, event_id, seq_used, budget, ts FROM passive_events"
                " WHERE bot_appid=? AND chat_type=? AND peer_openid=?"
                " AND expire > ? AND seq_used < budget"
                " ORDER BY ts DESC LIMIT 1",
                (bot_appid, chat_type, peer_openid, now),
            )
            # 显式指定了要回哪条消息时, 消息凭据优先; 否则取时间更近的
            use_event = event_row is not None and (
                row is None or (prefer_mid is None
                                and event_row["ts"] >= row["ts"])
            )
            if use_event:
                seq = event_row["seq_used"] + 1
                await self.db.execute(
                    "UPDATE passive_events SET seq_used=? WHERE id=?",
                    (seq, event_row["id"]),
                )
                return event_row["event_id"], seq, "event"
            kind = "msg"
            if row is None and chat_type == "private" and borrow_user:
                row = await self.db.fetchone(
                    "SELECT mid, qq_msg_id, seq_used, passive_budget, ts FROM messages"
                    " INDEXED BY idx_msg_ts"
                    " WHERE ts > ? AND bot_appid=? AND chat_type='group' AND user_virtual=?"
                    " AND direction='in' AND qq_msg_id!='' AND passive_expire > ?"
                    " AND seq_used < passive_budget"
                    " ORDER BY ts DESC LIMIT 1",
                    (now - GROUP_PASSIVE_WINDOW, bot_appid, borrow_user, now),
                )
                kind = "group_msg"
            if row is None:
                return None
            seq = row["seq_used"] + 1
            await self.db.execute(
                "UPDATE messages SET seq_used=? WHERE mid=?", (seq, row["mid"])
            )
            return row["qq_msg_id"], seq, kind
