#!/usr/bin/env python3
"""lix 的启动脚本：python3 scripts/lix.py <命令>。

真正的代码在同名的 lix 包里；这里只负责把 scripts/ 加进导入路径。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lix.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
