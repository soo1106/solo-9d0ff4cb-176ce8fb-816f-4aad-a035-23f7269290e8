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
| `GET /` | 查名录、分组（只列组名与成员计数，不读成员明细）、除名记录；准备恢复期间显示待启用库 |
| `GET /groups/<组名>?after=<工号>&epoch=<库版本>` | 分组名单 keyset 分页：按工号升序取一页（至多 20 人）；换库后的旧链接先提示 |
| `POST /remove` | 按员工编号除名（删除员工与全部成员关系并记名），可带 `return_to` 回到来源分页 |
| `POST /restore/stage` | 上传备份，校验后导入准备库 |
| `POST /restore/activate` | 清理已除名员工后启用恢复库 |
| `POST /restore/cancel` | 放弃准备库，继续用原库 |
| `GET /healthz` | 健康检查 |

## 分组名单分页（keyset）

首页不再一次读出所有组的成员，只显示组名链接与成员计数。点组名进入名单页，
按工号从小到大分页，每页至多 20 人。

- **只读本页、深页不增代价**：翻页链接只带“组名 + 上一页尾工号 `after` +
  库版本 `epoch`”。取页 SQL 从 `after` 之后沿 `employees.employee_no` 唯一索引
  顺序扫描，再用 `group_members` 主键覆盖索引确认成员关系，凑满 20 人即停：
  `SEARCH e USING INDEX ... (employee_no>?)` +
  `SEARCH gm USING COVERING INDEX ... (group_id=? AND employee_id=?)`，
  无临时 B 树、无 OFFSET、不回看游标之前的记录。所需两个索引在现有活动库与
  标准备份中都随唯一约束/主键天然存在，**旧库与备份格式无需迁移**。
- **页尾除名后续查**：上一页最后一人被除名后，仍用原工号作 `after` 取页，
  被除名者因成员关系已级联删除而自然跳过，新页按当前成员关系显示。
- **换库旧链接提示与续查**：进入恢复准备、取消、启用恢复（含中断重开后的
  换库）都会让 `state.json` 里的 `view_epoch` 变化。旧翻页链接的 `epoch` 对不上
  时先显示“数据库已切换”提示页；值班员确认后，按**组名**（不依赖分组内部 id）
  在当前库找同名分组，仍从大于原页尾工号的记录开始。当前库没有同名组则回到
  选组入口。

### 实测

```bash
python scripts/pagination_check.py
```

在 5 万人大组上实测（VDBE 指令计数，见脚本输出）：各深度 keyset 取页指令数
恒定约 254，与页码无关；同深度 OFFSET 深翻约 55 万条（约 2000 倍），全组排序
约 55 万条。脚本同时覆盖页尾除名续查与换库（准备/取消/启用、组内部 id 改变、
无同名组）续查。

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

# 分页专项实测：大组深页读量、页尾除名续查、换库续查
python scripts/pagination_check.py
```

`pytest` 覆盖 28 项：原恢复/除名/损坏备份/中断重开/Web 路由 15 项，以及分页与
换库续查 13 项（首页不读成员明细、keyset 取页有序且完整、深页读量有界、页尾
除名续查、换库 epoch 提示、按组名续查且兼容组内部 id 变化、无同名组回入口、
旧活动库/备份格式免迁移等）。`e2e_check.py` 用真实 HTTP 走完整恢复流程并在切换
前、切换后各强杀一次进程；`pagination_check.py` 用真实 HTTP 与 VDBE 指令计数
核对分页读量和三类续查。

## 说明与余项

- 单进程部署（Flask 开发服务器 / 容器单副本），读写用进程内锁串行化；
  多副本横向扩展需要把状态文件与换库协调改为数据库或共享存储方案。
- 上传文件大小上限 32 MB（`MAX_CONTENT_LENGTH`）。
- 未提供登录鉴权，适用于内网恢复场景；对外部署需加认证。
- `samples/*.db` 由 `scripts/build_samples.py` 生成，可随时重建。
