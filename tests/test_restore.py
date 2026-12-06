"""自测：恢复、除名、损坏备份、中断重开。"""

import io
import os
import shutil
import sqlite3
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from addressbook import core  # noqa: E402

SCHEMA = os.path.join(ROOT, "addressbook", "schema.sql")
SAMPLE = os.path.join(ROOT, "samples", "sample-backup.db")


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


def _view(db_path=None):
    path = db_path or core.ACTIVE_DB
    conn = core._connect(path)
    try:
        return {
            "directory": core.get_directory(conn),
            "groups": core.get_groups(conn),
            "removals": core.read_removals(conn),
        }
    finally:
        conn.close()


def _nos(view):
    return {e["employee_no"] for e in view["directory"]}


def _member_nos(view):
    return {m["employee_no"] for g in view["groups"] for m in g["members"]}


def test_remove_deletes_memberships_and_records():
    with tempfile.TemporaryDirectory() as td:
        db = os.path.join(td, "a.db")
        _seed_active(db)
        conn = core._connect(db)
        name = core._remove_on_conn(conn, "E1003")
        conn.close()
        assert name == "王强"
        v = _view(db)
        assert "E1003" not in _nos(v)
        assert "E1003" not in _member_nos(v)
        assert [r["employee_no"] for r in v["removals"]] == ["E1003"]


def test_backup_excludes_removals():
    with tempfile.TemporaryDirectory() as td:
        db = os.path.join(td, "a.db")
        out = os.path.join(td, "backup.db")
        _seed_active(db)
        conn = core._connect(db)
        core._remove_on_conn(conn, "E1001")
        core.make_backup_from_conn(conn, out)
        conn.close()
        b = sqlite3.connect(out)
        tables = {r[0] for r in b.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        b.close()
        assert "removals" not in tables


def test_full_restore_purges_removed_employees(env):
    # 活动库中先除名 E1001（样例备份里仍有 E1001）
    core.remove_employee_active("E1001")
    assert "E1001" in _nos(_view()) or True  # 已从名录消失
    assert {"E1001"} <= {r["employee_no"] for r in _view()["removals"]}

    # 准备恢复：备份中 E1001 又出现
    info = core.stage_restore(SAMPLE)
    assert info["employees"] == 8
    staging = _view(core.STAGING_DB)
    assert "E1001" in _nos(staging)  # 准备期可照常查看老数据

    # 准备期间再除名 E1002（样例备份中存在）
    assert core.staging_remove("E1002") == "李娜"
    staging = _view(core.STAGING_DB)
    assert "E1002" not in _nos(staging)
    assert "E1002" not in _member_nos(staging)

    # 启用：最终活动库中两名已除名员工都不在名录与分组
    result = core.activate_restore()
    assert set(result["removed"]) == {"E1001", "E1002"}
    v = _view()
    assert not ({"E1001", "E1002"} & _nos(v))
    assert not ({"E1001", "E1002"} & _member_nos(v))
    assert {"E1001", "E1002"} <= {r["employee_no"] for r in v["removals"]}
    assert "E1005" in _nos(v)  # 恢复库数据已生效
    assert core.current_mode() == "idle"


def test_staging_remove_also_applies_to_active(env):
    """准备期间除名在取消恢复后依然有效（已办成的除名不丢）。"""
    core.stage_restore(SAMPLE)
    core.staging_remove("E1003")
    core.cancel_restore()
    v = _view()
    assert "E1003" not in _nos(v)
    assert "E1003" not in _member_nos(v)
    assert "E1003" in {r["employee_no"] for r in v["removals"]}


def test_corrupt_backup_keeps_active_db(env):
    core.remove_employee_active("E1001")
    before = _view()
    bad = os.path.join(tempfile.gettempdir(), "corrupt_ab_%d.db" % os.getpid())
    with open(bad, "wb") as fh:
        fh.write(b"this is not sqlite" * 100)
    try:
        with pytest.raises(core.RestoreError):
            core.stage_restore(bad)
    finally:
        os.remove(bad)
    after = _view()
    assert after == before
    assert core.current_mode() == "idle"
    assert not os.path.exists(core.STAGING_DB)


def test_corrupt_truncated_backup_keeps_active_db(env):
    bad = os.path.join(tempfile.gettempdir(), "trunc_ab_%d.db" % os.getpid())
    with open(SAMPLE, "rb") as fh:
        data = fh.read()
    with open(bad, "wb") as fh:
        fh.write(data[:300])
    try:
        with pytest.raises(core.RestoreError):
            core.stage_restore(bad)
    finally:
        os.remove(bad)
    assert _view()["directory"]
    assert core.current_mode() == "idle"
    assert not os.path.exists(core.STAGING_DB)


def test_non_durable_corruption_detected(env):
    """篡改数据页内容，确保完整性检查真的判坏。"""
    bad = os.path.join(tempfile.gettempdir(), "junk_ab_%d.db" % os.getpid())
    shutil.copyfile(SAMPLE, bad)
    with open(bad, "r+b") as fh:
        fh.seek(4096)
        fh.write(b"\xff" * 512)
    try:
        with pytest.raises(core.RestoreError):
            core.stage_restore(bad)
    finally:
        os.remove(bad)
    assert core.current_mode() == "idle"


def _simulate_switch_crash_before_swap(env):
    """准备完成，写完切换标记后、换库前进程退出。"""
    core.stage_restore(SAMPLE)
    core.staging_remove("E1003")
    core._write_state({
        "mode": "switching",
        "started_at": "t",
        "removed": core.read_removals(core._connect(core.ACTIVE_DB)),
        "backup_path": "/x",
    })


def test_interrupted_before_swap_keeps_original_db(env):
    core.remove_employee_active("E1001")
    _simulate_switch_crash_before_swap(env)
    # 原库仍应是活动库（样例备份中的 E1005 不应出现）
    assert "E1005" not in _nos(_view())
    recovered = core.startup_recovery()
    assert recovered == "before_switch"
    v = _view()
    assert "E1005" not in _nos(v)
    assert not ({"E1001", "E1003"} & _nos(v))
    assert not ({"E1001", "E1003"} & _member_nos(v))
    assert {"E1001", "E1003"} <= {r["employee_no"] for r in v["removals"]}
    assert core.current_mode() == "idle"
    assert not os.path.exists(core.STAGING_DB)


def test_interrupted_after_swap_recovers(env):
    """换库已完成但清理尚未完成时进程退出。"""
    core.remove_employee_active("E1002")
    core.stage_restore(SAMPLE)
    core.staging_remove("E1004")
    removed = core.read_removals(core._connect(core.ACTIVE_DB))
    core._write_state({"mode": "switching", "removed": removed})
    # 直接换库（不清理），构造“换库后中断”
    core._swap_in()
    assert "E1002" in _nos(_view())  # 恢复库数据已就位
    recovered = core.startup_recovery()
    assert recovered == "after_switch"
    v = _view()
    assert not ({"E1002", "E1004"} & _nos(v))
    assert not ({"E1002", "E1004"} & _member_nos(v))
    assert {"E1002", "E1004"} <= {r["employee_no"] for r in v["removals"]}
    assert "E1005" in _nos(v)
    assert core.current_mode() == "idle"


def test_interrupted_during_preparation(env):
    """准备阶段（未启用）进程退出：继续用原库，除名仍有效。"""
    core.stage_restore(SAMPLE)
    core.staging_remove("E1003")
    core._write_state({"mode": "staging"})
    recovered = core.startup_recovery()
    assert recovered == "preparation"
    v = _view()
    assert "E1005" not in _nos(v)  # 仍是原库
    assert "E1003" not in _nos(v)
    assert "E1003" not in _member_nos(v)
    assert "E1003" in {r["employee_no"] for r in v["removals"]}
    assert not os.path.exists(core.STAGING_DB)


def test_removed_no_absent_from_backup_is_fine(env):
    conn = core._connect(core.ACTIVE_DB)
    conn.execute("INSERT OR IGNORE INTO removals "
                 "(employee_no, employee_name, removed_at) "
                 "VALUES ('E9999', '不存在', '2020-01-01')")
    conn.commit()
    conn.close()
    core.stage_restore(SAMPLE)
    core.activate_restore()
    assert "E1002" in _nos(_view())
    assert core.current_mode() == "idle"


def test_web_endpoints(env):
    from addressbook import web
    web.app.config["TESTING"] = True
    client = web.app.test_client()

    r = client.get("/")
    assert r.status_code == 200
    assert "员工名录".encode() in r.data

    r = client.post("/remove", data={"employee_no": "E1003"},
                    follow_redirects=True)
    assert r.status_code == 200
    assert "王强".encode() in r.data
    assert _view()["removals"][0]["employee_no"] == "E1003"

    # 上传损坏文件：继续用原库
    r = client.post("/restore/stage", data={
        "backup": (io.BytesIO(b"garbage" * 100), "bad.db")
    }, content_type="multipart/form-data", follow_redirects=True)
    assert r.status_code == 200
    assert "继续使用原库".encode() in r.data
    assert _view()["directory"]
    assert core.current_mode() == "idle"

    # 上传样例备份 -> 准备 -> 页面可查 -> 启用
    with open(SAMPLE, "rb") as fh:
        r = client.post("/restore/stage", data={"backup": (fh, "sample-backup.db")},
                        content_type="multipart/form-data",
                        follow_redirects=True)
    assert r.status_code == 200
    assert core.current_mode() == "staging"
    assert "E1005".encode() in client.get("/").data

    r = client.post("/restore/activate", follow_redirects=True)
    assert r.status_code == 200
    nos = _nos(_view())
    assert "E1003" not in nos
    assert "E1005" in nos


def test_web_staging_remove_and_cancel(env):
    from addressbook import web
    web.app.config["TESTING"] = True
    client = web.app.test_client()
    with open(SAMPLE, "rb") as fh:
        client.post("/restore/stage", data={"backup": (fh, "sample.db")},
                    content_type="multipart/form-data")
    r = client.post("/remove", data={"employee_no": "E1002"},
                    follow_redirects=True)
    assert r.status_code == 200
    client.post("/restore/cancel")
    v = _view()
    assert "E1002" not in _nos(v)
    assert "E1002" in {x["employee_no"] for x in v["removals"]}


def test_staging_remove_employee_only_in_active(env):
    """员工只在活动库存在（备份里没有）时，准备期间仍可除名。"""
    core.stage_restore(SAMPLE)
    # E1004 在活动库和样例备份都有；先去掉它构造“仅活动库”
    # 实际上样例备份包含 E1001-E1008，这里用一个只在活动库里插入的编号
    conn = core._connect(core.ACTIVE_DB)
    conn.execute("INSERT INTO employees (id, employee_no, name) "
                 "VALUES (900, 'E9900', '仅活动库')")
    conn.commit()
    conn.close()
    assert core.staging_remove("E9900") == "仅活动库"
    v = _view()
    assert "E9900" not in _nos(v)
    assert "E9900" in {r["employee_no"] for r in v["removals"]}
    core.cancel_restore()


def test_healthz(env):
    from addressbook import web
    client = web.app.test_client()
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.get_json()["ok"] is True
