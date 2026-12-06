"""通讯录恢复页（Flask）。

分组名单采用 keyset 分页（按工号升序、每页至多 core.PAGE_SIZE 人）：
  * 首页只列分组与成员计数，不读任何成员明细；
  * 翻页链接只带“组名 + 上一页尾工号 after + 生成链接时的库版本 epoch”，
    取页 SQL 从 after 之后沿员工编号索引读取，不排序、不偏移、不回看；
  * 换库（准备/取消/启用恢复，含中断重开后的换库）会让 epoch 变化，
    旧链接先提示“已换库”，值班员确认后续查新库同名分组；新库无同名组
    则回到选组入口。
"""

import os
import threading

from flask import (Flask, flash, redirect, render_template, request,
                   url_for)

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


def _redirect_back(anchor_group=None):
    """除名等操作后回到来源页（保留分页位置），默认回首页选组入口。"""
    target = request.form.get("return_to") or request.referrer
    if target:
        # 只接受站内路径，避免被引到外站
        if target.startswith("/") and not target.startswith("//"):
            return redirect(target)
    if anchor_group:
        return redirect(url_for("index", _anchor="group-%s" % anchor_group))
    return redirect(url_for("index"))


@app.route("/")
def index():
    # 与启用/取消恢复串行，避免读库时正被换库
    with core._lock:
        mode = _mode()
        conn = _view_conn()
        try:
            directory = core.get_directory(conn)
            # 首页只取分组与计数，不一次读出所有组成员
            groups = core.list_groups_with_counts(conn)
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
        epoch = core.view_epoch()
    return render_template(
        "index.html", mode=mode, directory=directory, groups=groups,
        removals=view_removals, pending=pending, state=state, epoch=epoch,
        page_size=core.PAGE_SIZE)


@app.route("/groups/<path:group_name>")
def group_members(group_name):
    """分组名单页：keyset 取一页成员，并处理换库后的旧链接。"""
    after = (request.args.get("after") or "").strip()
    link_epoch = (request.args.get("epoch") or "").strip()
    confirmed = request.args.get("continue") == "1"
    limit = core.PAGE_SIZE

    with core._lock:
        mode = _mode()
        current_epoch = core.view_epoch()
        conn = _view_conn()
        try:
            group = core.find_group_by_name(conn, group_name)

            # 新库（当前查看库）没有同名组：回到选组入口并提示
            if group is None:
                flash("当前库中没有名为「%s」的分组，已回到选组入口。"
                      % group_name, "error")
                return redirect(url_for("index"))

            # 旧翻页链接：链接带的 epoch 与当前库不一致，先提示换库
            if link_epoch and link_epoch != current_epoch:
                return render_template(
                    "switch_notice.html",
                    mode=mode, group_name=group_name, after=after,
                    old_epoch=link_epoch, epoch=current_epoch,
                    page_size=limit)

            # 正常取页，或确认“在新库接着查”后的取页
            page = core.get_group_members_page(conn, group["id"], after, limit)
        finally:
            conn.close()

    members = page["members"]
    next_after = page["next_after"]
    if not members and after:
        # 游标之后已无成员（例如页尾人员被除名且后续无人）：提示并回到本组首页
        flash("工号 %s 之后当前已无在册成员，已回到该分组名单开头。" % after, "ok")
        return redirect(url_for("group_members", group_name=group_name,
                                epoch=current_epoch))

    return render_template(
        "group_members.html",
        mode=mode, group=group, members=members, after=after,
        next_after=next_after, epoch=current_epoch, page_size=limit,
        continued=confirmed and bool(link_epoch) and after != "")


@app.post("/remove")
def remove():
    employee_no = request.form.get("employee_no", "").strip()
    if not employee_no:
        flash("请填写员工编号", "error")
        return _redirect_back()
    try:
        if _mode() == "staging":
            name = core.staging_remove(employee_no)
            scope = "恢复准备库（同时记入活动库）"
        else:
            name = core.remove_employee_active(employee_no)
            scope = "活动库"
    except core.RestoreError as exc:
        flash(str(exc), "error")
        return _redirect_back()
    if name is None:
        flash("没有找到员工编号 %s" % employee_no, "error")
    else:
        flash("已在%s除名 %s（%s），成员关系一并删除"
              % (scope, name, employee_no), "ok")
    return _redirect_back()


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
