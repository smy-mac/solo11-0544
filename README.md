# 双袋河阶 · 橡胶坝水气联算演练

面向水工教学班的离线逐拍账本。A、B 是两段并列坝袋，各自充排气，共用上游 U 和下游 D。参数和算式均为合成教学定义，适用范围是本地演练。禁止连接真实设施或将输出用于实际操作、结构安全及工程合规判断。

## 从空库开始

使用 Python 3.11 或更新版本，从仓库根目录执行。输入文件使用 UTF-8 JSON，`-` 从标准输入读取。可在同一 SQLite 文件内重复 `init` 建立不同名称的场景。

```sh
work=$(mktemp -d)
python3 -B -m rubber_dam --help
printf '%s\n' '{"scene":"classroom","mode":"joint","ticks":3,"U":4}' |
  python3 -B -m rubber_dam --db "$work/class.sqlite" init -
printf '%s\n' '{"scene":"classroom","key":"vent-A","version":0,"tick":1,"valves":{"A":"VENT"}}' |
  python3 -B -m rubber_dam --db "$work/class.sqlite" step -
printf '%s\n' '{"scene":"classroom","key":"apply-A","version":1,"tick":2}' |
  python3 -B -m rubber_dam --db "$work/class.sqlite" step -
python3 -B -m rubber_dam --db "$work/class.sqlite" air show classroom
python3 -B -m rubber_dam --db "$work/class.sqlite" audit classroom --version 2
python3 -B -m rubber_dam demo
python3 -B -m unittest discover -s tests -v
```

| 入口 | 参数与范围 |
| --- | --- |
| `init JSON` | 建立联合或独立场景 |
| `step JSON` | 只推进 `joint` |
| `air step JSON` | 只推进 `air` |
| `river step JSON` | 只推进 `river` |
| `anchors step JSON` | 只推进 `anchors` |
| `bypass open JSON` | 联合场景开一张旁排单 |
| `bypass show SCENE` | 查旁排单状态、逐拍实绩与建议的剩余排法 |
| `show SCENE` | 显示期初配置、当前版本和所有适用事实 |
| `air show SCENE`、`river show SCENE`、`anchors show SCENE` | 显示对应独立场景或联合场景域事实 |
| `audit SCENE [--version N]` | 版本 0 到当前版本，省略时取当前版本 |
| `demo` | 在临时库执行六份合成夹具，含对照组、失败理由、重开和复算 |

`--db PATH` 写在子命令之前。成功输出为标准输出 JSON，业务或输入错误为标准错误 JSON，退出码 2。审计发现差异时输出报告并返回 1。CLI 帮助列出参数。

### 期初字段

| 字段 | 适用模式 | 单位、范围与默认 |
| --- | --- | --- |
| `scene` | 全部 | 必填，场景内配置固定，库内名称唯一 |
| `mode` | 全部 | 必填，`joint`、`air`、`river`、`anchors` |
| `ticks` | 全部 | 必填，1–120 个整数拍，1 min 每拍 |
| `gas.A`、`gas.B` | `joint`、`air` | 0–6 整数 m³，各默认 6 |
| `U`、`D` | `joint`、`river` | 0–100 整数 m³，各默认 0 |
| `limits.A`、`limits.B` | `joint`、`anchors` | 1–100 整数 kN，各默认 20 |

### 逐拍字段

| 字段 | 适用模式 | 单位、范围与默认 |
| --- | --- | --- |
| `scene` | 全部 | 必填，已建场景 |
| `key` | 全部 | 必填，场景内事件标识 |
| `version` | 全部 | 必填，期望当前版本，整数 0–120 |
| `tick` | 全部 | 必填，下一拍号，整数 1–120 |
| `valves.A`、`valves.B` | `joint`、`air` | `HOLD`、`FILL`、`VENT`，省略时沿用或执行到期命令 |
| `tear` | `joint`、`air` | `A` 或 `B`，省略时无新破损 |
| `repair` | `joint`、`air` | 可选，`segment`、`generation`、`witness` 全必填 |
| `reset` | `joint`、`anchors` | 可选，`segment`、`generation`、`witness` 全必填，`joint` 另要求 `seal_generation`、`seal_witness` |
| `inflow` | `joint`、`river` | U 外来水量，0–100 整数 m³，默认 0 |
| `bypass` | `joint` | 本拍实排旁排水量，0–100 整数 m³，省略按 0；无旁排单时只能为 0 |
| `heights.A`、`heights.B` | `river`、`anchors` | 均必填，取 0、1、2 m。河道使用有效高，锚固使用试算高 |
| `u`、`d` | `anchors` | 均必填，取 0–12100 m，输入分母 1–1000 |

段名只能是 A 或 B，见证号、场景名和事件键须为非空白字符串。见证号在场景内一次性使用，联合复位的两个见证号也须互异。代次为 0–120 的整数，首次破损或塌落从代次 1 开始。整数字段使用 JSON 整数，外部水头和坝高也可使用 `分子/分母` 字符串。派生有理量始终输出约分字符串，例如 `0/1`、`3/2`。SQLite 按 JSON 文本保存十进制分子与分母，拍号和版本使用 SQLite INTEGER，场景和实体标识使用文本列。

## 状态与核账

| 当前条件 | 动作与结果 |
| --- | --- |
| `HOLD` 或 `FILL` 请求 `VENT` | 旧阀位继续一拍，指令 `PENDING`。下一拍省略该段阀令则转 `APPLIED`。塌落会使尚未执行的指令转 `CANCELLED` |
| 完好袋报破 | `INTACT` 转 `TORN`，破损代次加一，阀动作后漏 `min(3,n)` m³，最高档降为 1 m |
| 服役破损袋获气密见证 | `HOLD` 且无待办，联合场景还须 `Δ≤1 m`，恢复 `INTACT`，气量保持 |
| 服役锚固段达到或超过锚限 | 最大利用比者 `COLLAPSE`，相等 A 优先，其余候选 `DEFERRED`，下一拍重算 |
| `COLLAPSED` 段复位 | 当前代次及新见证、`Δ≤1 m` 且 `4Δ<T`，恢复服役，当拍零高，气量仍为 0、阀 `HOLD`，下一拍可充气。联合复位同时清除破损 |
| 水批生成 | 正实流每段一批，当拍在途，下一拍冻结水头前交付 D |

- 实际 `FILL` 充 `min(3,6−n)` m³，`VENT` 排 `min(3,n)` m³。有效档从 2、1、0 m 依次检查，`C=1+h/2` m³、`P=n/C` kPa，门槛分别 3、2、0 kPa。气量为 3 m³ 的完好服役袋达到 1 m、容积 `3/2` m³、压力 2 kPa。气账逐拍与累计核对期末气量等于期初加充入减排出、漏失和卸气。
- U、D 固定床面标高 0 m，面积分别 2、4 m²。到批和外入后冻结 `u=W_U/2`、`d=W_D/4`。`Δ=max(0,u−d)`，锚固载荷 `2Δh` kN 用塌落前试算高，水流用裁定后有效高。
- 若 `u≤max(d,h)`，该段越坝量为零。否则需求 `2(u−max(d,h))s` m³，`d>h` 时 `s=1/2`，其他为 1。各路乘共同配给因子 `min(1,W_U/R)`，其中 `R` 是总需求。下泄 `min(W_D,d)` m³，本站读数 `d≥3/2` 时为 `HIGH`，保留首次达到最大读数的拍号。期初无读数时峰值为 `null`。
- 水账两侧分别是期末 U、D、在途及下泄之和，与期初 U、D、在途及外入之和。终局的未达水批照常保留。`audit` 从不可变期初配置和事件重办，比较指定版本及以前的实体记录和回执，列出差异的实体、标识和版本。

## 旁排单

下游接水槽只收固定份量的水。教员可在两段均在服役的联合场景开一张旁排单，申报从下一拍起连续最多八拍的入流、允许旁排的拍号、每次固定排量和整单应交量，水量用整数立方米申报。每个开放拍可以排一次或不排，其余拍只能不排；最后一拍不开放，留给测站和锚固继续观察。单据必须在场景剩余拍数内，每个场景同时只办一张；结清后可再办。开单只保存旁排安排，不写水批、不扣水、不推进场景。

| 开单字段 | 单位、范围 |
| --- | --- |
| `scene`、`key`、`version` | 同逐拍字段；同键同内容重送取原回执 |
| `inflows` | 1–8 个 0–100 整数 m³，覆盖下一拍起的连续拍段 |
| `open` | 允许旁排的拍号，须在拍段内且不含最后一拍 |
| `amount` | 每次固定排量，1–100 整数 m³ |
| `quota` | 整单应交量，整数 m³，须能由开放拍按固定份量精确交足 |

只有能交足精确水量且整个拍段内两段都不发生塌落，才可开单。试算沿真实办理顺序逐拍走：收当拍到期的水批、冻结水头、判锚载、常规出流，再取当拍出流后仍在 D 的水旁排；同一拍刚发出、尚未到达 D 的水不能取。旁排量单独记 `total_bypass` 并从 D 扣除，自然出流 `total_out` 口径不变，逐拍与累计水量都对平；下一拍用扣水后的 D 存量和新到水批算冻结水头。

办理期间不接收新阀令、破损、修补或复位，已在账上的阀位、待生效排气令和在途水批照常演进；逐拍 `inflow` 须与申报一致。实际仍逐拍走 `step`，用 `bypass` 报送本拍实排量，省略按零。教员可改用另一种排法，但这笔操作连同已入账的前缀必须还剩至少一种能完成原单的后续安排，否则拒绝；拒绝不推进拍号、不改水账、不耗单据窗口。观察拍通过后结单；结单后同号同内容重送仍取回原回执。审计按已提交的逐拍输入复算扣水及后续读数。

建议排法按业务偏好给出实际将获益的一侧：先比锚固余量（拍段内最高锚载低者优先），再比高水位读数少者优先，再比下游水头峰值低者优先，最后旁排靠后者优先。`bypass show` 随时可查建议的剩余排法。

### 拒绝与重试

| 错误码 | 条件 |
| --- | --- |
| `INVALID_INPUT`、`INVALID_JSON` | 字段、类型、标识、范围或 JSON 语法错误 |
| `SCENE_EXISTS`、`SCENE_NOT_FOUND`、`MODE_MISMATCH`、`SCENE_COMPLETE` | 场景重复、缺失、模式不符、拍数用尽 |
| `KEY_CONFLICT`、`VERSION_CONFLICT`、`TICK_ORDER` | 事件键载荷不同、版本过期、拍号错误 |
| `VENT_PENDING`、`COLLAPSED_CONTROL`、`ALREADY_TORN` | 到期拍显式阀令、给塌落袋发阀令或报破、重复报破 |
| `ACTION_CONFLICT`、`STALE_WITNESS`、`WITNESS_USED` | 同段动作互斥、代次不符、见证号冲突或复用 |
| `REPAIR_STATE`、`REPAIR_VALVE`、`REPAIR_HEAD` | 修补状态、阀位或冻结水头不合要求 |
| `RESET_STATE`、`RESET_HEAD` | 段未塌落，或冻结水头及满高校核未通过 |
| `BYPASS_ACTIVE`、`BYPASS_INACTIVE`、`BYPASS_ANCHOR` | 已有在办旁排单、无在办单据却取水、两段不都在服役 |
| `BYPASS_WINDOW`、`BYPASS_INFEASIBLE` | 拍段超出剩余拍数或末拍开放、无可行排法或再无可用窗口 |
| `BYPASS_LOCKED`、`BYPASS_INFLOW` | 办理期间收到阀令、破损、修补或复位，入流与申报不符 |
| `BYPASS_CLOSED_TICK`、`BYPASS_AMOUNT`、`BYPASS_QUOTA`、`BYPASS_WATER` | 未开放拍旁排、排量不符、超出应交余量、D 水量不足 |
| `GAS_BALANCE`、`WATER_BALANCE`、`LEDGER_INVARIANT` | 守恒或账本一致性检查失败 |
| `SCHEMA_VERSION`、`IO_ERROR` | 数据库模式不兼容或文件、SQLite 错误 |

同键同规范化请求返回原回执，即使场景已经推进。新键承担版本与拍号校验。业务拒绝和写入中断会回滚整笔事务。提交后回执丢失时，原键可取回回执。回执给出各域判断理由、气账及水批等相关标识、测站拍账或锚固裁定。

## 首版之外

气温与换热、共用气源和串气、压力量测标定与迟到取证、分汊多路径传播、河床冲淤与断面演化、锚固疲劳、半塌折皱卡滞、分级试充验收。
