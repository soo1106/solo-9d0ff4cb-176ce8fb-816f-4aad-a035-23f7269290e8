"""通讯录恢复应用核心逻辑。

需求对应：
  * 活动库（addressbook.db）保存员工、分组、成员关系，以及“除名记录”
    （removals 表）。除名记录只存在于活动库，任何备份文件都不含该表。
  * 除名：删除员工及其全部分组成员关系，并在活动库 removals 中按员工
    编号记名（唯一，反复除名不会重复）。
  * 准备恢复（staging）：把上传备份导入 staging 库，期间照常查询和除名。
    准备期间的除名同时作用于活动库并记入活动库 removals（备份之外）。
  * 启用恢复库：以活动库 removals 为准，在 staging 中删除所有已除名员工
    及其成员关系（含准备期间新增的），然后原子替换活动库；除名记录写入
    新活动库，保证后续恢复也不会让已除名员工回来。
  * 备份损坏 / 结构不符：不建立 staging，原库原样保留。
  * 切换前中断（切库前进程终止）：重启后放弃 staging，继续用原库；活动库
    removals 中的除名照常生效（重启时按名录重新清理一遍）。
  * 切库后中断（原子替换已完成）：重启后使用恢复库，并按除名清单补做清理
    与记录写入。
"""

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import uuid
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("ADDRESSBOOK_DATA_DIR", os.path.join(BASE_DIR, "data"))

ACTIVE_DB = os.path.join(DATA_DIR, "addressbook.db")
STAGING_DB = os.path.join(DATA_DIR, "staging.db")
BACKUP_REPO = os.path.join(DATA_DIR, "backups")
STATE_FILE = os.path.join(DATA_DIR, "state.json")

SCHEMA_PATH = os.path.join(BASE_DIR, "schema.sql")

# 分组名单每页最多展示的成员数
PAGE_SIZE = 20

_lock = threading.RLock()


class RestoreError(Exception):
    pass


# ---------------------------------------------------------------- 基础

def _connect(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _has_table(conn, name):
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?", (name,)
    ).fetchone())


def init_storage():
    """建目录与活动库结构。可重复调用，不做恢复/清理。

    仅在没有活动库、且不存在“切换已把活动库换走”的残留时才新建空库，
    避免在切换中途误建空库覆盖原库。
    """
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(BACKUP_REPO, exist_ok=True)
    if os.path.exists(ACTIVE_DB):
        return
    if os.path.exists(STAGING_DB) and _read_state().get("mode") == "switching":
        raise RestoreError("切换进行中且活动库缺失，请检查数据目录")
    conn = _connect(ACTIVE_DB)
    try:
        with open(SCHEMA_PATH, encoding="utf-8") as fh:
            conn.executescript(fh.read())
        conn.commit()
    finally:
        conn.close()


def _read_state():
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _write_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, STATE_FILE)


def current_mode():
    return _read_state().get("mode", "idle")


def current_state():
    return _read_state()


def _mode_of(state):
    return state.get("mode") or "idle"


def view_epoch():
    """当前查看库的版本号。

    换库（进入恢复准备、取消、启用恢复，以及启动时处理中断换库）都会换一个
    新的 epoch。名单翻页链接带着生成它时的 epoch，再次访问时与当前值比对，
    即可判断“这条旧链接是不是换库前留下的”。
    首次（没有状态文件时）生成一个稳定值并落盘，之后整个进程生命周期保持。
    """
    state = _read_state()
    epoch = state.get("view_epoch")
    if epoch:
        return epoch
    epoch = uuid.uuid4().hex
    state["view_epoch"] = epoch
    _write_state(state)
    return epoch


def _bump_epoch(state):
    """换库后让查看库版本号变化，并随状态一起落盘。"""
    state = dict(state or {})
    state["view_epoch"] = uuid.uuid4().hex
    _write_state(state)
    return state


# ---------------------------------------------------------------- 查询

def get_directory(conn):
    return [dict(r) for r in conn.execute(
        "SELECT id, employee_no, name, title, phone, email "
        "FROM employees ORDER BY employee_no"
    )]


def get_groups(conn):
    groups = []
    for g in conn.execute("SELECT id, name FROM groups ORDER BY name"):
        members = [dict(r) for r in conn.execute(
            "SELECT e.id, e.employee_no, e.name FROM group_members gm "
            "JOIN employees e ON e.id = gm.employee_id "
            "WHERE gm.group_id = ? ORDER BY e.employee_no", (g["id"],)
        )]
        groups.append({"id": g["id"], "name": g["name"], "members": members})
    return groups


def list_groups_with_counts(conn):
    """首页用：只取分组本身与成员计数，不读出任何成员明细。"""
    return [dict(r) for r in conn.execute(
        "SELECT g.id, g.name, COUNT(gm.employee_id) AS member_count "
        "FROM groups g "
        "LEFT JOIN group_members gm ON gm.group_id = g.id "
        "GROUP BY g.id, g.name ORDER BY g.name"
    )]


def find_group_by_name(conn, name):
    """按组名找分组（换库后续查以组名为准，不依赖内部 id）。找不到返回 None。"""
    if name is None:
        return None
    row = conn.execute(
        "SELECT id, name FROM groups WHERE name = ?", (name,)
    ).fetchone()
    return dict(row) if row else None


def get_group_members_page(conn, group_id, after_no="", limit=PAGE_SIZE):
    """只读本页成员：按工号升序，取工号严格大于 after_no 的前 limit 人。

    执行计划（employees.employee_no 唯一索引 + group_members 主键覆盖索引，
    两者在活动库与标准备份中都天然存在）：
        SEARCH e USING INDEX ... (employee_no>?)
        SEARCH gm USING COVERING INDEX ... (group_id=? AND employee_id=?)
    即从游标位置沿员工编号索引顺序扫描，命中本组成员就收集，凑满 limit 即停；
    不排序、不偏移、不回看游标之前的记录，深页读量与页码无关。
    返回 {"members": [...], "next_after": 本页尾工号或 None}。
    """
    after_no = after_no or ""
    rows = conn.execute(
        "SELECT e.id, e.employee_no, e.name "
        "FROM employees e "
        "CROSS JOIN group_members gm "
        "  ON gm.employee_id = e.id AND gm.group_id = ? "
        "WHERE e.employee_no > ? "
        "ORDER BY e.employee_no LIMIT ?",
        (group_id, after_no, int(limit)),
    ).fetchall()
    members = [dict(r) for r in rows]
    return {
        "members": members,
        "next_after": members[-1]["employee_no"] if members else None,
    }


def read_removals(conn):
    if not _has_table(conn, "removals"):
        return []
    return [dict(r) for r in conn.execute(
        "SELECT employee_no, employee_name, removed_at "
        "FROM removals ORDER BY id"
    )]


def _ledger_locked():
    if not os.path.exists(ACTIVE_DB):
        return []
    conn = _connect(ACTIVE_DB)
    try:
        return read_removals(conn)
    finally:
        conn.close()


# ---------------------------------------------------------------- 除名

def _remove_on_conn(conn, employee_no):
    """删除员工及成员关系并在同库记名。返回姓名或 None。"""
    employee_no = (employee_no or "").strip()
    if not employee_no:
        raise ValueError("员工编号不能为空")
    row = conn.execute(
        "SELECT id, name FROM employees WHERE employee_no = ?", (employee_no,)
    ).fetchone()
    if row is None:
        return None
    conn.execute("DELETE FROM group_members WHERE employee_id = ?", (row["id"],))
    conn.execute("DELETE FROM employees WHERE id = ?", (row["id"],))
    conn.execute(
        "INSERT OR IGNORE INTO removals (employee_no, employee_name, removed_at) "
        "VALUES (?, ?, ?)", (employee_no, row["name"], _now()),
    )
    conn.commit()
    return row["name"]


def _record_removal(conn, employee_no, employee_name):
    conn.execute(
        "INSERT OR IGNORE INTO removals (employee_no, employee_name, removed_at) "
        "VALUES (?, ?, ?)", (employee_no, employee_name, _now()),
    )


def remove_employee_active(employee_no):
    """在活动库上除名。"""
    with _lock:
        conn = _connect(ACTIVE_DB)
        try:
            return _remove_on_conn(conn, employee_no)
        finally:
            conn.close()


def staging_remove(employee_no):
    """准备恢复期间除名。

    先在活动库 removals 记名（备份之外、崩溃后可重放），再删除 staging 和
    活动库中的该员工及成员关系。员工只在活动库存在时也能除名。
    返回姓名；两库都不存在该编号则 None。
    """
    employee_no = (employee_no or "").strip()
    if not employee_no:
        raise ValueError("员工编号不能为空")
    with _lock:
        if not os.path.exists(STAGING_DB):
            raise RestoreError("没有准备中的恢复备份")
        sconn = _connect(STAGING_DB)
        try:
            row = sconn.execute(
                "SELECT id, name FROM employees WHERE employee_no = ?",
                (employee_no,),
            ).fetchone()
            # 员工可能只存在于活动库（备份里没有）：同样允许除名
            name = row["name"] if row else None
            if name is None:
                aconn = _connect(ACTIVE_DB)
                try:
                    arow = aconn.execute(
                        "SELECT name FROM employees WHERE employee_no = ?",
                        (employee_no,)).fetchone()
                    name = arow["name"] if arow else None
                finally:
                    aconn.close()
            if name is None:
                return None
            # 1) 记名到活动库（备份之外）
            aconn = _connect(ACTIVE_DB)
            try:
                _record_removal(aconn, employee_no, name)
                aconn.commit()
            finally:
                aconn.close()
            # 2) staging 中删除
            if row is not None:
                sconn.execute("DELETE FROM group_members WHERE employee_id = ?",
                              (row["id"],))
                sconn.execute("DELETE FROM employees WHERE id = ?", (row["id"],))
                sconn.commit()
            # 3) 活动库同样删除（取消恢复/中断后除名仍然有效）
            aconn = _connect(ACTIVE_DB)
            try:
                arow = aconn.execute(
                    "SELECT id FROM employees WHERE employee_no = ?",
                    (employee_no,)).fetchone()
                if arow is not None:
                    aconn.execute("DELETE FROM group_members WHERE employee_id = ?",
                                  (arow["id"],))
                    aconn.execute("DELETE FROM employees WHERE id = ?",
                                  (arow["id"],))
                    aconn.commit()
            finally:
                aconn.close()
            return name
        finally:
            sconn.close()


# ---------------------------------------------------------------- 备份校验

_REQUIRED = {
    "employees": {"id", "employee_no", "name", "title", "phone", "email"},
    "groups": {"id", "name"},
    "group_members": {"group_id", "employee_id"},
}


def _open_backup(path):
    """只读打开并校验备份；损坏/结构不符抛 RestoreError。返回 (conn, info)。"""
    if not os.path.exists(path):
        raise RestoreError("备份文件不存在")
    if os.path.isdir(path):
        raise RestoreError("备份路径不是文件")
    if os.path.getsize(path) == 0:
        raise RestoreError("备份文件为空")
    try:
        conn = sqlite3.connect(path)
    except sqlite3.DatabaseError as exc:
        raise RestoreError("备份无法打开: %s" % exc)
    conn.row_factory = sqlite3.Row
    try:
        check = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise RestoreError("备份完整性检查失败: %s" % check)
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        missing = set(_REQUIRED) - tables
        if missing:
            raise RestoreError("备份缺少表: %s" % ", ".join(sorted(missing)))
        for table, cols in _REQUIRED.items():
            actual = {r[1] for r in conn.execute(
                "PRAGMA table_info(%s)" % table)}
            lack = cols - actual
            if lack:
                raise RestoreError(
                    "备份 %s 表缺少字段: %s" % (table, ", ".join(sorted(lack))))
        # 逐表扫描，让损坏的页/行尽早暴露
        employees = conn.execute("SELECT COUNT(*) FROM employees").fetchone()[0]
        groups = conn.execute("SELECT COUNT(*) FROM groups").fetchone()[0]
        members = conn.execute("SELECT COUNT(*) FROM group_members").fetchone()[0]
        dup = conn.execute(
            "SELECT employee_no FROM employees "
            "GROUP BY employee_no HAVING COUNT(*) > 1 LIMIT 1"
        ).fetchone()
        if dup:
            raise RestoreError("备份中存在重复员工编号: %s" % dup[0])
        orphan = conn.execute(
            "SELECT 1 FROM group_members gm "
            "LEFT JOIN employees e ON e.id = gm.employee_id "
            "LEFT JOIN groups g ON g.id = gm.group_id "
            "WHERE e.id IS NULL OR g.id IS NULL LIMIT 1"
        ).fetchone()
        if orphan:
            raise RestoreError("备份中存在孤立的成员关系")
        info = {"employees": employees, "groups": groups,
                "group_members": members}
    except sqlite3.DatabaseError as exc:
        conn.close()
        raise RestoreError("备份无法读取: %s" % exc)
    except RestoreError:
        conn.close()
        raise
    return conn, info


def make_backup_from_conn(conn, dest_path):
    """导出标准备份：只含 employees/groups/group_members，绝不含 removals。"""
    tmp = dest_path + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    out = sqlite3.connect(tmp)
    try:
        out.executescript("""
            CREATE TABLE employees (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                employee_no TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL, title TEXT, phone TEXT, email TEXT
            );
            CREATE TABLE groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE
            );
            CREATE TABLE group_members (
                group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
                employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
                PRIMARY KEY (group_id, employee_id)
            );
        """)
        out.executemany(
            "INSERT INTO employees (id, employee_no, name, title, phone, email) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            conn.execute("SELECT id, employee_no, name, title, phone, email "
                         "FROM employees"),
        )
        out.executemany(
            "INSERT INTO groups (id, name) VALUES (?, ?)",
            conn.execute("SELECT id, name FROM groups"),
        )
        out.executemany(
            "INSERT INTO group_members (group_id, employee_id) VALUES (?, ?)",
            conn.execute("SELECT group_id, employee_id FROM group_members"),
        )
        out.commit()
    finally:
        out.close()
    os.replace(tmp, dest_path)
    return dest_path


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------- staging

def _clear_staging():
    for suffix in ("", "-wal", "-shm", "-journal", ".tmp"):
        path = STAGING_DB + suffix
        if os.path.exists(path):
            os.remove(path)


def stage_restore(file_obj_or_path):
    """把上传备份导入 staging 并复核；失败时抛 RestoreError，原库不动。"""
    with _lock:
        state = _read_state()
        if state.get("mode") == "switching":
            startup_recovery()
            state = _read_state()
        if _mode_of(state) != "idle":
            raise RestoreError("已有待启用的恢复备份，请先启用或取消")

        tmpdir = tempfile.mkdtemp(prefix="restore-", dir=DATA_DIR)
        tmp_path = os.path.join(tmpdir, "upload.db")
        try:
            if isinstance(file_obj_or_path, str):
                shutil.copyfile(file_obj_or_path, tmp_path)
            else:
                file_obj_or_path.save(tmp_path)
            if os.path.getsize(tmp_path) == 0:
                raise RestoreError("上传的备份为空")

            conn, info = _open_backup(tmp_path)
            try:
                make_backup_from_conn(conn, STAGING_DB + ".tmp")
            finally:
                conn.close()
            os.replace(STAGING_DB + ".tmp", STAGING_DB)

            # 复核 staging，确保切换前是一个完整可用的库
            sconn, sinfo = _open_backup(STAGING_DB)
            sconn.close()

            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup_path = os.path.join(BACKUP_REPO, "incoming-%s.db" % stamp)
            # 归档的是已剔除 removals 的标准备份，而非原始上传文件
            shutil.copyfile(STAGING_DB, backup_path)
            _bump_epoch({
                "mode": "staging",
                "staged_at": _now(),
                "backup_path": backup_path,
                "backup_sha256": sha256_file(tmp_path),
                "backup_info": sinfo,
            })
            return sinfo
        except RestoreError:
            _clear_staging()
            raise
        except (sqlite3.DatabaseError, OSError) as exc:
            _clear_staging()
            raise RestoreError("备份损坏或无法读取: %s" % exc)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


def staging_conn():
    return _connect(STAGING_DB)


def cancel_restore():
    with _lock:
        if _mode_of(_read_state()) != "staging":
            raise RestoreError("没有准备中的恢复备份")
        _clear_staging()
        _bump_epoch({"mode": "idle", "cancelled_at": _now()})


# ---------------------------------------------------------------- 清理 / 换库

def _ensure_removals_table(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS removals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            employee_no TEXT NOT NULL UNIQUE,
            employee_name TEXT,
            removed_at TEXT NOT NULL
        );
    """)


def _purge_removed_in(db_path, removed):
    """按员工编号删除已除名员工及其分组成员关系。"""
    conn = _connect(db_path)
    try:
        for rec in removed:
            row = conn.execute(
                "SELECT id FROM employees WHERE employee_no = ?",
                (rec["employee_no"],),
            ).fetchone()
            if row is None:
                continue
            conn.execute("DELETE FROM group_members WHERE employee_id = ?",
                         (row["id"],))
            conn.execute("DELETE FROM employees WHERE id = ?", (row["id"],))
        conn.commit()
    finally:
        conn.close()


def _finalize_active(records):
    """确保活动库表存在、除名记录写入、已除名员工及成员关系清除。幂等。"""
    if not os.path.exists(ACTIVE_DB):
        return
    conn = _connect(ACTIVE_DB)
    try:
        _ensure_removals_table(conn)
        existing = {r[0] for r in conn.execute("SELECT employee_no FROM removals")}
        for rec in records:
            if rec["employee_no"] in existing:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO removals "
                "(employee_no, employee_name, removed_at) VALUES (?, ?, ?)",
                (rec["employee_no"], rec.get("employee_name"),
                 rec.get("removed_at") or _now()),
            )
            existing.add(rec["employee_no"])
        conn.commit()
    finally:
        conn.close()
    _purge_removed_in(ACTIVE_DB, records)


def _snapshot_removals(state):
    """合并切换标记与活动库中的除名记录（按编号去重，标记优先）。"""
    removed, seen = [], set()
    for rec in state.get("removed") or []:
        no = rec.get("employee_no")
        if no and no not in seen:
            seen.add(no)
            removed.append(rec)
    try:
        for rec in _ledger_locked():
            if rec["employee_no"] not in seen:
                seen.add(rec["employee_no"])
                removed.append(rec)
    except sqlite3.DatabaseError:
        pass
    return removed


def _swap_in():
    """原子地把 staging 换成活动库（同一文件系统内的单次 os.replace）。"""
    if not os.path.exists(STAGING_DB):
        return
    # 确保 staging 数据落在主文件，避免换库后残留 -wal/-shm
    sconn = sqlite3.connect(STAGING_DB)
    try:
        sconn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        sconn.execute("PRAGMA journal_mode=DELETE")
    finally:
        sconn.close()
    for suffix in ("-wal", "-shm"):
        sidecar = STAGING_DB + suffix
        if os.path.exists(sidecar):
            os.remove(sidecar)
    os.replace(STAGING_DB, ACTIVE_DB)


def activate_restore():
    """启用恢复库：清理已除名员工后原子换库。"""
    with _lock:
        state = _read_state()
        if _mode_of(state) != "staging" or not os.path.exists(STAGING_DB):
            raise RestoreError("没有准备中的恢复备份")

        # 以活动库当前除名清单为准（含准备期间新增的除名）
        removed = _ledger_locked()
        intent = {
            "mode": "switching",
            "started_at": _now(),
            "removed": removed,
            "backup_path": state.get("backup_path"),
            "backup_sha256": state.get("backup_sha256"),
        }
        _write_state(intent)
        try:
            _purge_removed_in(STAGING_DB, removed)
            _swap_in()
            _finalize_active(removed)
        except Exception as exc:
            # 原库尚未被替换或已替换但清理未完成；重启后由 startup_recovery 收尾
            raise RestoreError("启用中断：%s；重启后会继续用原库或完成清理" % exc)
        _bump_epoch({
            "mode": "idle",
            "last_restore": _now(),
            "backup_path": intent.get("backup_path"),
            "backup_sha256": intent.get("backup_sha256"),
        })
        return {"removed": [r["employee_no"] for r in removed]}


# ---------------------------------------------------------------- 启动恢复

def startup_recovery():
    """进程启动时调用一次，处理上次异常退出留下的状态。

      * 准备阶段中断：放弃 staging，继续用原库；活动库除名记录保留并生效。
      * 切库前中断：放弃 staging，继续用原库；同上。
      * 切库后中断：活动库已是恢复库，按除名清单补做清理及写入记录。
    """
    with _lock:
        state = _read_state()
        mode = state.get("mode", "idle")
        recovered = None

        if mode == "staging":
            # 准备未启用：原库仍是活动库，放弃准备库
            _clear_staging()
            _finalize_active(_ledger_locked())
            recovered = "preparation"
            _bump_epoch({
                "mode": "idle",
                "recovered_from_interruption": True,
                "interrupted_at": "preparation",
                "backup_path": state.get("backup_path"),
            })

        elif mode == "switching":
            removed = _snapshot_removals(state)
            if os.path.exists(STAGING_DB):
                # 切库尚未完成：继续用原库
                _clear_staging()
                recovered = "before_switch"
            else:
                # 切库已完成（staging 已被替换为活动库）
                recovered = "after_switch"
            _finalize_active(removed)
            _bump_epoch({
                "mode": "idle",
                "recovered_from_interruption": True,
                "interrupted_at": recovered,
                "backup_path": state.get("backup_path"),
            })

        else:
            # 正常启动：清掉任何遗留的临时准备库
            _clear_staging()
            _finalize_active(_ledger_locked())

        return recovered
