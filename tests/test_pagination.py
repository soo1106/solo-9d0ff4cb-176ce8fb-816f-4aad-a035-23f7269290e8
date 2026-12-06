"""分页（keyset）与换库续查专项自测。

覆盖：
  * 首页不再读出组成员明细，只给分组与计数；
  * 取页只读本页成员、按工号升序、页大小 20、深页与浅页读量同量级；
  * 页尾人员被除名后，仍从原工号游标继续，按当前成员关系显示；
  * 换库（准备/取消/启用）后旧翻页链接先提示，确认后续查同名分组，
    且即使分组内部 id 变了也按组名命中；新库无同名组则回选组入口；
  * 旧活动库/标准备份格式（无新表、无新索引）直接可用。
"""

import os
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from addressbook import core  # noqa: E402

SCHEMA = os.path.join(ROOT, "addressbook", "schema.sql")
SAMPLE = os.path.join(ROOT, "samples", "sample-backup.db")
PAGE = core.PAGE_SIZE


@pytest.fixture()
def env(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(core, "DATA_DIR", str(data))
    monkeypatch.setattr(core, "ACTIVE_DB", str(data / "addressbook.db"))
    monkeypatch.setattr(core, "STAGING_DB", str(data / "staging.db"))
    monkeypatch.setattr(core, "BACKUP_REPO", str(data / "backups"))
    monkeypatch.setattr(core, "STATE_FILE", str(data / "state.json"))
    core.init_storage()
    _seed_active(core.ACTIVE_DB)
    from addressbook import web
    monkeypatch.setattr(web, "_started", False)
    return data


def _seed_active(path):
    conn = sqlite3.connect(path)
    with open(SCHEMA, encoding="utf-8") as fh:
        conn.executescript(fh.read())
    conn.executemany(
        "INSERT INTO employees (id, employee_no, name, title, phone, email) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [(1, "E1001", "张伟", "研发主管", "1", "a@x"),
         (2, "E1002", "李娜", "产品经理", "2", "b@x"),
         (3, "E1003", "王强", "后端工程师", "3", "c@x"),
         (4, "E1004", "刘洋", "前端工程师", "4", "d@x")])
    conn.executemany("INSERT INTO groups (id, name) VALUES (?, ?)",
                     [(1, "研发部"), (2, "市场部")])
    conn.executemany("INSERT INTO group_members (group_id, employee_id) VALUES (?, ?)",
                     [(1, 1), (1, 3), (1, 4), (2, 2)])
    conn.commit()
    conn.close()


def _seed_big_group(path, group_name="大组", n=1000):
    """在已有活动库里插入一个 n 人的大组（编号顺序与 id 顺序故意错配）。"""
    conn = core._connect(path)
    cur = conn.execute("INSERT INTO groups (name) VALUES (?)", (group_name,))
    gid = cur.lastrowid
    nos = ["B%06d" % i for i in range(1, n + 1)]
    # 倒序插入，使 id 大小与工号大小相反，验证排序依赖索引而非插入顺序
    for no in reversed(nos):
        conn.execute("INSERT INTO employees (employee_no, name) VALUES (?, ?)",
                     (no, "员工" + no))
    conn.execute(
        "INSERT INTO group_members (group_id, employee_id) "
        "SELECT ?, id FROM employees WHERE employee_no LIKE 'B%'", (gid,))
    conn.commit()
    conn.close()
    return nos


def _opcount(conn, sql, params):
    """统计一条 SELECT 执行的 VDBE 指令数（读量代理指标）。"""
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


# ---------------------------------------------------------- 核心查询

def test_list_groups_does_not_load_members(env):
    conn = core._connect(core.ACTIVE_DB)
    try:
        groups = core.list_groups_with_counts(conn)
        assert {g["name"]: g["member_count"] for g in groups} == {
            "研发部": 3, "市场部": 1}
        assert all("members" not in g for g in groups)
    finally:
        conn.close()


def test_page_size_is_twenty():
    assert PAGE == 20


def test_keyset_pages_are_ordered_and_complete(env):
    n = 237
    _seed_big_group(core.ACTIVE_DB, n=n)
    conn = core._connect(core.ACTIVE_DB)
    try:
        gid = core.find_group_by_name(conn, "大组")["id"]
        seen, cursor, pages = [], "", 0
        while True:
            page = core.get_group_members_page(conn, gid, cursor)
            if not page["members"]:
                break
            pages += 1
            batch = [m["employee_no"] for m in page["members"]]
            assert len(batch) <= PAGE
            seen.extend(batch)
            cursor = page["next_after"]
        assert pages == 12  # 237 = 11*20 + 17
        assert seen == sorted(seen)
        assert len(seen) == n and len(set(seen)) == n
        assert seen[0] == "B000001" and seen[-1] == "B%06d" % n
    finally:
        conn.close()


def test_deep_page_read_cost_is_bounded(env):
    n = 2000
    _seed_big_group(core.ACTIVE_DB, n=n)
    conn = core._connect(core.ACTIVE_DB)
    try:
        gid = core.find_group_by_name(conn, "大组")["id"]
        sql = (
            "SELECT e.id, e.employee_no, e.name FROM employees e "
            "CROSS JOIN group_members gm ON gm.employee_id=e.id AND gm.group_id=? "
            "WHERE e.employee_no > ? ORDER BY e.employee_no LIMIT ?")
        # 确认执行计划走两个索引、无临时 B 树
        plan = "\n".join(r[3] for r in conn.execute(
            "EXPLAIN QUERY PLAN " + sql, (gid, "", PAGE)))
        assert "INDEX sqlite_autoindex_employees_1" in plan
        assert "COVERING INDEX sqlite_autoindex_group_members_1" in plan
        assert "TEMP B-TREE" not in plan

        shallow, _ = _opcount(conn, sql, (gid, "", PAGE))
        deep_cursor = "B%06d" % (n - 50)
        deep, deep_rows = _opcount(conn, sql, (gid, deep_cursor, PAGE))
        # 深页与首页读量同量级（实际都在常数范围），且与“OFFSET 深翻”形成对照
        assert deep <= shallow * 2
        assert len(deep_rows) == PAGE  # 满页 20 人，且深页读量不随深度增加
        offset_sql = (
            "SELECT e.employee_no FROM group_members gm "
            "JOIN employees e ON e.id=gm.employee_id WHERE gm.group_id=? "
            "ORDER BY e.employee_no LIMIT ? OFFSET ?")
        offset_deep, _ = _opcount(conn, offset_sql, (gid, PAGE, n - 50))
        assert offset_deep > deep * 20  # OFFSET 深翻明显更贵
    finally:
        conn.close()


def test_page_after_tail_removal_continues_from_cursor(env):
    """上一页最后一人被除名：仍从原工号往下查，按当前成员关系显示。"""
    _seed_big_group(core.ACTIVE_DB, n=100)
    conn = core._connect(core.ACTIVE_DB)
    try:
        gid = core.find_group_by_name(conn, "大组")["id"]
        first = core.get_group_members_page(conn, gid, "")
        assert len(first["members"]) == PAGE
        tail_no = first["next_after"]            # 第 20 人的工号
        assert tail_no == "B000020"
    finally:
        conn.close()

    # 从活动库除名页尾员工（级联删除成员关系并记名）
    assert core.remove_employee_active(tail_no) == "员工" + tail_no

    conn = core._connect(core.ACTIVE_DB)
    try:
        gid = core.find_group_by_name(conn, "大组")["id"]
        second = core.get_group_members_page(conn, gid, tail_no)
        nos = [m["employee_no"] for m in second["members"]]
        # 被除名者不在新页，且仍严格从原游标之后继续
        assert tail_no not in nos
        assert nos[0] == "B000021" and len(nos) == PAGE
        assert all(no > tail_no for no in nos)
    finally:
        conn.close()


def test_cursor_past_end_returns_empty_and_redirects(env):
    _seed_big_group(core.ACTIVE_DB, n=40)
    from addressbook import web
    client = web.app.test_client()
    epoch = core.view_epoch()
    r = client.get("/groups/大组?after=B999999&epoch=%s" % epoch)
    # 游标之后无人：重定向回本组第一页并提示
    assert r.status_code in (301, 302)
    assert "/groups/" in r.headers["Location"]
    r2 = client.get(r.headers["Location"], follow_redirects=False)
    assert r2.status_code == 200
    # 跟随重定向后能看到第一页成员与提示
    followed = client.get(
        "/groups/大组?after=B999999&epoch=%s" % epoch, follow_redirects=True)
    assert followed.status_code == 200
    assert "已无在册成员".encode() in followed.data
    assert "B000001".encode() in followed.data


# ---------------------------------------------------------- 换库续查

def _client():
    from addressbook import web
    web.app.config["TESTING"] = True
    # 显式完成一次启动初始化，模拟容器入口（entrypoint 先 init+recover 再监听），
    # 避免首个 HTTP 请求才触发 startup_recovery 而误清准备库。
    web.ensure_started()
    return web.app.test_client()


def test_group_link_and_page_render(env):
    client = _client()
    r = client.get("/")
    assert r.status_code == 200
    html = r.data.decode()
    # 首页只给组名链接与计数，不内联成员 tag
    assert "/groups/" in html
    assert 'class="tag"' not in html
    epoch = core.view_epoch()
    r = client.get("/groups/研发部?epoch=%s" % epoch)
    assert r.status_code == 200
    html = r.data.decode()
    assert "E1001" in html and "每页至多 %d 人" % PAGE in html


def test_stale_link_after_stage_shows_notice_then_continue(env):
    client = _client()
    old_epoch = core.view_epoch()
    url = "/groups/研发部?after=E1000&epoch=%s" % old_epoch

    # 换库前：链接正常
    assert client.get(url).status_code == 200

    # 进入恢复准备 -> 换库（查看 staging），epoch 变化
    core.stage_restore(SAMPLE)
    new_epoch = core.view_epoch()
    assert new_epoch != old_epoch

    r = client.get(url)
    assert r.status_code == 200
    html = r.data.decode()
    assert "翻页链接来自旧库" in html and "E1000" in html
    # 提示页的确认按钮指向新 epoch 且带 continue=1
    assert ("epoch=%s" % new_epoch) in html and "continue=1" in html

    # 确认续查：新库同名组，从大于 E1000 的成员开始
    r = client.get("/groups/研发部?after=E1000&epoch=%s&continue=1" % new_epoch)
    assert r.status_code == 200
    html = r.data.decode()
    assert "接着查" in html
    tbody = html.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    listed = [line for line in tbody.split("<td>") if line.strip().startswith("E")]
    listed_nos = [cell.split("</td>")[0].strip() for cell in listed]
    assert listed_nos == ["E1001", "E1003", "E1004", "E1008"]  # 样例研发部成员
    assert all(no > "E1000" for no in listed_nos)


def test_continue_works_when_group_internal_id_changes(env):
    """新库中同名分组的内部 id 与旧库不同，仍按组名命中续查。"""
    client = _client()
    old_epoch = core.view_epoch()
    # 旧库“研发部”id=1。构造一个备份：同名组 id 改成 7
    import tempfile
    backup = os.path.join(tempfile.mkdtemp(prefix="bk-"), "renamed-ids.db")
    out = sqlite3.connect(backup)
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
    out.execute(
        "INSERT INTO employees (id,employee_no,name,title,phone,email) "
        "SELECT id,employee_no,name,title,phone,email FROM src.employees")
    # 组 id 全部 +6，成员关系外键同步平移
    out.execute("INSERT INTO groups (id,name) SELECT id+6, name FROM src.groups")
    out.execute(
        "INSERT INTO group_members (group_id,employee_id) "
        "SELECT group_id+6, employee_id FROM src.group_members")
    out.commit()
    # 自检：备份确实带数据且组 id 已平移
    assert out.execute("SELECT COUNT(*) FROM groups").fetchone()[0] > 0
    assert out.execute(
        "SELECT id FROM groups WHERE name='研发部'").fetchone()[0] == 7
    out.execute("DETACH DATABASE src")
    out.close()

    core.stage_restore(backup)
    new_epoch = core.view_epoch()
    conn = core.staging_conn()
    try:
        g = core.find_group_by_name(conn, "研发部")
        assert g["id"] == 7  # 内部编号确实变了
    finally:
        conn.close()

    r = client.get("/groups/研发部?after=E1003&epoch=%s&continue=1" % new_epoch)
    assert r.status_code == 200
    html = r.data.decode()
    assert "研发部" in html and "接着查" in html
    # E1003 是游标，页面应从 E1004 开始（样例研发部 E1001,E1003,E1004,E1008）
    assert "E1004" in html and "E1008" in html
    assert old_epoch != new_epoch


def test_continue_unknown_group_returns_to_entry(env):
    client = _client()
    core.stage_restore(SAMPLE)
    new_epoch = core.view_epoch()
    # 旧库有“市场部”，再造一个新库没有的组名场景：取消后用只有部分组的库
    core.cancel_restore()
    after_cancel = core.view_epoch()
    assert after_cancel != new_epoch
    # 活动库种子只有 研发部/市场部；问一个不存在的组
    r = client.get("/groups/不存在的组?after=E1&epoch=%s" % after_cancel)
    assert r.status_code in (301, 302)
    from urllib.parse import urlparse
    path = urlparse(r.headers["Location"]).path
    assert path == "/"  # 回到选组入口
    home = client.get("/", follow_redirects=True)
    assert "没有名为".encode() in home.data


def test_epoch_changes_on_stage_cancel_activate(env):
    e0 = core.view_epoch()
    core.stage_restore(SAMPLE)
    e1 = core.view_epoch()
    core.cancel_restore()
    e2 = core.view_epoch()
    core.stage_restore(SAMPLE)
    e3 = core.view_epoch()
    core.activate_restore()
    e4 = core.view_epoch()
    assert len({e0, e1, e2, e3, e4}) == 5
    # epoch 已持久化到状态文件，进程重启后仍可识别旧链接
    assert core.current_state()["view_epoch"] == e4


def test_legacy_backup_and_active_formats_need_no_migration(env):
    """标准备份（无 removals）与现有活动库直接支持分页，无需迁移。"""
    core.stage_restore(SAMPLE)
    conn = core.staging_conn()
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert "removals" not in tables  # 备份格式不变
        g = core.find_group_by_name(conn, "市场部")
        page = core.get_group_members_page(conn, g["id"], "")
        assert [m["employee_no"] for m in page["members"]] == [
            "E1002", "E1005", "E1006"]
    finally:
        conn.close()


def test_remove_from_group_page_stays_on_cursor(env):
    """在分组页除名后回到原页（带同样游标），新页按当前成员关系显示。"""
    _seed_big_group(core.ACTIVE_DB, n=60)
    client = _client()
    epoch = core.view_epoch()
    page_url = "/groups/大组?after=B000020&epoch=%s" % epoch
    r = client.post("/remove", data={
        "employee_no": "B000021", "return_to": page_url},
        follow_redirects=False)
    assert r.status_code in (301, 302)
    from urllib.parse import unquote
    assert unquote(r.headers["Location"]) == page_url
    html = client.get(page_url).data.decode()
    tbody = html.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    # 只看表格行，排除除名成功提示里出现的工号
    assert "B000021" not in tbody
    assert "B000022" in tbody  # 后续成员顶上来
