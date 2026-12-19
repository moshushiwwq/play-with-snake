"""聊天、禁言与公告存储（管理端可删消息、按 IP 禁言 N 天、下发公告）。

数据文件都在服务的 data 目录下：
    chat.json     最近聊天记录（最多保留 MAX_KEEP 条，含来源 IP 供管理端排查）
    bans.json     IP 禁言表 {ip: {until, days, ts, by, reason}}
    announce.json 公告 {text, until, ts}
"""
from __future__ import annotations

import os
import time

from server.store.jsonstore import load_json, save_json

MAX_KEEP = 600
MAX_TEXT = 120


def _now() -> float:
    return time.time()


def _fmt_ts(ts: float) -> str:
    try:
        return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ts))
    except Exception:
        return ''


class ChatStore:
    """聊天与社区治理数据。"""

    def __init__(self, data_dir: str):
        """初始化并加载三份数据文件。

        Args:
            data_dir: 数据目录。
        """
        self.chat_path = os.path.join(data_dir, 'chat.json')
        self.ban_path = os.path.join(data_dir, 'bans.json')
        self.ann_path = os.path.join(data_dir, 'announce.json')
        raw = load_json(self.chat_path, [])
        self.messages: list[dict] = [m for m in raw if isinstance(m, dict) and m.get('id')] \
            if isinstance(raw, list) else []
        bans = load_json(self.ban_path, {})
        self.bans: dict[str, dict] = bans if isinstance(bans, dict) else {}
        ann = load_json(self.ann_path, {})
        self.announce: dict = ann if isinstance(ann, dict) else {}
        self._seq = int(max([m.get('seq') or 0 for m in self.messages] or [0]))

    # ------------------------------------------------------------------ 聊天
    def add(self, room: str, name: str, ip: str, text: str, role: str = 'player') -> dict | None:
        """记一条聊天并返回它（内容为空或过长时返回 None）。

        Args:
            room: 房间码。
            name: 昵称。
            ip: 来源 IP（只给管理端看）。
            text: 内容。
            role: player / spectator。
        """
        text = str(text or '').replace('\r', ' ').replace('\n', ' ').strip()
        text = ''.join(ch for ch in text if ch >= ' ' and ch != '\x7f')
        if not text:
            return None
        text = text[:MAX_TEXT]
        self._seq += 1
        ts = _now()
        msg = {
            'id': '%d-%d' % (int(ts * 1000), self._seq),
            'seq': self._seq, 'ts': ts, 'time': _fmt_ts(ts),
            'room': room, 'name': str(name or '玩家')[:12], 'ip': ip or '',
            'text': text, 'role': role,
        }
        self.messages.append(msg)
        if len(self.messages) > MAX_KEEP:
            self.messages = self.messages[-MAX_KEEP:]
        self.save_chat()
        return msg

    def history(self, room: str = '', limit: int = 40) -> list[dict]:
        """取最近消息（可按房间过滤），不含 IP。"""
        rows = [m for m in self.messages if (not room or m.get('room') == room)]
        return [self.public(m) for m in rows[-max(1, int(limit)):]]

    def admin_list(self, limit: int = 120, room: str = '') -> list[dict]:
        """管理端列表：保留 IP，按时间倒序。"""
        rows = [m for m in self.messages if (not room or m.get('room') == room)]
        return list(reversed(rows[-max(1, int(limit)):]))

    def delete(self, msg_id: str) -> dict | None:
        """删除一条消息，返回被删消息（不存在返回 None）。"""
        for i, m in enumerate(self.messages):
            if m.get('id') == msg_id:
                msg = self.messages.pop(i)
                self.save_chat()
                return msg
        return None

    def public(self, msg: dict) -> dict:
        """对外消息结构（去掉 IP）。"""
        return {
            'id': msg.get('id'), 'name': msg.get('name'), 'text': msg.get('text'),
            'time': msg.get('time'), 'ts': msg.get('ts'),
            'room': msg.get('room'), 'role': msg.get('role'),
        }

    def save_chat(self) -> bool:
        """落盘聊天记录。"""
        return save_json(self.chat_path, self.messages)

    # ------------------------------------------------------------------ 禁言
    def ban(self, ip: str, days: int = 1, by: str = '管理员', reason: str = '') -> dict:
        """按 IP 禁言 N 天（0 表示永久）。"""
        ip = str(ip or '').strip()
        if not ip:
            return {'ok': False, 'msg': 'IP 不能为空'}
        days = max(0, min(3650, int(days or 0)))
        now = _now()
        until = 0 if days == 0 else now + days * 86400
        self.bans[ip] = {'until': until, 'days': days, 'ts': now, 'by': by, 'reason': reason[:60]}
        save_json(self.ban_path, self.bans)
        return {'ok': True, 'ip': ip, 'days': days, 'until': until,
                'msg': ('已永久禁言 %s' % ip) if days == 0 else ('已禁言 %s %d 天' % (ip, days))}

    def unban(self, ip: str) -> bool:
        """解除禁言。"""
        if str(ip) in self.bans:
            self.bans.pop(str(ip), None)
            save_json(self.ban_path, self.bans)
            return True
        return False

    def is_banned(self, ip: str) -> tuple[bool, int]:
        """查询是否被禁言。

        Returns:
            (是否禁言中, 解禁时间戳：0 表示永久)。
        """
        b = self.bans.get(str(ip or ''))
        if not b:
            return False, 0
        until = int(b.get('until') or 0)
        if until and until <= _now():
            self.bans.pop(str(ip), None)
            save_json(self.ban_path, self.bans)
            return False, 0
        return True, until

    def ban_list(self) -> list[dict]:
        """禁言列表（附带剩余时间）。"""
        out = []
        now = _now()
        for ip, b in self.bans.items():
            until = int(b.get('until') or 0)
            if until and until <= now:
                continue
            out.append({
                'ip': ip, 'days': b.get('days'), 'until': until,
                'time': b.get('ts'), 'by': b.get('by'), 'reason': b.get('reason', ''),
                'left': '' if not until else _fmt_ts(until),
            })
        out.sort(key=lambda r: r['time'] or 0, reverse=True)
        return out

    # ------------------------------------------------------------------ 公告
    def set_announce(self, text: str, days: float = 0) -> dict:
        """设置公告（text 为空表示清除）。"""
        text = str(text or '').strip()[:300]
        if not text:
            self.announce = {}
        else:
            now = _now()
            self.announce = {'text': text, 'ts': now, 'until': 0 if not days else int(now + float(days) * 86400)}
        save_json(self.ann_path, self.announce)
        return self.get_announce()

    def get_announce(self) -> dict:
        """取当前有效公告。"""
        a = self.announce or {}
        until = int(a.get('until') or 0)
        if a.get('text') and until and until <= _now():
            self.announce = {}
            save_json(self.ann_path, {})
            return {}
        if not a.get('text'):
            return {}
        return {'text': a.get('text'), 'until': until, 'ts': a.get('ts')}
