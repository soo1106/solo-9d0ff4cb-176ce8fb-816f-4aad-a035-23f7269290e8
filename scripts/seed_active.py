#!/usr/bin/env python3
"""首次启动时若活动库为空，用 samples/active-seed.db 填充（可选）。

容器入口默认调用；已有活动库时不覆盖。设置 SEED_ACTIVE=0 可跳过。
"""

import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from addressbook import core  # noqa: E402


def main():
    if os.environ.get("SEED_ACTIVE", "1") != "1":
        print("seeding disabled (SEED_ACTIVE != 1)")
        return 0
    core.init_storage()

    if os.path.exists(core.ACTIVE_DB):
        conn = core._connect(core.ACTIVE_DB)
        try:
            n = conn.execute("SELECT COUNT(*) FROM employees").fetchone()[0]
        finally:
            conn.close()
        if n > 0:
            print("active database already populated; skip seed")
            return 0
        # 空库：允许用样例覆盖（仍是首次启动）
        os.remove(core.ACTIVE_DB)

    seed = os.path.join(ROOT, "samples", "active-seed.db")
    if os.path.exists(seed):
        shutil.copyfile(seed, core.ACTIVE_DB)
        print("seeded active database from samples/active-seed.db")
    else:
        print("no seed file found; starting with empty database")
    return 0


if __name__ == "__main__":
    sys.exit(main())
