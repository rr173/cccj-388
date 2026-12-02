# 固定槽位电子乐器控制后端

本地 Python + SQLite 服务。几台键盘共享一个固定槽数的合成器槽池；合成器
通过 HTTP 拉取命令并确认连续前缀；运维换机时创建新一代并恢复实际在发声的
击键。全部为模拟客户端，不生成音频。

零依赖：Python 3.9+ 标准库（`http.server`、`sqlite3`、`urllib`）。

```
slotsynth/         服务与领域模型
  engine.py        纯内存的槽分配与踏板状态机
  store.py         SQLite 持久化、事件日志、代次与换机
  server.py        HTTP 路由        python -m slotsynth.server --db x.db
clients/
  keyboard_sim.py  模拟键盘        python -m clients.keyboard_sim ...
  synth_sim.py     模拟合成器      python -m clients.synth_sim ...
verify.py          可复跑端到端验证   python3 verify.py
demo.py            现场演示        python3 demo.py
```

## 快速开始

```bash
python3 -m slotsynth.server --db /tmp/show.db --port 8080
```

另开终端：

```bash
python3 -m clients.keyboard_sim --show 1 --keyboard kb-A \
  --script 'press 1 60 90; press 2 64 90; sustain on; release 1; release 2'
python3 -m clients.synth_sim --show 1 --synth-id synth-a --generation 1 --once
```

验证：

```bash
python3 verify.py        # 全绿输出 "all checks passed"
```

## 数据模型与规则

### 演出（show）

`POST /shows` 指定初始合成器和正整数槽数。槽编号 `1..N`。服务重启时内存
状态完全由 SQLite 中的受理事件日志重建（重放每条事件并与持久化的效果比对，
不一致即拒绝启动），因此可从原受理与确认位置继续。

### 键盘事件

每台键盘的 `seq` 从 1 连续递增，四种事件：

```json
{"keyboard":"kb-A","seq":1,"type":"press","key_id":1,"pitch":60,"velocity":90}
{"keyboard":"kb-A","seq":2,"type":"release","key_id":1}
{"keyboard":"kb-A","seq":3,"type":"sustain","down":true}
{"keyboard":"kb-A","seq":4,"type":"sostenuto","down":false}
```

- `key_id` 是本键盘内唯一的击键号。同一音高再次按下必须使用新的 `key_id`，
  分开的击键因此永不混淆。
- `release` 必须指向确切且尚未松开的击键。

受理规则：

| 情况 | 结果 |
|---|---|
| `seq == last+1` 且内容合法 | 受理 |
| `seq <= last` 且内容逐字节相同 | 返回**原受理响应**（`Idempotent-Replayed: true`），不产生任何效果 |
| `seq <= last` 且内容不同 | `409 E_SEQ_CONFLICT` |
| `seq > last+1` | `409 E_SEQ_JUMP` |
| `key_id` 已用过 | `409 E_KEY_ID_REUSED` |
| 松开未按下 / 已松开的击键 | `422 E_NO_SUCH_KEY` / `409 E_ALREADY_RELEASED` |
| 其他校验错误 | `400` |

任何失败都不消耗序号（服务端不记录、不推进 `last_seq`）。

不同键盘的有效事件按**服务受理顺序**生效。服务用单把锁串行化全部受理、
确认和换机，所以并发请求总能解释为某个合法顺序（锁的获取顺序）。

### 槽分配

1. 取编号最小的空槽。
2. 无空槽时，优先夺取**已松开但仍发声**的击键（包括被延音或保持踏板保留的）；
   否则从**仍按住**的击键中夺取。同组取最早受理的按下（`start_seq` 最小）的一次。
3. 先发停声，再在同一槽起声（同一事件的 `effects` 与命令号中顺序如此）。

被夺槽的击键**永久失效**：迟到的松开被受理但不再有任何效果
（响应 `status: "release_stolen"`），它也永不自动恢复。新主人的槽不受
旧主人松开影响。

### 踏板（每台键盘独立）

- 延音踏板（sustain）踩下期间保留该键盘所有仍在发声的击键（也包括踩下后
  才按、再松开的键）。抬起时，本键盘所有"已松开且未被其他踏板保留"的击键
  停声。
- 保持踏板（sostenuto）踩下时只捕获**这一刻仍按住且在发声**的击键；随后
  新按下的按键不被捕获，已在延音的释放键也不被捕获复获。抬起时解除**本次**
  捕获。
- 踏板初始抬起。重复设置同一状态被受理但无动作、也不重新捕获
  （`status: "pedal_unchanged"`）。
- 除被夺槽外，击键只在"已松开且未被任一踏板保留"时停声。
- 一个事件令多个槽停声时按槽号升序。

## HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/shows` | `{"n_slots":3,"synth_id":"A"}` → 201 |
| POST | `/shows/{id}/events` | 键盘事件，返回受理结果 |
| GET | `/shows/{id}/state` | 槽主人、踏板、受理进度、**合成器已确认进度** |
| GET | `/shows/{id}/events?after=0&limit=100` | 受理事件日志（`effects` 为域效果） |
| GET | `/shows/{id}/generations` | 各代次：合成器、已发/已确认、是否退役 |
| GET | `/shows/{id}/commands?generation=g&after=n` | 运维侧查看命令流（与确认无关） |
| GET | `/shows/{id}/synth/commands?synth_id=A&generation=1` | 合成器拉取未确认命令 |
| POST | `/shows/{id}/synth/ack?synth_id=A` | `{"generation":1,"through":n}` 推进连续前缀 |
| POST | `/shows/{id}/swap` | `{"generation":1,"new_synth_id":"B"}` 换机 |
| GET | `/health` | 存活检查 |

事件响应示例（`commands` 是本次生成的命令编号，`effects` 是域效果）：

```json
{"accepted":true,"show_id":1,"keyboard":"kb-A","seq":1,"event":"press",
 "status":"press","generation":1,"slot":1,"commands":[1],
 "effects":{"stops":[],"starts":[{"slot":1,"keyboard":"kb-A","key_id":1,
 "pitch":60,"velocity":90}],"captured":[],"released_captures":[]}}
```

`status` 取值：`press`、`release`、`release_stolen`、`pedal`、
`pedal_unchanged`。

### 状态查询：控制端 vs 合成器

`GET /state` 明确分成两部分：

- `controller`：控制端已受理了什么——槽的当前主人（含按键是否仍按住、
  是否被保持踏板捕获）、各键盘踏板、上一受理序号。
- `synth_confirmation`：当前代次已发出多少号、合成器已确认到多少号、
  尚未确认多少、最后一条命令内容。

两者可以落后于对方：控制端可能已排入新命令而合成器尚未拉取；确认进度只由
合成器推进。这就是"控制端状态"与"已确认命令"的区分。

## 合成器命令与代次

- 命令在代内从 1 连续编号；起声含槽、键盘、击键、音高、力度，停声含槽、
  键盘、击键。
- 合成器按 `(show, generation, synth_id)` 绑定拉取。响应给出 `confirmed`
  与 `issued`，并返回 `confirmed` 之后**已发出**的全部命令。确认前重复拉取
  从已确认位置继续，同一编号内容逐字相同（存于 `commands` 表）。
- 确认是连续前缀：`through <= issued`，且不得后退。
- 旧机换机后拉取/确认得到 `410 E_STALE_SYNTH`，无法推进新机进度。

## 换机（swap）

`{"generation": g, "new_synth_id": "B"}`，`g` 必须是当前代次。

1. 校验后创建第 `g+1` 代；旧代标记退役。槽数不变。
2. 新代第一批命令**按槽号升序**start 换机瞬间**实际仍在发声**的每个击键。
   已停声或已失效的击键不恢复。
3. 新机起初静音（确认进度 0，需先拉取恢复命令），随后新受理事件产生的
   命令继续在该代编号追加。
4. 换机前已受理事件的"原样重送"返回其**原始响应**，不产生新命令，因此
   不会再次发声。

## 并发与重启

- 单个 `Store` 锁让受理、确认、换机线性化。`verify.py` 并发压测后检查：
  所有事件序号连续、持久化的效果日志可自洽重放（停声必然匹配当前主人、
  起声必然落在空槽）、命令流可由模拟合成器重放并精确重建控制端槽状态。
- 重启从同一 SQLite 文件恢复：事件重放重建内存引擎并逐条校验持久化效果，
  各键盘 `last_seq`、各代确认前缀、命令编号都从数据库恢复。换机后重启仍
  知道当前代次与新机绑定。

## 验证覆盖

`python3 verify.py` 覆盖：

- 事件：原样重送幂等、异参重用、跳号、失败不消耗序号、`key_id` 唯一；
- 槽：最小空槽、已松开优先被夺、同组最早、停声先于起声、被夺键迟到松开；
- 踏板：延音保留/抬起多槽升序停声、保持只捕获当下按住键、抬起只解除本次
  捕获、重复设同一状态无动作、键盘隔离；
- 合成器：代内连续编号、确认前重拉续传、同号内容一致、越界/回退/错误代次；
- 换机：恢复集恰为在发声键、旧机失效、旧确认无效、旧事件重送不发声；
- 并发：多键盘并发按下 + 并发确认 + 并发换机，结果可解释为单一合法顺序；
- 重启：同一数据库重启后受理序号、踏板、槽主人、确认进度均延续。

`python3 demo.py` 是现场可读的互动演示（三槽、跨键盘夺槽、踏板、换机）。
