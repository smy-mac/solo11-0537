# 站界余锁

这是轨道电路、进路独占和列车出清的离线教学模型。秒、轴号、读数、位置和见证都是合成数据。需要 Python 3.11 或更新版本，依赖标准库和 SQLite。

## 启动及交班

```sh
work=$(mktemp -d)
python3 -B -m station_clearance --help
python3 -B -m station_clearance --db "$work/station.db" init --scene lesson
python3 -B -m station_clearance --db "$work/station.db" demo > "$work/demo.json"
python3 -B -m station_clearance --db "$work/station.db" fixture circuit-fault
python3 -B -m station_clearance --db "$work/station.db" circuit show --scene front-reuse --at 0
python3 -B -m station_clearance --db "$work/station.db" route show --scene double-confirm
python3 -B -m station_clearance --db "$work/station.db" train show --scene front-reuse
python3 -B -m station_clearance --db "$work/station.db" audit --scene frozen-resume
python3 -B -m unittest discover -s tests -v
```

`init` 可以只初始化模式，也可以创建指定名称的联合场景。此时 S 在 N，六电路健康，尚无有效读数，场景版本为 0。六个独立夹具名为 `circuit-ok`、`circuit-fault`、`route-ok`、`route-lost`、`train-ok`、`train-gap`。对应 JSON 可在 `fixtures/` 查看。独立夹具的固定轴数、来源标为 `fixture` 的清空证明或固定实例 `fixture-route` 随期初记录隔离。联合演示包含 `front-reuse`、`switch-control`、`frozen-resume`、`cancel-control`、`double-confirm`，使用正式动作逐项办理。相同数据库中的重复演示返回原回执。

## JSON 事件

通过 `circuit apply --input FILE`、`route apply --input FILE` 或 `train apply --input FILE` 提交一个事件。举例：

```sh
cat > "$work/event.json" <<'JSON'
{"scene":"lesson","id":"first-a","expected_version":0,"t":0,"action":"sample","args":{"track":"A","x":2}}
JSON
python3 -B -m station_clearance --db "$work/station.db" circuit apply --input "$work/event.json"
```

场景、请求、轴、实例、操作者、证据和来源等标识用 1–64 个 ASCII 字母、数字、下划线或短横线。`t` 为场景秒 `0..1000000`，全场单调，同秒按提交顺序，同一电路的采样秒严格递增。各数值字段使用 JSON 整数。见证 `witness` 形如 `{"evidence_id":"w1","source":"desk"}`。合证的 `witnesses` 包含两个见证，每个额外带整数 `p`。所有新见证 ID 在场景内唯一，引用使用 `fault_id`、`report`、`request_id`、`crossing_id` 等独立字段。事件 ID 与首次请求键一致，换键重发相同域、秒、动作和业务载荷会回送原结果。同键异文为 `REQUEST_CONFLICT`，新事实带旧版本为 `VERSION_CONFLICT`。每场上限 10000 个成功事件，达到时拒绝新事实 `EVENT_LIMIT`。

成功回执含 `event_id`、`seq`、`version`、`code`、当前锁、状态、轴位置计数、边界前缀、新释放和证据。拒绝回执保留原因和当时版本。`show` 可附 `--at VERSION`，从期初重放至该版本，并显示当前原因与相关原始证据。`audit` 在内存 SQLite 逐条重算事件及回执，比较当前投影、释放和终结记录，返回第一个差异。查询、成功提交退出 0，格式或业务拒绝退出 2，SQLite 错误退出 4，审计差异退出 5。

## 电路动作

| action | args | 生效及常见拒绝 |
| --- | --- | --- |
| `sample` | `track,x` | `SAMPLE_RECORDED` 或 `AXLE_SAMPLE_CONFLICT`。重复秒 `SAMPLE_TIME`，超界 `BAD_INTEGER`。故障期间保留诊断读数。 |
| `fault` | `track,generation,witness` | 当前健康代次才可办理，`FAULT_RECORDED` 并推进该电路代次。`GENERATION`、`ALREADY_FAULTED`、`EVIDENCE_USED`。 |
| `requalify` | `track,generation,fault_id,witness` | 当前故障和代次对应时 `REQUALIFIED`，清空有效窗口。`GENERATION`、`FAULT_REFERENCE`。 |

`x` 的取值为 0–9，0–2 原始空闲，3–5 不确定，6–9 原始占用。每个区段的账面轴数是全场轴位置等于该段的轴数，E 和 F 始终为 0。健康零轴时，相隔 1–2 秒的合格读数形成清样本对。故障、复检、轴进出、不确定或占用读数使窗口归零。无后台过期，已经成对的清样本可持续作为证据，后续合格的相邻样本对可更新证据。有效状态依次判定已知轴或健康代次原始占用为 `OCCUPIED`、失信为 `UNTRUSTED`、有效清样本对为 `CLEAR`，其余为 `UNKNOWN`。健康标志单独显示。

## 进路动作

P 从 E 经 A、B、C，用 S 的 N 位。Q 从 F 经 D、B、C，用 S 的 R 位。K 从 E 经 A、D，不用 S。N 为第 0 格，R 为第 10 格。B 和 S 共同占锁、共同交还。

| action | args | 生效及常见拒绝 |
| --- | --- | --- |
| `move_start` | `target` | 无 S 锁且在相反已证明端点才进入 `MOVING`。`SWITCH_LOCKED`、`SWITCH_START_STATE`。 |
| `move_sample` | `generation,p` | 当次转换沿目标方向至少前进一格，`POSITION_RECORDED`。`GENERATION`、`SWITCH_NOT_MOVING`、`SWITCH_NONMONOTONE`。 |
| `prove` | `generation,p,report,witnesses` | 引用当次端点报告和两个独立来源，`SWITCH_PROVEN`。`SWITCH_REPORT`、`SWITCH_ENDPOINT`、`WITNESS_SOURCE`。 |
| `indication_loss` | `generation,witness` | 转换中或已证明时进入 `LOST`，推进代次，冻结 S 当前持有实例。`GENERATION`、`ALREADY_LOST`。 |
| `restore_proof` | `generation,p,witnesses` | 当前失表代次的同端双证明恢复 `SWITCH_PROVEN`。`SWITCH_NOT_LOST`、`SWITCH_LOCK_DIRECTION`、`SWITCH_WITNESS_DIRECTION`。 |
| `set` | `name,instance_id` | 清空、资源、接近端互斥及道岔逐项通过后取得整套锁。`ARMED` 或 `APPROACH_LOCKED`。`SET_BLOCKED` 列示全部阻断，`INSTANCE_USED` 表示实例 ID 已消费。 |
| `fixture_passage` | `instance_id` | 仅在独立进路模式，用期初带来源的固定前缀使已锁实例模拟入路，进入同一分段联办流程。`SCENE_MODE`、`ENTRY_BLOCKED`、`FIXTURE_BOUNDARY_PROOF`。 |
| `resume` | `instance_id` | `FROZEN` 且剩余锁账完好、锁内设备已恢复时 `RESUMED`。`NOT_FROZEN`、`RESUME_BLOCKED`。 |
| `cancel` | `instance_id` | 仅未接近、未入路的 `ARMED`，全路径和接近端空闲且道岔匹配时 `CANCELLED`。`CANCEL_STATE`、`CANCEL_BLOCKED`。 |
| `request_cancel` | `instance_id` | 未入路的 `ARMED`、`APPROACH_LOCKED` 或 `FROZEN` 转 `CANCEL_PENDING`，保留锁。`CANCEL_STATE`。 |
| `confirm_cancel` | `instance_id,request_id,role,operator,witness` | 五秒后在同一现行快照由 `DESK` 与 `REVIEW` 各确认一次。首签 `CONFIRMATION_RECORDED`，第二签 `CANCELLED`。`CANCEL_REQUEST`、`CANCEL_WAIT`、`CANCEL_BLOCKED`、`OPERATOR_REUSED`、`ROLE_REUSED`。 |
| `open_arbitration` | `p_instance,p_train,p_axle,p_witness,k_instance,k_train,k_axle,k_witness` | 为尚未进车的 `P` 实例登记争用单：一边按原 `P` 进车，另一边撤 `P` 改走新 `K` 实例。仅开单，`P` 持原锁、两车轴留 `BEFORE`、见证未消费，回执 `ARBITRATION_OPENED`。`ARBITRATION_STATE`、`ARBITRATION_ROUTE`、`ARBITRATION_PENDING`、`INSTANCE_USED`。 |
| `close_arbitration` | `ticket_id` | 按当时现场对两项请求分别试办（不落账），再整笔兑现一边或两边都不兑现，回执 `ARBITRATION_CLOSED`。默认策略 `EXISTING_ROUTE_FIRST`：两边都可行时优先先前办好的 `P`；`P` 不可行而换线三步（撤销、设立、首轴过界）整笔可行时兑现 `K`，否则 `NONE`。试办与实办均记入 `arbitration_steps`。`ARBITRATION_NOT_FOUND`、`ARBITRATION_CLOSED`。 |

争用单待办期间，同一 `P` 实例的普通首轴 `cross`、`cancel`、`request_cancel` 以及单上指定 `K` 实例的普通 `set` 一律以 `ARBITRATION_PENDING` 挡回；电路采样、故障与复检照常受理。结单时撤销复用 `cancel` 的原有条件，设立与过界复用 `set`、`cross` 的原有核对，三步在同一事务内生效：换线任一步不通过则整笔回滚，`P` 不撤、`K` 不留锁、见证不消费。结单后重送原结单事件只回送原回执。`route show` 含 `arbitrations` 与 `arbitration_steps`，审计按实账还原，试办过但未兑现的一边不计实绩。

未首轴入路的同接近端实例互斥。持锁电路失信时冻结持有实例的全部剩余锁，已入路列车可继续按序越界。设备取证后须显式 `resume`。每个申请保留历史确认，快照含持锁、各电路代次和配对样本、当前道岔证明以及入口前缀。快照改变后历史签字不会自动用于新快照。

## 列车动作

| action | args | 生效及常见拒绝 |
| --- | --- | --- |
| `register` | `train_id,axles` | 前后顺序排列的 1–16 枚唯一轴，`TRAIN_REGISTERED`。`MANIFEST_SIZE`、`AXLE_DUPLICATE`、`TRAIN_USED`、`MANIFEST_LIMIT`、`ACTIVE_TRAIN_LIMIT`。 |
| `cross` | `train_id,instance_id,edge,axle,witness` | 当前轴位正确且序号等于该边界前缀加一时 `AXLE_CROSSED`。首轴绑定实例。`WRONG_EDGE`、`ENTRY_BLOCKED`、`TRAIN_BINDING`、`AXLE_SEQUENCE`、`CROSS_STATE`、`EVIDENCE_USED`。 |
| `tail` | `train_id,instance_id,n,axle,crossing_id,witness` | 全轴出界且尾车、总轴数、尾轴、末次出口事件及独立来源匹配时 `TAIL_RECORDED`。`TAIL_AXLES_MISSING`、`TAIL_MISMATCH`、`WITNESS_SOURCE`、`TAIL_ALREADY_RECORDED`。 |

边界名由起点和终点连成，例如 `BEFORE-A`、`A-B`、`C-OUT_C`、`D-OUT_D`。每场最多登记 32 份编组，同时活动最多三列，每个身份只走一趟。前缀按边界逐一计轴，上游前缀不得小于下游。`n` 等于起点、沿途各段与本站外的轴数之和。非末段要求出段前缀等于 `n`、本段账面零轴及 `CLEAR` 才可释放，从当前持锁的第一段起逐段检查。末段还要求有效尾证，此时产生终结证明、进路 `COMPLETE` 与列车 `CLEARED`。关闭重开会保留故障、窗口、锁、轴位和确认。

## 后续边界

分路能力时序漂移、多道岔侧向防护、跨站相邻区间交接、调车折返轴序、运行中分解编组、双检测源不一致裁定、有条件的站台路径改径、停电后的证据分区重建属于后续模型范围。
