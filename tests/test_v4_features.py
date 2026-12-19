"""4.0.0 新功能测试：3D 两层、人机、聊天/禁言/公告、回放上传校验。"""
from __future__ import annotations

import json
import unittest

from server.net.http_api import validate_replay_upload
from tests.fixtures import FakeConn, make_service


class V4Base(unittest.TestCase):
    """公共：一个房主 + 一个客人，可开局。"""

    def setUp(self):
        """建立服务与连接。"""
        self.svc = make_service()
        self.a = FakeConn(1, '房主甲', ip='10.0.0.1')
        self.b = FakeConn(2, '玩家乙', ip='10.0.0.2')
        self.spec = FakeConn(3, '看客丙', ip='10.0.0.3')
        for c in (self.a, self.b, self.spec):
            self.svc.add_conn(c)

    def _send(self, conn, obj):
        """发送一条协议消息。"""
        self.svc.handle(conn, json.dumps(obj, ensure_ascii=False))

    def _start(self, **extra):
        """开房、加入、准备并开局，返回房间码。"""
        body = {'t': 'create', 'name': '房主甲', 'maxPlayers': 2,
                'map': 'classic', 'diff': 'normal', 'isPublic': True}
        body.update(extra)
        self._send(self.a, body)
        code = self.a.last('room')['room']['code']
        if not extra.get('bots'):
            self._send(self.b, {'t': 'join', 'code': code, 'name': '玩家乙'})
        self._send(self.a, {'t': 'ready', 'ready': True})
        if not extra.get('bots'):
            self._send(self.b, {'t': 'ready', 'ready': True})
        self._send(self.a, {'t': 'start'})
        return code

    def _snake(self, game, pid):
        """按连接 id 取蛇。"""
        return next(s for s in game.snakes if s['pid'] == pid)


class TestLayers(V4Base):
    """3D 两层的规则与快照。"""

    def test_unique_map_size(self):
        """开局固定 42×28，3D 时两层。"""
        self._start(dims='3d')
        start = self.a.last('start')
        self.assertEqual((start['cols'], start['rows']), (42, 28))
        self.assertEqual(start['dims'], '3d')
        self.assertEqual(start['layers'], 2)
        g = self.a.room.game
        self.assertEqual((g.cols, g.rows, g.layers), (42, 28, 2))
        self.assertEqual(g.snapshot()['dims'], '3d')

    def test_layer_isolation(self):
        """同 x/y 但不同层不算占用，也不互相阻挡。"""
        self._start(dims='3d')
        g = self.a.room.game
        head = self._snake(g, self.a.id)['body'][0]
        self.assertFalse(g.occupied(head['x'], head['y'], 1))

    def test_layer_switch_keeps_planar_heading(self):
        """升层只改 z，不改 x/y 与平面朝向。"""
        self._start(dims='3d')
        g = self.a.room.game
        g.phase = 'playing'
        s = self._snake(g, self.a.id)
        s['queue'].clear()
        x0, y0 = s['x'], s['y']
        self._send(self.a, {'t': 'dir', 'z': 1})
        g.step()
        self.assertEqual((s['x'], s['y']), (x0, y0))
        self.assertEqual(s['z'], 1)
        self.assertEqual(s['body'][0]['z'], 1)
        self.assertTrue(s['alive'])
        self._send(self.a, {'t': 'dir', 'z': -1})
        g.step()
        self.assertEqual(s['z'], 0)

    def test_2d_room_has_one_layer(self):
        """2D 房间 layers 为 1，升降指令被忽略。"""
        self._start(dims='2d')
        g = self.a.room.game
        self.assertEqual(g.layers, 1)
        g.phase = 'playing'
        s = self._snake(g, self.a.id)
        z0 = s['z']
        self._send(self.a, {'t': 'dir', 'z': 1})
        g.step()
        self.assertEqual(s['z'], z0)


class TestBots(V4Base):
    """人机补位与独立榜单。"""

    def test_room_bot_seat_and_start(self):
        """房主加 1 个人机即可开局，人机恒为已准备。"""
        code = self._start(bots=1)
        room = self.svc.rooms[code]
        self.assertEqual(len(room.players), 2)
        self.assertEqual(len(room.bots), 1)
        self.assertTrue(room.bots[0]['isBot'])
        self.assertTrue(room.bots[0]['ready'] or room.state == 'playing')
        start = self.a.last('start')
        self.assertEqual(len(start['players']), 2)
        self.assertTrue(start['players'][1]['isBot'])

    def test_bot_moves_during_tick(self):
        """服务端 tick 会驱动人机移动。"""
        self._start(bots=1)
        g = self.a.room.game
        g.phase = 'playing'
        bid = self.a.room.bots[0]['id']
        before = dict(self._snake(g, bid)['body'][0])
        for _ in range(30):
            self.svc.tick(20)
        after = self._snake(g, bid)['body'][0]
        self.assertNotEqual((before['x'], before['y'], before.get('z', 0)),
                            (after['x'], after['y'], after.get('z', 0)))

    def test_bot_result_goes_to_bot_board(self):
        """有人机的对局成绩进人机榜，人机不占榜单记录。"""
        self._start(bots=1)
        g = self.a.room.game
        g.phase = 'over'
        self.svc.publish_online_result(self.a.room, g)
        rows = self.svc.online_board.top(30)
        self.assertTrue(rows)
        self.assertTrue(all(r.get('mode') == 'bot' for r in rows))
        self.assertEqual(len(rows), 1)


class TestChatAndAdmin(V4Base):
    """聊天、禁言、撤回与公告。"""

    def test_chat_broadcast_and_delete(self):
        """房间内聊天会广播，管理员删除后实时撤回。"""
        self._start()
        self._send(self.a, {'t': 'chat', 'text': '大家好'})
        msg = self.b.last('chat')
        self.assertIsNotNone(msg)
        self.assertEqual(msg['msg']['text'], '大家好')
        mid = msg['msg']['id']
        r = self.svc.admin_delete_chat(mid)
        self.assertTrue(r['ok'])
        self.assertEqual(self.b.last('chatDel')['id'], mid)
        self.assertFalse(self.svc.chat.admin_list(10))

    def test_ban_and_unban(self):
        """禁言后不能发言，解除后恢复。"""
        self._start()
        r = self.svc.admin_ban('10.0.0.2', 2, '测试')
        self.assertTrue(r['ok'])
        self.assertIsNotNone(self.b.last('chatBan'))
        self._send(self.b, {'t': 'chat', 'text': '还能发吗'})
        self.assertIn('禁言', self.b.last('chatErr')['msg'])
        self.assertTrue(self.svc.admin_unban('10.0.0.2')['ok'])
        self.assertIsNotNone(self.b.last('chatUnban'))

    def test_announce_broadcast(self):
        """公告立即广播给所有在线连接，并可清除。"""
        r = self.svc.set_announce('今晚八点维护', 0)
        self.assertTrue(r['ok'])
        for c in (self.a, self.b, self.spec):
            self.assertEqual(c.last('announce')['ann']['text'], '今晚八点维护')
        self.svc.set_announce('', 0)
        self.assertEqual(self.a.last('announce')['ann'].get('text', ''), '')


class TestReplayUpload(unittest.TestCase):
    """客户端回放上传的校验。"""

    def _payload(self, **rec):
        base = {'mode': 'duel', 'dims': '2d', 'players': ['甲', '乙'],
                'scores': [12, 8], 'cols': 42, 'rows': 28, 'cellCode': 2,
                'obstacles': [[3, 3]]}
        base.update(rec)
        return {'rec': base, 'frames': [{
            'b': ['01', '02'], 'f': '030', 'o': 1, 's': [12, 8],
            'd': [0, 0], 'z': [0, 0], 'pt': '',
        }]}

    def test_valid_upload_normalized(self):
        """合法回放通过校验并固定为唯一地图尺寸。"""
        rec, err = validate_replay_upload(self._payload(cols=20, rows=20))
        self.assertEqual(err, '')
        self.assertEqual((rec['rec']['cols'], rec['rec']['rows']), (42, 28))
        self.assertTrue(rec['rec']['uploaded'])

    def test_3d_cell_code(self):
        """3D 回放使用 3 位坐标编码。"""
        p = self._payload(dims='3d', cellCode=3)
        p['frames'][0]['b'] = ['010', '020']
        rec, err = validate_replay_upload(p)
        self.assertEqual(err, '')
        self.assertEqual(rec['rec']['cellCode'], 3)

    def test_reject_broken_frames(self):
        """坐标编码损坏或空帧被拒绝。"""
        bad = self._payload()
        bad['frames'][0]['b'] = ['zz$$']
        self.assertFalse(validate_replay_upload(bad)[0])
        self.assertFalse(validate_replay_upload({'rec': {}, 'frames': []})[0])


if __name__ == '__main__':
    unittest.main()
