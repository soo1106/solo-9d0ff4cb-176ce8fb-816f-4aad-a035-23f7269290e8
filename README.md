# 通讯录恢复（Flask + SQLite）

恢复旧通讯录时，已除名的员工不会再出现在名录和分组里。除名记录保存在活动库、
永远不写入备份文件。

## 运行

```bash
docker compose up --build
# http://localhost:8000
```

首次启动会把 `samples/active-seed.db` 复制到数据卷作为活动库（`SEED_ACTIVE=0`
可跳过）。数据、备份与状态都保存在 `addressbook-data` 卷的 `/data` 下。

## 数据模型

| 表 | 说明 |
| --- | --- |
| `employees` | 员工名录，`employee_no` 唯一，除名与恢复清理都按它匹配 |
| `groups` | 分组 |
| `group_members` | 成员关系（外键级联删除） |
| `removals` | **只在活动库存在**：除名记录（编号、姓名、时间）。备份内绝不包含 |

`samples/sample-backup.db` 是标准备份（8 人、3 组，无 `removals` 表）；
`samples/active-seed.db` 是演示用活动库种子（4 人、2 组）。两者故意不同，
方便观察恢复后名录扩展。

## 页面与接口

| 路由 | 作用 |
| --- | --- |
| `GET /` | 查名录、分组、除名记录；准备恢复期间显示待启用库 |
| `POST /remove` | 按员工编号除名（删除员工与全部成员关系并记名） |
| `POST /restore/stage` | 上传备份，校验后导入准备库 |
| `POST /restore/activate` | 清理已除名员工后启用恢复库 |
| `POST /restore/cancel` | 放弃准备库，继续用原库 |
| `GET /healthz` | 健康检查 |

## 恢复流程与安全边界

1. **准备**：上传的备份先复制到临时目录，经 `PRAGMA integrity_check`、表/字段
   结构、重复编号、孤立成员关系等校验，再以“只含目录/分组/成员”的形式导入
   `staging.db`。校验失败直接报错，原库不动，页面继续显示原库。
2. **准备期间**：页面展示 staging 的名录与分组，可照常除名。准备期间的除名
   会写入活动库 `removals`（备份之外），并同时从活动库删除，因此取消恢复或
   中途中断后，已办成的除名依然有效。
3. **启用**：写切换标记 `state.json: mode=switching` → 按活动库 `removals`
   在 staging 中删除所有已除名员工及成员关系 → 原子 `os.replace` 换库 →
   把除名记录写入新活动库 → 状态置 idle。
4. **中断重开**：进程启动时 `startup_recovery()` 按标记处理：
   - `mode=staging` 或 `mode=switching` 且 staging 仍在：放弃 staging，继续用
     原库，并按除名清单重新清理原库；
   - `mode=switching` 且 staging 已不在：换库已完成，按除名清单补做清理和记录；
   - 正常启动：清掉遗留 staging，按 `removals` 幂等清理。
5. 备份损坏 / 结构不符：不建立准备库，原库与除名记录原样保留。

## 自测

```bash
# 单元 + Web 集成测试
pip install -r requirements-dev.txt
pytest

# 端到端：起真实 Flask 进程、发 HTTP 请求，并 SIGKILL 模拟两种中断
python scripts/e2e_check.py
```

`pytest` 覆盖 15 项：除名级联、备份不含除名表、完整恢复清理、准备期除名跨
取消仍有效、三类损坏备份、准备中/切换前/切换后中断重开、仅活动库存在的员工
在准备期除名、Web 路由等。`e2e_check.py` 用真实 HTTP 走完整流程并在切换前、
切换后各强杀一次进程。

## 说明与余项

- 单进程部署（Flask 开发服务器 / 容器单副本），读写用进程内锁串行化；
  多副本横向扩展需要把状态文件与换库协调改为数据库或共享存储方案。
- 上传文件大小上限 32 MB（`MAX_CONTENT_LENGTH`）。
- 未提供登录鉴权，适用于内网恢复场景；对外部署需加认证。
- `samples/*.db` 由 `scripts/build_samples.py` 生成，可随时重建。
