"""通讯录恢复页（Flask）。"""

import os
import threading

from flask import Flask, flash, redirect, render_template, request, url_for

from . import core

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get(
    "ADDRESSBOOK_SECRET", "addressbook-restore-dev-secret")
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024

_startup_lock = threading.Lock()
_started = False


def ensure_started():
    """首次请求前建库并处理中断残留（也可由启动脚本预先调用）。"""
    global _started
    if _started:
        return
    with _startup_lock:
        if _started:
            return
        core.init_storage()
        core.startup_recovery()
        _started = True


@app.before_request
def _before():
    ensure_started()


def _mode():
    return core.current_mode()


def _active_conn():
    return core._connect(core.ACTIVE_DB)


def _view_conn():
    """准备恢复期间查看 staging；其余情况查看活动库。"""
    if _mode() == "staging" and os.path.exists(core.STAGING_DB):
        return core.staging_conn()
    return _active_conn()


@app.template_filter("basename")
def basename(path):
    return os.path.basename(path or "")


@app.route("/")
def index():
    # 与启用/取消恢复串行，避免读库时正被换库
    with core._lock:
        mode = _mode()
        conn = _view_conn()
        try:
            directory = core.get_directory(conn)
            groups = core.get_groups(conn)
            view_removals = core.read_removals(conn)
        finally:
            conn.close()

        pending = []
        if mode == "staging":
            # 准备期间的除名记录（staging 里已没有对应员工，只在活动库 removals）
            aconn = _active_conn()
            try:
                live = core.read_removals(aconn)
            finally:
                aconn.close()
            staged_nos = {r["employee_no"] for r in view_removals}
            pending = [r for r in live if r["employee_no"] not in staged_nos]

        state = core.current_state()
    return render_template(
        "index.html", mode=mode, directory=directory, groups=groups,
        removals=view_removals, pending=pending, state=state)


@app.post("/remove")
def remove():
    employee_no = request.form.get("employee_no", "").strip()
    if not employee_no:
        flash("请填写员工编号", "error")
        return redirect(url_for("index"))
    try:
        if _mode() == "staging":
            name = core.staging_remove(employee_no)
            scope = "恢复准备库（同时记入活动库）"
        else:
            name = core.remove_employee_active(employee_no)
            scope = "活动库"
    except core.RestoreError as exc:
        flash(str(exc), "error")
        return redirect(url_for("index"))
    if name is None:
        flash("没有找到员工编号 %s" % employee_no, "error")
    else:
        flash("已在%s除名 %s（%s），成员关系一并删除"
              % (scope, name, employee_no), "ok")
    return redirect(url_for("index"))


@app.post("/restore/stage")
def restore_stage():
    upload = request.files.get("backup")
    if upload is None or not upload.filename:
        flash("请选择备份文件", "error")
        return redirect(url_for("index"))
    try:
        info = core.stage_restore(upload)
    except core.RestoreError as exc:
        flash("恢复未准备：%s（继续使用原库）" % exc, "error")
        return redirect(url_for("index"))
    flash("备份已通过校验并导入准备库：%d 名员工、%d 个分组。"
          "请核对名录与分组，再启用恢复库。" % (info["employees"], info["groups"]),
          "ok")
    return redirect(url_for("index"))


@app.post("/restore/activate")
def restore_activate():
    try:
        result = core.activate_restore()
    except core.RestoreError as exc:
        flash("启用失败：%s" % exc, "error")
        return redirect(url_for("index"))
    flash("恢复库已启用；启用前清理的已除名员工：%s"
          % ("、".join(result["removed"]) or "无"), "ok")
    return redirect(url_for("index"))


@app.post("/restore/cancel")
def restore_cancel():
    try:
        core.cancel_restore()
    except core.RestoreError as exc:
        flash(str(exc), "error")
        return redirect(url_for("index"))
    flash("已取消准备中的恢复，继续使用原库", "ok")
    return redirect(url_for("index"))


@app.route("/healthz")
def healthz():
    return {"ok": True, "mode": _mode()}


@app.errorhandler(413)
def too_large(_exc):
    flash("备份文件过大", "error")
    return redirect(url_for("index"))


def main():
    core.init_storage()
    core.startup_recovery()
    global _started
    _started = True
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))


if __name__ == "__main__":
    main()
