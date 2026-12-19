"""游戏服务门面：持有房间/连接/存储，驱动 tick 与消息分发。

网络层（HTTP / WebSocket）只负责搬运数据，所有规则都在这里与 core 中完成。
"""
from __future__ import annotations

import itertools
import random
import threading
import time

from shared.constants import DIFFS, MAX_ROOMS, ROOM_CODE_CHARS
from server.core import world
from server.core.bot import BotBrain
from server.core.protocol import handle_message
from server.core.util import clean_name  # noqa: F401  （对外复用的工具函数）
from server.store.replays import new_replay_id


class GameService:
    """联机服务核心。

    Attributes:
        rooms: 房间码 -> Room。
        conns: 当前连接集合。
        snapshot_hz: 快照下发频率（Hz）。
    """

    def __init__(self, leaderboard, online_board, ip_notes, custom_maps,
                 snapshot_hz: int = 30, logger=None, replays=None, chat=None):
        """初始化服务。

        Args:
            leaderboard: 玩家统计存储。
            online_board: 联机排行榜存储。
            ip_notes: IP 备注存储。
            custom_maps: 自制地图存储。
            snapshot_hz: 快照频率。
            logger: 日志回调 fn(text, level='info')。
            replays: 回放存储（ReplayStore 或 None，None 时只入榜不存回放）。
            chat: 聊天/禁言/公告存储（ChatStore 或 None）。
        """
        self.leaderboard = leaderboard
        self.online_board = online_board
        self.ip_notes = ip_notes
        self.custom_maps = custom_maps
        self.replays = replays
        self.chat = chat
        self.snapshot_hz = max(5, min(60, int(snapshot_hz or 30)))
        self.rooms: dict[str, object] = {}
        self.conns: set = set()
        self.diffs = DIFFS
        self._ids = itertools.count(1)
        self._snap_acc = 0.0
        self._logger = logger
        self.on_change = None      # GUI 可挂回调，用于刷新表格
        # HTTP 线程与 Qt 主线程都会读写房间/排行数据，统一用可重入锁保护
        self.lock = threading.RLock()

    # ---------------------------------------------------------------- 工具
    def next_conn_id(self) -> int:
        """分配一个新的连接 id。"""
        return next(self._ids)

    def log(self, text: str, level: str = 'info') -> None:
        """写入一条日志。

        Args:
            text: 文本。
            level: info/ok/warn/error。
        """
        if self._logger:
            try:
                self._logger(text, level)
            except Exception:
                pass

    def _changed(self) -> None:
        """通知外层状态发生变化（房间/排行榜等）。"""
        if self.on_change:
            try:
                self.on_change()
            except Exception:
                pass

    def resolve_map(self, map_id: str) -> dict:
        """解析地图 id（经典或自制）。"""
        return world.resolve_map(map_id, self.custom_maps)

    def map_list(self) -> list[dict]:
        """可用地图清单（经典 + 自制）。"""
        return world.map_list(self.custom_maps)

    def new_code(self) -> str | None:
        """生成一个未占用的 4 位房间码。

        Returns:
            房间码或 None（多次尝试仍冲突时）。
        """
        for _ in range(300):
            code = ''.join(random.choice(ROOM_CODE_CHARS) for _ in range(4))
            if code not in self.rooms:
                return code
        return None

    # ---------------------------------------------------------------- 连接
    def add_conn(self, conn) -> None:
        """登记一个连接。

        Args:
            conn: 连接对象（需含 id/name/ip/room/role/closed/send）。
        """
        self.conns.add(conn)

    def remove_conn(self, conn) -> None:
        """连接断开时清理其房间关系并广播大厅。

        Args:
            conn: 连接对象。
        """
        room = getattr(conn, 'room', None)
        if room is not None:
            kind = room.remove_by_conn(conn)
            conn.room = None
            conn.role = None
            if kind == 'player':
                room.broadcast({'t': 'sys', 'msg': (conn.name or '玩家') + ' 离开了房间'})
                if room.host_id == conn.id and room.players:
                    room.host_id = room.players[0]['id']
                    room.broadcast({'t': 'sys', 'msg': room.players[0]['name'] + ' 成为新房主'})
            if not room.players and not room.spectators:
                self.rooms.pop(room.code, None)
                self.log('房间 %s 已解散（无人）' % room.code)
            else:
                room.send_room()
                room.try_auto_start()
        self.conns.discard(conn)
        self.broadcast_lobby()
        self._changed()

    def handle(self, conn, text: str) -> None:
        """处理一条客户端文本消息。

        Args:
            conn: 来源连接。
            text: JSON 文本。
        """
        with self.lock:
            handle_message(self, conn, text)
            self._changed()

    # ---------------------------------------------------------------- 大厅
    def public_rooms(self) -> list[dict]:
        """公开房间列表（等待中的排前面，人多优先）。"""
        out = [r.public_info() for r in self.rooms.values() if r.settings['isPublic']]
        out.sort(key=lambda a: (0 if a['state'] == 'waiting' else 1, -a['count']))
        return out

    def player_count(self) -> int:
        """房间内玩家总数。"""
        return sum(len(r.players) for r in self.rooms.values())

    def match_count(self) -> int:
        """正在进行的对局数。"""
        return sum(1 for r in self.rooms.values() if r.game is not None and r.game.phase == 'playing')

    def broadcast_all(self, obj: dict) -> None:
        """向所有连接广播。"""
        for c in list(self.conns):
            if not getattr(c, 'closed', False):
                c.send(obj)

    def broadcast_lobby(self) -> None:
        """向不在房间内的连接广播大厅概览。"""
        msg = {
            't': 'lobby', 'rooms': self.public_rooms(), 'online': len(self.conns),
            'playing': self.player_count(), 'matches': self.match_count(),
        }
        for c in list(self.conns):
            if not getattr(c, 'closed', False) and getattr(c, 'room', None) is None:
                c.send(msg)

    # ---------------------------------------------------------------- 联机入榜
    def publish_online_result(self, room, game) -> None:
        """把一局联机对战的结果自动写入联机排行榜，并保存回放。

        规则：
        - 每位玩家各占一条记录，展示名称固定为该玩家的 IP；
        - 同一 IP 同分数的记录只保留更早的那一条（新的直接丢弃）；
        - 同一局的所有记录共享一条回放，联机榜可直接点开观看。

        Args:
            room: 结束对局的房间。
            game: 已结束的对局（提供分数、长度与回放帧）。
        """
        payload = game.replay_payload()
        rec = payload['rec']
        if room.bots:
            # 有人机的对局单独进「人机」榜，不与纯真人对局混排（回放里同样标记）
            rec['mode'] = 'bot'
        rid = ''
        if self.replays is not None:
            try:
                rid = new_replay_id()
                if not self.replays.save(rid, payload):
                    rid = ''
            except Exception as e:
                rid = ''
                self.log('回放保存失败：%s' % e, 'warn')

        for i, p in enumerate(room.players):
            if p.get('isBot'):
                continue
            try:
                score = int(rec['scores'][i] if i < len(rec['scores']) else 0)
                length = int(rec['lens'][i] if i < len(rec['lens']) else 0)
            except Exception:
                score, length = 0, 0
            ip = getattr(p.get('conn'), 'ip', '') or ''
            r = self.online_board.submit_auto({
                'mode': rec['mode'], 'diff': rec['diff'], 'mapId': rec['mapId'],
                'mapName': rec['mapName'], 'players': rec['players'],
                'scores': rec['scores'], 'lens': rec['lens'],
                'duration': rec['duration'], 'date': rec['date'],
            }, ip, score, length, rid)
            if r.get('ok') and not r.get('dup'):
                self.log('联机成绩自动入榜：%s %d 分（房间 %s）' % (ip or '未知IP', score, room.code))
        try:
            self.broadcast_all({'t': 'ob', 'top': self.online_board.top(30)})
        except Exception:
            pass
        self._changed()

    # ---------------------------------------------------------------- 人机
    def _step_bots(self, room) -> None:
        """在每个逻辑帧前替人机做一次决策（只调 Game.input，不碰规则）。"""
        g = room.game
        if g is None or g.phase != 'playing':
            return
        for p in room.bots:
            brain = room.bot_brains.get(p['id'])
            if brain is None:
                brain = BotBrain(p['id'], p.get('difficulty') or room.settings['diff'])
                room.bot_brains[p['id']] = brain
            try:
                dx, dy, dz = brain.decide(g)
            except Exception:
                continue
            if dx or dy or dz:
                g.input(p['id'], dx, dy, dz)

    # ---------------------------------------------------------------- 聊天
    def chat_enabled(self) -> bool:
        """聊天功能是否可用（未挂载存储时关闭）。"""
        return self.chat is not None

    def chat_ban_state(self, ip: str) -> tuple[bool, int]:
        """查询某 IP 的禁言状态。"""
        if self.chat is None:
            return False, 0
        return self.chat.is_banned(ip)

    def send_chat(self, conn, text: str) -> None:
        """处理一条聊天消息：限速、禁言校验、入档并广播到所在房间。

        Args:
            conn: 发送者连接。
            text: 消息内容。
        """
        room = getattr(conn, 'room', None)
        if self.chat is None or room is None:
            return
        ip = getattr(conn, 'ip', '') or ''
        banned, until = self.chat.is_banned(ip)
        if banned:
            when = '永久' if not until else time.strftime('%Y-%m-%d %H:%M', time.localtime(until))
            conn.send({'t': 'chatErr', 'msg': '你已被禁言（%s 解禁），无法发送消息' % when})
            return
        now = time.time()
        if now - getattr(conn, 'last_chat', 0) < 1.2:
            conn.send({'t': 'chatErr', 'msg': '发得太快了，稍等一秒'})
            return
        conn.last_chat = now
        role = 'spectator' if getattr(conn, 'role', '') == 'spectator' else 'player'
        msg = self.chat.add(room.code, getattr(conn, 'name', '') or '玩家', ip, text, role)
        if msg is None:
            return
        room.broadcast({'t': 'chat', 'msg': self.chat.public(msg)})

    def admin_delete_chat(self, msg_id: str) -> dict:
        """管理员删除一条聊天，并从对应房间实时撤回。"""
        if self.chat is None:
            return {'ok': False, 'msg': '聊天功能未启用'}
        msg = self.chat.delete(msg_id)
        if not msg:
            return {'ok': False, 'msg': '消息不存在或已被删除'}
        room = self.rooms.get(msg.get('room') or '')
        if room is not None:
            room.broadcast({'t': 'chatDel', 'id': msg_id, 'by': '管理员'})
        self.log('管理员删除聊天：%s %s' % (msg.get('name'), msg.get('text', '')[:30]))
        return {'ok': True, 'msg': msg}

    def admin_ban(self, ip: str, days: int, reason: str = '') -> dict:
        """管理员按 IP 禁言（days=0 为永久），并即时通知在线连接。"""
        if self.chat is None:
            return {'ok': False, 'msg': '聊天功能未启用'}
        r = self.chat.ban(ip, days, reason=reason)
        if r.get('ok'):
            for c in list(self.conns):
                if (getattr(c, 'ip', '') or '') == r['ip']:
                    c.send({'t': 'chatBan', 'days': days, 'until': r.get('until', 0)})
            self.log('管理员禁言：%s（%s）' % (r['ip'], r['msg']))
        r['bans'] = self.chat.ban_list()
        return r

    def admin_unban(self, ip: str) -> dict:
        """管理员解除禁言。"""
        if self.chat is None:
            return {'ok': False, 'msg': '聊天功能未启用'}
        ok = self.chat.unban(ip)
        if ok:
            for c in list(self.conns):
                if (getattr(c, 'ip', '') or '') == ip:
                    c.send({'t': 'chatUnban'})
            self.log('管理员解除禁言：%s' % ip)
        return {'ok': ok, 'msg': '已解除' if ok else '该 IP 不在禁言列表', 'bans': self.chat.ban_list()}

    def set_announce(self, text: str, days: float = 0) -> dict:
        """设置/清除公告并全网广播。"""
        if self.chat is None:
            return {'ok': False, 'msg': '聊天功能未启用'}
        ann = self.chat.set_announce(text, days)
        self.broadcast_all({'t': 'announce', 'ann': ann})
        self.log('管理员更新公告：%s' % (ann.get('text') or '（已清除）'))
        return {'ok': True, 'ann': ann}

    # ---------------------------------------------------------------- 驱动
    def tick(self, dt_ms: float) -> None:
        """推进所有房间并把快照按设定频率下发。

        Args:
            dt_ms: 距上一 tick 的毫秒数。
        """
        with self.lock:
            self._tick_locked(dt_ms)

    def _tick_locked(self, dt_ms: float) -> None:
        """tick 的实际实现（调用方需持有 self.lock）。"""
        now = time.time()
        for room in list(self.rooms.values()):
            if room.game is not None:
                step_ms = 1000.0 / max(1, room.game.diff['speed'])
                room.tick_acc += dt_ms
                guard = 0
                while room.tick_acc >= step_ms and guard < 10:
                    room.tick_acc -= step_ms
                    self._step_bots(room)
                    room.game.step()
                    guard += 1
                    if room.game.phase == 'over':
                        room.state = 'over'
                        break
            # 全员准备自动开局
            if room.auto_start_at and now >= room.auto_start_at:
                room.auto_start_at = 0.0
                humans = room.humans
                if room.state == 'waiting' and len(room.players) >= 2 and \
                        humans and all(p['ready'] for p in humans):
                    room.start_game('全员准备')

        # 快照
        self._snap_acc += dt_ms
        snap_ms = 1000.0 / self.snapshot_hz
        if self._snap_acc >= snap_ms:
            self._snap_acc = 0.0
            for room in self.rooms.values():
                g = room.game
                if g is None:
                    continue
                events = g.events[:40]
                if events:
                    del g.events[:40]
                room.broadcast({'t': 'state', 's': g.snapshot(), 'events': events})

    # ---------------------------------------------------------------- 查询
    def discover_info(self, version: str, port: int, ws_port: int) -> dict:
        """构造内网发现响应（客户端搜索功能识别用）。

        Args:
            version: 服务端版本。
            port: HTTP 端口。
            ws_port: WebSocket 端口。

        Returns:
            发现信息字典。
        """
        import socket
        try:
            host = socket.gethostname()
        except Exception:
            host = ''
        return {
            'ok': True, 'app': 'snake-lan-server', 'name': '贪吃蛇大冒险', 'version': version,
            'port': port, 'wsPort': ws_port,
            'rooms': len(self.rooms), 'players': self.player_count(),
            'online': len(self.conns), 'host': host,
        }

    def max_rooms(self) -> int:
        """房间上限常量。"""
        return MAX_ROOMS
