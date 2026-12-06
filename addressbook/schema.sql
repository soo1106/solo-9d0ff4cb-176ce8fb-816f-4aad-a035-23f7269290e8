-- 通讯录数据库结构
-- employees: 员工名录。employee_no 是员工编号，用于除名与恢复核对。
-- groups:    分组。
-- group_members: 员工与分组成员关系。
-- removals:  除名记录表。按需求，除名记录只保存在“当前活动库”中，
--            备份文件内不包含除名记录；恢复时跨库按员工编号清除已除名员工。

CREATE TABLE IF NOT EXISTS employees (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_no TEXT    NOT NULL UNIQUE,
    name        TEXT    NOT NULL,
    title       TEXT,
    phone       TEXT,
    email       TEXT
);

CREATE TABLE IF NOT EXISTS groups (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS group_members (
    group_id    INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    PRIMARY KEY (group_id, employee_id)
);

CREATE TABLE IF NOT EXISTS removals (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_no  TEXT NOT NULL UNIQUE,
    employee_name TEXT,
    removed_at   TEXT NOT NULL
);
