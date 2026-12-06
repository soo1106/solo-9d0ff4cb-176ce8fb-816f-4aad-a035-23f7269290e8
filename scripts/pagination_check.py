#!/usr/bin/env python3
"""分页特性实测脚本（不依赖 Docker，可用解释器直接运行）。

三件事，对应完工核对要求：
  1. 大组深页读量：5 万人的分组，在首页 / 1/4 / 1/2 / 99% / 最后页等深度，
     用 VDBE 指令计数对比 keyset 取页、OFFSET 深翻、全组排序的读量；
  2. 页尾除名续查：除名上一页最后一人后，仍从原工号游标往下取，新页按
     当前成员关系显示；
  3. 换库续查：准备/取消/启用恢复使 epoch 变化后，旧链接先提示，确认后
     在新库同名分组从原游标续查（组内部 id 改变也按组名命中）；新库无
     同名组则回选组入口。

用法：python scripts/pagination_check.py
"""

import os
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from addressbook import core  # noqa: E402

SCHEMA = os.path.join(ROOT, "addressbook", "schema.sql")
SAMPLE = os.path.join(ROOT, "samples", "sample-backup.db")
PAGE = core.PAGE_SIZE
BIG_N = 50000


def section(title):
    print("\n" + "=" * 68)
    print(title)
    print("=" * 68)


def make_env(tmp):
    """把 core 的全局路径指到临时数据目录并建活动库。"""
    data = os.path.join(tmp, "data")
    os.makedirs(os.path.join(data, "backups"), exist_ok=True)
    core.DATA_DIR = data
    core.ACTIVE_DB = os.path.join(data, "addressbook.db")
    core.STAGING_DB = os.path.join(data, "staging.db")
    core.BACKUP_REPO = os.path.join(data, "backups")
    core.STATE_FILE = os.path.join(data, "state.json")
    core.init_storage()
    return data


def seed_big_group(path, n=BIG_N):
    """建一个 n 人的大组；id 与工号顺序故意错配（倒序插入）。"""
    conn = core._connect(path)
    cur = conn.execute("INSERT INTO groups (name) VALUES (?)", ("大组",))
    gid = cur.lastrowid
    nos = ["E%06d" % i for i in range(1, n + 1)]
    for no in reversed(nos):  # 倒序插入，确保排序只能靠索引
        conn.execute("INSERT INTO employees (employee_no, name) VALUES (?, ?)",
                     (no, "员工" + no))
    conn.execute(
        "INSERT INTO group_members (group_id, employee_id) "
        "SELECT ?, id FROM employees", (gid,))
    conn.commit()
    conn.close()
    return gid, nos


def opcode_count(conn, sql, params):
    counter = {"n": 0}

    def tick():
        counter["n"] += 1
        return 0

    conn.set_progress_handler(tick, 1)
    try:
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.set_progress_handler(None, 0)
    return counter["n"], rows


KEYSET_SQL = (
    "SELECT e.id, e.employee_no, e.name FROM employees e "
    "CROSS JOIN group_members gm ON gm.employee_id = e.id AND gm.group_id = ? "
    "WHERE e.employee_no > ? ORDER BY e.employee_no LIMIT ?")
OFFSET_SQL = (
    "SELECT e.employee_no FROM group_members gm "
    "JOIN employees e ON e.id = gm.employee_id WHERE gm.group_id = ? "
    "ORDER BY e.employee_no LIMIT ? OFFSET ?")
FULL_SQL = (
    "SELECT e.employee_no FROM group_members gm "
    "JOIN employees e ON e.id = gm.employee_id "
    "WHERE gm.group_id = ? ORDER BY e.employee_no")


def check_deep_page_reads():
    section("实测 1：大组（%d 人）深页读量，页大小 %d" % (BIG_N, PAGE))
    tmp = tempfile.mkdtemp(prefix="pag-check-")
    make_env(tmp)
    gid, nos = seed_big_group(core.ACTIVE_DB)
    conn = core._connect(core.ACTIVE_DB)

    print("\n执行计划（EXPLAIN QUERY PLAN）：")
    for r in conn.execute("EXPLAIN QUERY PLAN " + KEYSET_SQL, (gid, "", PAGE)):
        print("  ", r[3])

    print("\n%-10s %16s %16s %16s %10s"
          % ("取页深度", "keyset 指令数", "OFFSET 指令数", "全组排序指令", "本页人数"))
    depths = [("第1页", 0), ("1/4 处", BIG_N // 4), ("1/2 处", BIG_N // 2),
              ("99% 处", int(BIG_N * 0.99)), ("最后页", BIG_N - 1)]
    shallow_ops = None
    for label, idx in depths:
        cursor = nos[idx]
        k_ops, k_rows = opcode_count(conn, KEYSET_SQL, (gid, cursor, PAGE))
        o_ops, _ = opcode_count(conn, OFFSET_SQL, (gid, PAGE, idx))
        f_ops, _ = opcode_count(conn, FULL_SQL, (gid,))
        if shallow_ops is None:
            shallow_ops = k_ops
        print("%-10s %16d %16d %16d %10d"
              % (label, k_ops, o_ops, f_ops, len(k_rows)))

    # 深页读量与首页同量级（常数），远小于 OFFSET
    deep_cursor = nos[int(BIG_N * 0.99)]
    deep_ops, _ = opcode_count(conn, KEYSET_SQL, (gid, deep_cursor, PAGE))
    offset_deep, _ = opcode_count(
        conn, OFFSET_SQL, (gid, PAGE, int(BIG_N * 0.99)))
    assert deep_ops <= shallow_ops * 2, "深页读量应与首页同量级"
    assert offset_deep > deep_ops * 20, "OFFSET 深翻应显著更贵"
    print("\n结论：keyset 深页指令数 %d，与首页 %d 同量级；"
          "同深度 OFFSET 为 %d（约 %.0f 倍）。"
          % (deep_ops, shallow_ops, offset_deep, offset_deep / deep_ops))

    # 逐页拼接正确性
    seen, cursor = [], ""
    while True:
        page = core.get_group_members_page(conn, gid, cursor)
        if not page["members"]:
            break
        seen.extend(m["employee_no"] for m in page["members"])
        cursor = page["next_after"]
    assert seen == sorted(nos) and len(seen) == BIG_N
    print("逐页拼接：%d 页拼成 %d 人，工号严格升序、无重复无遗漏。"
          % ((BIG_N + PAGE - 1) // PAGE, len(seen)))
    conn.close()


def check_tail_removal():
    section("实测 2：上一页最后一人被除名后，从原工号续查")
    tmp = tempfile.mkdtemp(prefix="pag-check-")
    make_env(tmp)
    gid, _ = seed_big_group(core.ACTIVE_DB, n=1000)
    conn = core._connect(core.ACTIVE_DB)
    first = core.get_group_members_page(conn, gid, "")
    tail = first["next_after"]
    print("\n第一页 %d 人，页尾工号 = %s" % (len(first["members"]), tail))
    conn.close()

    name = core.remove_employee_active(tail)
    print("除名 %s（%s），成员关系级联删除并记入 removals。" % (name, tail))

    conn = core._connect(core.ACTIVE_DB)
    second = core.get_group_members_page(conn, gid, tail)
    batch = [m["employee_no"] for m in second["members"]]
    print("仍以 after=%s 取页：本页 %d 人，首号=%s，被除名者在页内=%s"
          % (tail, len(batch), batch[0], tail in batch))
    assert tail not in batch
    assert batch[0] > tail and len(batch) == PAGE
    assert all(no > tail for no in batch)
    removals = [r["employee_no"] for r in core.read_removals(conn)]
    assert tail in removals
    print("结论：游标不变即可越过被除名者，新页按当前成员关系显示；"
          "除名记录已入活动库 removals。")
    conn.close()


def check_switch_continue():
    section("实测 3：换库（准备/取消/启用）后的旧链接提示与续查")
    from addressbook import web
    tmp = tempfile.mkdtemp(prefix="pag-check-")
    make_env(tmp)
    _seed_active_demo(core.ACTIVE_DB)
    web._started = False
    web.ensure_started()
    client = web.app.test_client()

    old_epoch = core.view_epoch()
    url = "/groups/研发部?after=E1000&epoch=%s" % old_epoch
    pre = client.get(url)
    print("\n换库前访问旧链接：", pre.status_code, "(200=正常)")
    assert pre.status_code == 200

    core.stage_restore(SAMPLE)
    staged_epoch = core.view_epoch()
    print("准备恢复后 epoch：%s -> %s（已变化=%s）"
          % (old_epoch[:8], staged_epoch[:8], old_epoch != staged_epoch))

    body = client.get(url).data.decode()
    assert "翻页链接来自旧库" in body
    print("旧链接再访问：出现换库提示页。")

    cont = "/groups/研发部?after=E1000&epoch=%s&continue=1" % staged_epoch
    page = client.get(cont).data.decode()
    assert "接着查" in page and "E1001" in page
    listed = _listed_nos(page)
    print("确认续查（准备库同名组）：本页工号 =", listed)
    assert listed == ["E1001", "E1003", "E1004", "E1008"]

    # 取消恢复 -> 回活动库，epoch 再变，旧链接再提示
    core.cancel_restore()
    cancelled_epoch = core.view_epoch()
    assert cancelled_epoch != staged_epoch
    body = client.get(url).data.decode()
    assert "翻页链接来自旧库" in body
    print("取消恢复后：旧链接再次提示换库（epoch 已更新为 %s）。" % cancelled_epoch[:8])

    # 启用恢复 -> 新活动库，同名组内部 id 变化也按组名命中
    core.stage_restore(_shifted_group_backup(tmp))
    core.activate_restore()
    final_epoch = core.view_epoch()
    conn = core._connect(core.ACTIVE_DB)
    gid = core.find_group_by_name(conn, "研发部")["id"]
    conn.close()
    print("启用恢复后：研发部在新库的内部 id = %s（样例原 id=1，已平移）。" % gid)
    assert gid != 1
    page = client.get(
        "/groups/研发部?after=E1003&epoch=%s&continue=1" % final_epoch
    ).data.decode()
    listed = _listed_nos(page)
    print("按组名续查（after=E1003）：本页工号 =", listed)
    assert listed == ["E1004", "E1008"]

    # 新库没有同名组 -> 回选组入口
    r = client.get("/groups/不存在的组?after=E1&epoch=%s" % final_epoch)
    assert r.status_code in (301, 302) and r.headers["Location"].endswith("/")
    home = client.get("/", follow_redirects=True).data.decode()
    assert "没有名为" in home
    print("新库无同名组：重定向回选组入口并提示。")
    print("\n结论：换库后旧链接一律先提示；确认后按组名在新库续查、从原游标之后"
          "开始，内部 id 变化不影响；无同名组则回入口。")


def _seed_active_demo(path):
    """播种一个含研发部/市场部的小型活动库。"""
    conn = core._connect(path)
    conn.executemany(
        "INSERT INTO employees (id, employee_no, name) VALUES (?, ?, ?)",
        [(1, "E1001", "张伟"), (2, "E1002", "李娜"),
         (3, "E1003", "王强"), (4, "E1004", "刘洋")])
    conn.executemany("INSERT INTO groups (id, name) VALUES (?, ?)",
                     [(1, "研发部"), (2, "市场部")])
    conn.executemany(
        "INSERT INTO group_members (group_id, employee_id) VALUES (?, ?)",
        [(1, 1), (1, 3), (1, 4), (2, 2)])
    conn.commit()
    conn.close()


def _shifted_group_backup(tmp):
    """构造组内部 id 整体 +6 的标准备份（同名组、不同 id）。"""
    path = os.path.join(tmp, "shifted-%d.db" % os.getpid())
    out = sqlite3.connect(path)
    out.execute("ATTACH DATABASE ? AS src", (SAMPLE,))
    out.executescript("""
        CREATE TABLE employees (
          id INTEGER PRIMARY KEY AUTOINCREMENT, employee_no TEXT NOT NULL UNIQUE,
          name TEXT NOT NULL, title TEXT, phone TEXT, email TEXT);
        CREATE TABLE groups (
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE);
        CREATE TABLE group_members (
          group_id INTEGER NOT NULL, employee_id INTEGER NOT NULL,
          PRIMARY KEY (group_id, employee_id));
    """)
    out.execute("INSERT INTO employees SELECT id,employee_no,name,title,phone,email "
                "FROM src.employees")
    out.execute("INSERT INTO groups (id,name) SELECT id+6,name FROM src.groups")
    out.execute("INSERT INTO group_members SELECT group_id+6,employee_id "
                "FROM src.group_members")
    out.commit()
    out.execute("DETACH DATABASE src")
    out.close()
    return path


def _listed_nos(html):
    tbody = html.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    nos = []
    for cell in tbody.split("<td>"):
        v = cell.split("</td>")[0].strip()
        if v.startswith("E"):
            nos.append(v)
    return nos


def main():
    check_deep_page_reads()
    check_tail_removal()
    check_switch_continue()
    section("全部实测通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
