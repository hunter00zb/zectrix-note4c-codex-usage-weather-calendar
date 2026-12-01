# 对 BYOS 的三处改动

基础服务：`usetrmnl/byos_fastapi`（仓库根目录的 `server/byos_fastapi`）。
以下改动均针对 **四色墨水屏 + TRMNL 固件** 的实测问题，灰阶设备不需要。

---

## 1. `/api/display` 的 filename token 改为内容哈希驱动

**文件**：`trmnl_server/routes/api.py`（`display` 处理函数内，构建 `response` 之前）

**问题**：原实现把请求序号、请求计数混入 salt，导致每次轮询 token 都变，设备据此判定「图变了」→ 每次轮询都整屏重刷，对四色面板是很重的损耗。

**改动**：

```python
entry_hash = device_state.get('last_entry_hash') or str(entry_idx)
# 内容签名驱动 filename：内容不变 → token 不变 → 设备跳过刷屏（保护墨水屏）
content_sig = ''
try:
    _meta = (state.rotation_master().get('meta') or [])
    if 0 <= int(entry_idx) < len(_meta):
        content_sig = str(_meta[int(entry_idx)].get('hash') or '')
except Exception:
    content_sig = ''
salt = f"{device_id}-{content_sig or entry_hash}"
token = sha256(salt.encode('utf-8')).hexdigest()[:16]
```

**配套**：插件侧也要做内容去重（`plugin/codex.py` 的 `.hash` 文件比对），数据没变就不重写资产，条目内容哈希才不会变。

---

## 2. 轮播条目只保留 Codex

**文件**：`trmnl_server/services/state.py`（`_select_next_playlist_entry`）

**问题**：播放列表条目 id 形如 `CodexPlugin:/generated/codex/codex.bmp|...png#1`，后缀是动态的；服务重启后持久化的播放列表会对不上，设备开始轮播 Bing 壁纸 / XKCD / Hacker News。

**改动**（`if not playlist_indexes:` 之前插入）：

```python
master = rotation_master()
meta_all = master.get('meta') or []
codex_indexes = [
    i for i in playlist_indexes
    if 0 <= i < len(meta_all) and 'codex' in str(meta_all[i].get('plugin', '')).lower()
]
if codex_indexes:
    playlist_indexes = codex_indexes
```

---

## 3. 图片只走 PNG 通道

**文件**：同 `trmnl_server/routes/api.py`

**问题**：四色固件对 BMP 走的是「按 1-bit 位图写 plane + PARTIAL 刷新」的老路径，在 SSD2683 四色面板上等于空操作——**屏幕完全不闪、也不报错**，表现为「拉了图但屏幕没动」。PNG 才会进 `png_to_epd → png_draw_4clr` 的四色全刷路径。

保持 BYOS 原有的 `grayscale_ready = utils.firmware_supports_grayscale(fw_version)`，然后确保插件产出的 **PNG 就是最终要显示的画面**：

- 400×300
- 模式 `P`（索引色），调色板顺序 `[(0,0,0), (255,255,255), (255,255,0), (255,0,0)]`
- 每像素索引即设备颜色码：黑 0 / 白 1 / 黄 2 / 红 3

**不要**让 BYOS 对图片再做灰阶化处理（`save_display_assets` 会被插件的 `save_assets` 覆盖，务必保持覆盖）。

---

## 调试小抄

```bash
# 服务是否活着 + 当前下发地址
curl -s http://127.0.0.1:4567/api/display -H "fw-version: 1.8.19" -H "id: <MAC>"

# 设备最近上报的电量/RSSI
curl -s http://127.0.0.1:4567/server/battery | head -c 300

# 设备上传的错误日志（含固件文件行号，排障神器）
curl -s http://127.0.0.1:4567/server/log | head -c 1000

# 强制改刷新周期
curl -X PATCH http://127.0.0.1:4567/devices/<MAC> \
     -H "Content-Type: application/json" -d '{"refresh_interval":900}'
```

---

## 补丁 4：按键即时刷新后必须同步内存里的图像缓存

**问题**：`GET /image/grayscale.png` 走 `state.get_next_png_frame()` → `_rotation_frame_bytes()`，返回的是
`rotation_master()['png_entries'][idx]`，即**内存中的字节缓存**，只在定时刷新流程
（`plugins.process_plugin_output`）里被更新。

正面圆键走的是 `plugins.run_single_plugin_by_name()`，只重写了磁盘文件，**没有更新内存缓存**。
后果：token 变化（按文件 mtime 计算）→ 设备认为有新图并下载 → 但下载到的是旧字节 → 屏幕上画面永远不变。

**修复**：`state.py` 新增 `refresh_entry_bytes(plugin_name)`，按插件名定位轮播条目，
重新从磁盘读取 `png_path` / `bmp_path` 写入 `png_entries` / `bmp_entries`；
在 `routes/api.py` 的 `EXT0` 分支里，`run_single_plugin_by_name()` 之后立即调用。

## 补丁 5：电量/充电状态必须在按键处理之前落库

**问题**：`/api/display` 里 `update_source` 的按键分支（约第 82 行）早于
`state.update_client_metrics()` / `models.add_battery_status()`（约第 117 行）。
正面键触发插件重新渲染时，读到的是**上一次请求**的电量与充电状态，
本次上报的新值要等下一轮刷新才生效 —— 表现为「插上充电器按刷新，仍不显示充电中」。

**修复**：把解析 `battery-charging` / `usb-connected` 头与
`update_client_metrics` / `add_battery_status` 的整段代码前移到按键分支之前。

## 补丁 6：电量百分比改用锂电放电曲线

`utils.get_battery_state()` 用 `(V - 2.3) / (4.1 - 2.3)` 线性外推，3.49 V 会算成 66%，
而该电压实际已接近耗尽。`FourColorPanel.battery_pct()` 用分段锚点替代：

| 电压 | 4.15 | 3.95 | 3.85 | 3.75 | 3.65 | 3.55 | 3.45 | 3.35 |
|------|------|------|------|------|------|------|------|------|
| 电量 | 100% | 82% | 66% | 45% | 28% | 14% | 6% | 2% |

## 补丁 7：充电期间使用充电曲线（解决电量跳变）

**现象**：插上充电器后电量几分钟内从 9% 跳到 64%，之后每 15 分钟 +10%。

**原因**（实测电压轨迹，2026-11-30）：

| 时间 | 电压 | 状态 |
|------|------|------|
| 08:30:39 | 3.49 V | 电池供电，测的是**负载电压**（WiFi 发射压降可达 0.2 V） |
| 08:36:07 | 3.83 V | 插电瞬间，测的是**充电端电压**（CC 阶段） |
| 09:02 → 09:23 | 3.92 → 4.12 V | CC 阶段持续上升，约 50 mV / 5 分钟 |

同一颗电池负载电压与充电端电压能差 0.3 V 以上，用放电曲线套充电电压必然虚高：
3.83 V 在放电曲线里是 62%，实际容量约 30%。

**修复**：
1. `FourColorPanel` 增加 `_CHARGE_CURVE`，`battery_pct(voltage, charging)` 按状态选曲线
2. `device_status()` 用**最近 3 次采样的电压均值**，压掉 ±20 mV 抖动
3. 后段每 15 分钟 +8~10% 属真实充电速率（0.5C ≈ 12.5%/15min），非缺陷

| 电压 | 放电曲线 | 充电曲线 |
|------|---------|---------|
| 3.83 | 62% | 29% |
| 4.12 | 98% | 83% |
| 4.18 | 100% | 95% |

## 补丁 8：充电状态持久化（重启不丢）

充电标志原本只存在内存 `client_metrics`，服务重启即丢失：页脚「充电中」消失，且因状态未知退回放电曲线（4.12 V 显示 98%）。

**修复**：`state.py` 持久化 `var/device_charging.json`；`get_any_charging()` 在内存条目缺少充电字段时回落到磁盘记录。

## 补丁 9：放电曲线改用官方参考固件公式

Zectrix 参考固件（LazyYoun `zectrix-s3-epaper-4.2.cc@51812e4`，MIT）用一条二次曲线换算电量：

```c
int percent = (-v*v + 9016*v - 19189000) / 10000;   /* v 单位 mV，clamp 0..100 */
```

采样条件（参考固件 emini-home `home_battery.c` 原文）：
- 只在 **未充电**（`!sample.charging`）时计算，充电期间 `percent_estimate = -1`（未知，UI 不显示）
- 充电信号取自 GPIO2（充电中，低有效）与 GPIO1（充满，高有效），需连续 3 次稳定采样；信号矛盾视为电池缺失
- 电压由 GPIO4（ADC1 ch3，2:1 分压）采样，每 30 秒平均 10 次

本项目实现：
1. `battery_pct()` 的放电分支**直接使用该官方公式**，不再自造锚点
2. 官方没有充电曲线（充电端电压与容量无稳定对应关系），充电段保留本地估算 `_CHARGE_CURVE`，
   并在 UI 上以黄色「充电中」明确标注非精确值；如需完全对齐官方，可在充电时隐藏百分比

| 电压 | 官方公式 | 本项目充电估算 |
|------|---------|---------------|
| 3.49 V | 9.7% | — |
| 3.75 V | 55.9% | 18% |
| 3.95 V | 82.2% | 55% |
| 4.12 V | 98.3% | 83% |
| 4.15 V | 100% | 88% |

## 补丁 10：电量页脚三态（充电中不显示数值，充满显示黑字「已充满」）

对齐官方设计（`home_battery.c`：充电时 `percent_estimate = -1`，UI 不显示百分比）：

| 状态 | 页脚显示 |
|------|---------|
| 放电 | `电量 ■■■□□ 68%` |
| 充电中 | `电量 充电中`（黄色，无格子、无百分比） |
| 已充满 | `电量 ■■■■■ 100%` + 白底黑字标签 `已充满` |

判定：`charging = 设备上报 battery-charging/usb-connected`；
`full = charging and 电压均值 >= 4.18V` —— 官方用 GPIO1「充满」信号，但 TRMNL 固件不上报该头，
故用电压近似；拔掉充电线后 `charging=false` 自动回到放电三态。

实测：4.15V 充电中 → 只显示「充电中」；≥4.18V → 满格 + 100% + 「已充满」。

### 补丁 10 修订：不要把 usb-connected 当成 charging

首版实现里写成 `charging = battery-charging OR usb-connected`，导致**充满后仍一直显示「充电中」**。
实测数据（2026-11-30）：

| 时间 | 电压 | battery-charging | usb-connected | 真实状态 |
|------|------|------------------|---------------|---------|
| 09:23 | 4.12 | 1 | true | 充电中（CC 阶段） |
| 10:15–10:36 | 4.16 | 0 | true | **已停充，满电平台** |
| 11:41–11:46 | 4.14 | 0 | true | 满电后轻微回落 |

正确判定：

| 条件 | 显示 |
|------|------|
| `battery-charging = 1` | 充电中（黄色，不显示数值） |
| `usb-connected = true` 且 `battery-charging = 0` 且电压 ≥ 4.05 V | **已充满**（满格 + 100% + 白底黑字标签） |
| 其余 | 放电态（格子 + 百分比） |

`state.get_power_state()` 同时返回 `charging` 与 `usb` 两个独立标志，充电状态落盘也改为同时保存两者。

---

## 补丁 11：新增「便利贴」面板（第 4 屏）与四屏循环顺序

### 面板顺序

`services/state.py` 的 `PANEL_MODES` 改为：

```python
PANEL_MODES = ['CalendarPanelPlugin', 'StickyPanelPlugin',
               'CodexPlugin', 'WeatherPanelPlugin']
DEFAULT_MODE_INDEX = 0        # 默认停在日历
```

侧面下键循环：**日历 → 便利贴 → 用量 → 天气 → 日历**（按键防抖 5 秒，与原有逻辑一致）。
非日历屏空闲 20 分钟后仍回落到日历。

### 便利贴的数据与接口

| 文件 | 作用 |
|------|------|
| `services/sticky_store.py` | JSON 存储（`var/sticky_notes.json`），加锁 + 原子写入，排序 = 未完成优先（紧急→重要→普通），已完成沉底 |
| `routes/sticky.py` | `GET/POST /api/sticky`、`PATCH/DELETE /api/sticky/{id}`，变更后触发面板重绘并同步内存缓存 |
| `plugins/panel_sticky.py` | 面板插件，`REFRESH_INTERVAL = 300` |
| `web/sticky.html` | 网页编辑页，挂在 `/web/sticky.html` |

### 版式规则（四色屏约束）

| 紧急度 | 表现 |
|--------|------|
| 紧急 | 红色左条 + 红色文字框线 |
| 重要 | 黄色左条 + 黄色文字框线（黄在白底上偏弱，故用 3px） |
| 普通 | 无条无框 |
| 已完成 | 勾选 + 删除线 + 去掉色条框线，自动沉到列表底部 |

文字**一律黑色**——黄色当文字色在白底上几乎不可见（首版踩过）。
一屏最多 8 条，超出显示「还有 N 项 · 网页端查看」。
