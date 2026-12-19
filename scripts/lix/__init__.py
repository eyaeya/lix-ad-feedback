"""lix：查理想汽车 AD 智驾反馈记录的命令行工具。仅用标准库，支持 Python 3.9 及以上。"""

import sys

if sys.version_info < (3, 9):
    # 这一句要能在旧版本的解释器上跑出人话的提示，所以只用人人都有的写法。
    raise SystemExit("lix 需要 Python 3.9 或更新的版本；当前是 Python %d.%d.%d。" % sys.version_info[:3])
