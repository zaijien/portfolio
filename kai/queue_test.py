# -*- coding: utf-8 -*-
"""两队列测试: 正常队列A(播)->正常B(排队)->观众C(插队)-> 预期 C先播, 再B"""
import json
import time
import netease_player as np

def show(label, r):
    print(label, "=>", json.dumps(r, ensure_ascii=False))

# 1. 正常播放 A (立即播)
show("正常A", np.handle("点歌 平凡之路", priority=False))
time.sleep(3)
# 2. 正常播放 B (进正常队列)
show("正常B", np.handle("点歌 海阔天空", priority=False))
# 3. 观众点歌 C (插队)
show("观众C(插队)", np.handle("点歌 起风了", priority=True))
time.sleep(1)
# 4. 查队列: vip 应有 C, normal 应有 B
show("队列", np.handle("队列"))
time.sleep(1)
# 5. 下一首 -> 应该切到 C(观众优先)
show("下一首1", np.handle("下一首"))
time.sleep(3)
# 6. 下一首 -> 应该切到 B(正常队列)
show("下一首2", np.handle("下一首"))
time.sleep(2)
show("最终状态", np.handle("队列"))
np._PLAYER.close()
