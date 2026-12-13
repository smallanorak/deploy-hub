"""慢构建 fixture：本地 e2e 验证日志流断线重连时用。

每行输出一条 tick 并停 1 秒，总共 14 秒，足够在发布进行中打断 SSE 再重连。
"""
import time

for i in range(14):
    print(f"tick {i}", flush=True)
    time.sleep(1)
print("build ok", flush=True)