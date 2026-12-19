"""人机（Bot）决策：BFS 找最近食物 + 安全落点评估。

人机只调用 Game.input()，不直接修改对局状态，因此与服务端权威判定完全同源：
它也会撞墙、撞身体、被淘汰，只是不会主动送死。
"""
from __future__ import annotations

import random
from collections import deque

_DIRS = ((1, 0), (-1, 0), (0, 1), (0, -1))


class BotBrain:
    """一个人机的思考器（每局每人机一个实例）。"""

    def __init__(self, pid: int, difficulty: str = 'normal'):
        """初始化。

        Args:
            pid: 人机在 Game 中的 pid（房间内为负 id）。
            difficulty: easy / normal / hard / insane，影响失误率。
        """
        self.pid = pid
        self.difficulty = difficulty
        # 失误率：越高越容易放弃最优解
        self.slip = {'easy': 0.30, 'normal': 0.14, 'hard': 0.06, 'insane': 0.02}.get(difficulty, 0.14)

    def decide(self, game) -> tuple[int, int, int]:
        """给出一帧输入。

        Args:
            game: 当前 Game。

        Returns:
            (dx, dy, dz)。
        """
        s = next((v for v in game.snakes if v['pid'] == self.pid), None)
        if s is None or not s['alive']:
            return (0, 0, 0)
        z = int(s['z'])
        dirs = [d for d in _DIRS if not (d[0] == -s['dir']['x'] and d[1] == -s['dir']['y'])]
        safe = [(dx, dy) for (dx, dy) in dirs if self._safe(game, s, s['x'] + dx, s['y'] + dy, z)]
        if not safe:
            if game.layers > 1:
                nz = z - 1 if z > 0 else z + 1
                if 0 <= nz < game.layers:
                    return (0, 0, 1 if nz > z else -1)
            return (0, 0, 0)

        food = self._target_food(game, s, z)
        if food is None and game.layers > 1:
            # 本层没吃的：换层找食物（换层动作本身不位移，很安全）
            for nz in range(game.layers):
                if nz != z and self._target_food(game, s, nz) is not None:
                    return (0, 0, 1 if nz > z else -1)

        best = None
        best_score = -1e9
        for (dx, dy) in safe:
            nx, ny = s['x'] + dx, s['y'] + dy
            score = 0.0
            if food is not None:
                score -= abs(nx - food['x']) + abs(ny - food['y'])
            score += 0.6 * self._free_space(game, s, nx, ny, z)
            if random.random() < self.slip:
                score += random.random() * 6
            if best is None or score > best_score:
                best = (dx, dy)
                best_score = score
        if best is None:
            return (0, 0, 0)
        return (best[0], best[1], 0)

    # ------------------------------------------------------------------ 工具
    def _target_food(self, game, s: dict, z: int) -> dict | None:
        """本层最近的食物（不再做全图 BFS，按曼哈顿距离取最近，足够自然）。"""
        best = None
        best_d = 1e9
        for f in game.foods:
            if int(f.get('z') or 0) != z:
                continue
            d = abs(f['x'] - s['x']) + abs(f['y'] - s['y'])
            if d < best_d:
                best_d = d
                best = f
        return best

    def _blocked(self, game, snake, x: int, y: int, z: int) -> bool:
        """单元格是否被墙/蛇身占用（不含自己尾巴，尾巴本帧会移开）。"""
        if x < 0 or y < 0 or x >= game.cols or y >= game.rows:
            return True
        if z == 0 and any(o['x'] == x and o['y'] == y for o in game.obstacles):
            return True
        for other in game.snakes:
            body = other['body']
            if not body:
                continue
            cells = body[:-1] if len(body) > 1 else body
            for b in cells:
                if b['x'] == x and b['y'] == y and int(b.get('z') or 0) == z:
                    return True
        return False

    def _safe(self, game, snake, x: int, y: int, z: int) -> bool:
        """落点是否安全（还要避免与别的蛇头对撞）。"""
        if self._blocked(game, snake, x, y, z):
            return False
        for other in game.snakes:
            if other is snake or not other['alive']:
                continue
            # 对手也可能走到这里：两格外正对时避开
            if other['x'] == x and other['y'] == y and int(other.get('z') or 0) == z:
                return False
            if (abs(other['x'] - x) + abs(other['y'] - y) == 1
                    and int(other.get('z') or 0) == z and other['dir']):
                tx, ty = other['x'] + other['dir']['x'], other['y'] + other['dir']['y']
                if tx == x and ty == y:
                    return False
        return True

    def _free_space(self, game, snake, x: int, y: int, z: int, limit: int = 40) -> int:
        """从落点出发的连通空地数（BFS，最多数 limit 格），越大越不容易被围死。"""
        seen = {(x, y)}
        q = deque([(x, y)])
        n = 0
        while q and n < limit:
            cx, cy = q.popleft()
            n += 1
            for dx, dy in _DIRS:
                nx, ny = cx + dx, cy + dy
                if (nx, ny) in seen:
                    continue
                if self._blocked(game, snake, nx, ny, z):
                    continue
                seen.add((nx, ny))
                q.append((nx, ny))
        return n
