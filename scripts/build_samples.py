#!/usr/bin/env python3
"""生成演示用数据：samples/sample-backup.db 与 samples/active-seed.db。

样例备份不含 removals 表（除名记录永远留在备份之外）。
active-seed.db 用于首次启动时填充活动库，结构与 schema.sql 一致。
"""

import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLES = os.path.join(ROOT, "samples")
SCHEMA = os.path.join(ROOT, "addressbook", "schema.sql")

EMPLOYEES = [
    (1, "E1001", "张伟", "研发主管", "138-0000-1001", "zhangwei@example.com"),
    (2, "E1002", "李娜", "产品经理", "138-0000-1002", "lina@example.com"),
    (3, "E1003", "王强", "后端工程师", "138-0000-1003", "wangqiang@example.com"),
    (4, "E1004", "刘洋", "前端工程师", "138-0000-1004", "liuyang@example.com"),
    (5, "E1005", "陈静", "设计师", "138-0000-1005", "chenjing@example.com"),
    (6, "E1006", "赵磊", "市场专员", "138-0000-1006", "zhaolei@example.com"),
    (7, "E1007", "周敏", "运营经理", "138-0000-1007", "zhoumin@example.com"),
    (8, "E1008", "吴昊", "数据分析师", "138-0000-1008", "wuhao@example.com"),
]
GROUPS = [(1, "研发部"), (2, "市场部"), (3, "运营部")]
MEMBERS = [
    (1, 1), (1, 3), (1, 4), (1, 8),   # 研发部
    (2, 2), (2, 5), (2, 6),          # 市场部
    (3, 7), (3, 8),                  # 运营部
]

# 活动库初始数据故意比备份少：备份是“更早的一天”，E1005/E1008 只在备份里，
# 便于演示“恢复后名录扩展”；同时便于核对中断时是否误用了备份。
ACTIVE_EMPLOYEES = EMPLOYEES[:4]
ACTIVE_GROUPS = [(1, "研发部"), (2, "市场部")]
ACTIVE_MEMBERS = [(1, 1), (1, 3), (1, 4), (2, 2)]


def _make(path, employees, groups, members, with_removals):
    if os.path.exists(path):
        os.remove(path)
    conn = sqlite3.connect(path)
    with open(SCHEMA, encoding="utf-8") as fh:
        conn.executescript(fh.read())
    conn.executemany(
        "INSERT INTO employees (id, employee_no, name, title, phone, email) "
        "VALUES (?, ?, ?, ?, ?, ?)", employees)
    conn.executemany("INSERT INTO groups (id, name) VALUES (?, ?)", groups)
    conn.executemany(
        "INSERT INTO group_members (group_id, employee_id) VALUES (?, ?)", members)
    if not with_removals:
        conn.execute("DROP TABLE removals")
    conn.commit()
    conn.close()
    print("wrote", path)


def main():
    os.makedirs(SAMPLES, exist_ok=True)
    _make(os.path.join(SAMPLES, "sample-backup.db"),
          EMPLOYEES, GROUPS, MEMBERS, with_removals=False)
    _make(os.path.join(SAMPLES, "active-seed.db"),
          ACTIVE_EMPLOYEES, ACTIVE_GROUPS, ACTIVE_MEMBERS, with_removals=True)


if __name__ == "__main__":
    sys.exit(main())
