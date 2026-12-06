#!/usr/bin/env python3
"""端到端自测：用真实 HTTP 请求跑完整流程，并模拟进程崩溃/重开。

流程：
  1. 启动服务（活动库用样例种子）
  2. 查名录/分组
  3. 除名 E1003 -> 名录与分组中消失
  4. 上传损坏备份 -> 继续用原库，除名仍保留
  5. 上传样例备份 -> 准备恢复，准备期间可查/可除名 E1002
  6. 模拟切换前崩溃（写切换标记，杀进程）-> 重开 -> 原库 + 除名保留
  7. 正常启用恢复 -> 已除名员工不在名录/分组
  8. 模拟切换后崩溃 -> 重开 -> 清理完成

不需要 Docker；用 subprocess 管理 Flask 进程。
"""

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import http.cookiejar
import urllib.error
import urllib.parse
import urllib.request
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLE = os.path.join(ROOT, "samples", "sample-backup.db")
SEED = os.path.join(ROOT, "samples", "active-seed.db")
PYTHON = sys.executable


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Server:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.port = free_port()
        self.proc = None
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))

    def start(self, seed=True):
        env = dict(os.environ)
        env["ADDRESSBOOK_DATA_DIR"] = self.data_dir
        env["PORT"] = str(self.port)
        env["SEED_ACTIVE"] = "1" if seed else "0"
        env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
        self.proc = subprocess.Popen(
            [PYTHON, "-m", "addressbook.web"],
            cwd=ROOT, env=env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True)
        deadline = time.time() + 20
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("server exited: %s" % self.proc.stdout.read())
            try:
                self.opener.open(self.url("/healthz"), timeout=0.5)
                return
            except (urllib.error.URLError, ConnectionError, OSError):
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    def kill(self):
        """模拟进程被强杀（不给清理机会）。"""
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGKILL)
            self.proc.wait()
        self.proc = None

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc = None

    def url(self, path):
        return "http://127.0.0.1:%d%s" % (self.port, path)

    def get(self, path="/"):
        with self.opener.open(self.url(path), timeout=5) as r:
            return r.status, r.read().decode("utf-8")

    def post(self, path, fields=None, files=None):
        fields = fields or {}
        boundary = uuid.uuid4().hex
        body = bytearray()
        for k, v in fields.items():
            body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                     % (boundary, k, v)).encode()
        if files:
            for k, (filename, data) in files.items():
                body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"; "
                         "filename=\"%s\"\r\nContent-Type: application/octet-stream\r\n\r\n"
                         % (boundary, k, filename)).encode()
                body += data + b"\r\n"
        body += ("--%s--\r\n" % boundary).encode()
        req = urllib.request.Request(
            self.url(path), data=bytes(body), method="POST",
            headers={"Content-Type": "multipart/form-data; boundary=%s" % boundary})
        try:
            with self.opener.open(req, timeout=10) as r:
                return r.status, r.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")


def state_file(data_dir):
    return os.path.join(data_dir, "state.json")


def load_state(data_dir):
    with open(state_file(data_dir), encoding="utf-8") as fh:
        return json.load(fh)


def write_intent_before_switch(data_dir):
    """模拟：activate 已写 switch 标记，但进程在换库前被杀。"""
    st = load_state(data_dir)
    st["mode"] = "switching"
    st["removed"] = [{"employee_no": "E1003", "employee_name": "王强",
                      "removed_at": "t"},
                     {"employee_no": "E1002", "employee_name": "李娜",
                      "removed_at": "t"}]
    with open(state_file(data_dir), "w", encoding="utf-8") as fh:
        json.dump(st, fh, ensure_ascii=False)


def expect(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  [ok] " + msg)


def main():
    data = tempfile.mkdtemp(prefix="e2e-data-")
    shutil.copyfile(SEED, os.path.join(data, "addressbook.db"))
    bad_dir = tempfile.mkdtemp(prefix="e2e-bad-")
    bad_path = os.path.join(bad_dir, "broken.db")
    with open(bad_path, "wb") as fh:
        fh.write(b"not a sqlite database" * 64)

    server = Server(data)
    try:
        print("== 启动 ==")
        server.start(seed=False)
        status, html = server.get("/")
        expect(status == 200, "首页可访问")
        expect("张伟" in html and "研发部" in html, "名录与分组可查")

        print("== 活动库除名 ==")
        server.post("/remove", {"employee_no": "E1003"})
        _, html = server.get("/")
        expect("后端工程师" not in html, "除名后名录不再显示王强")
        expect('class="tag">E1003' not in html, "除名后分组不再显示王强")

        print("== 损坏备份 ==")
        with open(bad_path, "rb") as fh:
            broken_bytes = fh.read()
        _, html = server.post("/restore/stage", {},
                              {"backup": ("broken.db", broken_bytes)})
        expect("恢复未准备" in html and "继续使用原库" in html,
               "损坏备份被拒绝并提示继续用原库")
        expect("后端工程师" not in html, "原库除名仍在")
        _, html = server.get("/")
        expect("张伟" in html, "原库数据完好")

        print("== 准备恢复（上传样例备份） ==")
        with open(SAMPLE, "rb") as fh:
            data_bytes = fh.read()
        _, html = server.post("/restore/stage", {},
                              {"backup": ("sample-backup.db", data_bytes)})
        expect("已通过校验并导入准备库" in html, "样例备份导入准备库")
        expect("陈静" in html, "准备库中可查询备份数据")

        print("== 准备期间除名 ==")
        server.post("/remove", {"employee_no": "E1002"})
        _, html = server.get("/")
        expect("产品经理" not in html and 'class="tag">E1002' not in html,
               "准备期间除名 E1002 生效（准备库视图）")
        # 活动库中的除名记录：直接读库核对
        import sqlite3
        conn = sqlite3.connect(os.path.join(data, "addressbook.db"))
        nos = {r[0] for r in conn.execute("SELECT employee_no FROM removals")}
        conn.close()
        expect({"E1003", "E1002"} <= nos, "准备期间的除名记录留在活动库（备份之外）")

        print("== 模拟切换前崩溃 + 重开 ==")
        write_intent_before_switch(data)
        server.kill()
        server.start(seed=False)
        _, html = server.get("/")
        expect("陈静" not in html, "中断重开后继续用原库（不含备份里的陈静）")
        expect("后端工程师" not in html and "产品经理" not in html,
               "中断重开后已办成的除名仍生效")
        st = load_state(data)
        expect(st.get("interrupted_at") == "before_switch", "识别为切换前中断")

        print("== 重新准备并正常启用 ===")
        _, html = server.post("/restore/stage", {},
                              {"backup": ("sample-backup.db", data_bytes)})
        expect("已通过校验并导入准备库" in html, "再次导入准备库")
        _, html = server.post("/restore/activate", {})
        expect("恢复库已启用" in html, "恢复库启用成功")
        _, html = server.get("/")
        expect("陈静" in html and "周敏" in html, "恢复库数据已启用")
        expect("后端工程师" not in html and "产品经理" not in html,
               "已除名员工未出现在名录")
        expect('class="tag">E1003' not in html and 'class="tag">E1002' not in html,
               "已除名员工未出现在分组")
        conn = sqlite3.connect(os.path.join(data, "addressbook.db"))
        nos = {r[0] for r in conn.execute("SELECT employee_no FROM removals")}
        conn.close()
        expect({"E1003", "E1002"} <= nos, "除名记录写入新活动库")

        print("== 模拟切换后崩溃 + 重开 ==")
        # 构造：再次准备，然后手动换库并留下 switching 标记
        with open(SAMPLE, "rb") as fh:
            data_bytes = fh.read()
        server.post("/restore/stage", {},
                    {"backup": ("sample-backup.db", data_bytes)})
        server.kill()
        # 进程已死；手动把 staging 换为活动库，模拟“已换库但清理未完成”
        os.replace(os.path.join(data, "staging.db"),
                   os.path.join(data, "addressbook.db.after"))
        os.replace(os.path.join(data, "addressbook.db"),
                   os.path.join(data, "addressbook.db.before"))
        os.replace(os.path.join(data, "addressbook.db.after"),
                   os.path.join(data, "addressbook.db"))
        st = load_state(data)
        st["mode"] = "switching"
        st["removed"] = [{"employee_no": "E1003", "employee_name": "王强",
                          "removed_at": "t"},
                         {"employee_no": "E1002", "employee_name": "李娜",
                          "removed_at": "t"}]
        with open(state_file(data), "w", encoding="utf-8") as fh:
            json.dump(st, fh, ensure_ascii=False)
        server.start(seed=False)
        _, html = server.get("/")
        expect("后端工程师" not in html and "产品经理" not in html,
               "切换后中断：重开完成清理，已除名员工不在名录")
        expect('class="tag">E1003' not in html and 'class="tag">E1002' not in html,
               "切换后中断：重开完成清理，已除名员工不在分组")
        st = load_state(data)
        expect(st.get("interrupted_at") == "after_switch", "识别为切换后中断")
        expect("张伟" in html, "恢复库其余数据可用")

        print("\n全部端到端检查通过。数据目录：%s" % data)
        return 0
    finally:
        server.stop()
        shutil.rmtree(bad_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
