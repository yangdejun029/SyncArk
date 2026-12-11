#!/usr/bin/env python3
"""把 app/volumes.py 内联进 agent/syncark-agent.py，产出一个「单文件」代理。

产出：dist/syncark-agent.py —— 一个文件、只用标准库、复制过去 chmod +x 就能跑，
不需要 volumes.py 陪跑，也不需要在某个特定目录下。

    python3 scripts/build-agent.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_VOL = ROOT / "app" / "volumes.py"
SRC_AGENT = ROOT / "agent" / "syncark-agent.py"
OUT = ROOT / "dist" / "syncark-agent.py"

BANNER = '''#!/usr/bin/env python3
"""同舟 SyncArk · 主机代理（单文件版）

这个文件是 scripts/build-agent.py 生成的，别手改。改逻辑请改 app/volumes.py 或
agent/syncark-agent.py，然后重新生成。

它做的事：

1. 每几秒看一眼插了什么盘，认得出卷标、容量、文件系统
2. 有变化就报给容器里的同舟（HTTP + token），容器负责真正的搬运
3. 什么都不变的时候也报一次心跳，让控制台知道它还活着

用法（复制到任何地方都能跑，只要那台机器有 python3）：

    chmod +x syncark-agent.py

    # 先看一眼现在认到什么盘
    ./syncark-agent.py --once --pretty

    # 测能不能连上控制台
    SYNCARK_URL=http://192.168.1.10:18089 SYNCARK_TOKEN=<token> ./syncark-agent.py --check

    # 正式跑
    SYNCARK_URL=http://192.168.1.10:18089 SYNCARK_TOKEN=<token> ./syncark-agent.py

也可以把参数写进同目录的 agent.json：

    {"url": "http://192.168.1.10:18089", "token": "…", "interval": 3}

命令行参数 > 环境变量 > agent.json。
"""

# ==================== 卷检测（内联自 app/volumes.py，构建时生成） ====================
'''


def slice_between(text, start, end, what):
    i = text.index(start)
    j = text.index(end, i)
    if j <= i:
        raise SystemExit(f"切 {what} 失败：{start!r} 在 {end!r} 之后")
    return text[i:j]


def main():
    vol = SRC_VOL.read_text(encoding="utf-8")
    agent = SRC_AGENT.read_text(encoding="utf-8")

    # volumes.py：只要 import 到 human() 为止，砍掉 _print_table / main / __main__（代理有自己的打印）
    vol_body = slice_between(vol, "import json", "def _print_table(", "volumes 正文").rstrip() + "\n"

    # agent：去掉 shebang、模块文档、以及"找 volumes.py 再 import"那几行
    imports = slice_between(agent, "import argparse", "HERE = Path(", "代理导入")
    body = agent[agent.index("AGENT_VERSION = "):].rstrip() + "\n"

    # agent 正文里用 HERE 找同目录的 agent.json，单文件版直接指向脚本自己所在目录
    out = BANNER + vol_body + "\n\n# ==================== 代理本体（内联自 agent/syncark-agent.py） ====================\n" \
        + imports + '\nHERE = Path(__file__).resolve().parent\n\n' + body

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(out, encoding="utf-8")
    OUT.chmod(0o755)
    print(f"写出 {OUT.relative_to(ROOT)}（{len(out.splitlines())} 行）")
    return 0


if __name__ == "__main__":
    sys.exit(main())