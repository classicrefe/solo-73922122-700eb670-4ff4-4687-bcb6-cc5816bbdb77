# 同传接线规划与剪辑取段

会议试音时, 音控录入**原声语种、现有接线、要锁定的监听源**, 服务算出**每个译席应接哪一路信号**、哪些语种**停供**, 可以直接照着接线。

另外提供**剪辑取段**: 剪辑师沿用同一张原声/译席表, 从最多 4 路会场录音里按节目样点拼出某个语种的一段 WAV —— 换口最少、缺录补静音。

## 接线规则

- 最多录入 **16 个译席**; 各席**输出语种互异**, 并自报能听懂哪些语种;
- 每个供声席**只接一路**自己听得懂的信号; 同一路信号**可供多席**监听;
- 从原声数起, 每路译声**最多经过两席(含发声席)**: 直取原声为一级, 听一级译声为二级, 二级译声不再供别人听;
- **锁定**监听源的译席必须照接并供声; 锁定之间无法同时满足时, **只报冲突**(HTTP 409), 不出方案;
- 优化目标: 先让**供声语种数最多**, 再让**要拆掉的原接线最少**(并列时少改动、少接力)。

## 启动

```bash
docker compose up --build
# 服务监听 http://localhost:8000 , 健康检查 GET /health , 交互文档 /docs
```

本地开发(不用 Docker):

```bash
pip install -r requirements.txt -r requirements-dev.txt
uvicorn app.main:app --reload
pytest                 # 跑关键接线情形的测试
```

## API

### `POST /plan`

请求体:

| 字段 | 说明 |
|---|---|
| `floor_language` | 原声语种 |
| `booths[]` | 译席: `id`、`output_language`(互异)、`understands[]`(能听懂的语种) |
| `existing[]` | 现有接线: `booth` + `source`(现接信号语种, 每席至多一条) |
| `locks[]` | 要锁定的监听源: `booth` + `source`(每席至多一条) |

`source` 用**语种**标识信号: 等于原声语种 = 接原声; 等于某席输出语种 = 接该席输出。

响应(200):

| 字段 | 说明 |
|---|---|
| `assignments[]` | 每席应接的信号: `source_kind`(`floor`/`booth`/`none`)、`source_language`、`source_booth`、`depth`(1=直取原声, 2=听一级译声, 0=未接)、`kept_existing` |
| `supplied_languages` | 供声语种(已最多) |
| `unsupplied_languages` | **停供语种**: 方案中未供声的译席输出语种 |
| `kept_connections` / `removed_connections` | 保留的 / **要拆掉的原接线**(已最少) |
| `summary` | 计数汇总 |

冲突(409): 只报冲突, 不出方案 —— `detail.conflicts[]` 列出每处冲突的译席、锁定源和原因
(听不懂锁定源 / 锁定源不存在 / 源席只能处二级、再供就超两席 / 源席自身被锁成二级 / 不能监听自己输出)。

录入不合法(422): 译席编号或输出语种重复、超过 16 席、输出语种等于原声、接线指向未录入的译席、同一席多条接线。

### `POST /extract` —— 剪辑取段

剪辑师从多路会场录音里拼出某个语种的一段。沿用 `/plan` 的 `floor_language` 与 `booths` 表, 另加:

| 字段 | 说明 |
|---|---|
| `language` | 要抽取的语种: 等于原声语种 = 取原声, 等于某席 `output_language` = 取该席译声 |
| `start_sample` / `end_sample` | 节目样点区间, **含起点、不含终点**, 跨度不超过 120 秒 |
| `ports[]` | 录音口, **最多 4 个**: 每口 `id`、`start_sample`(开录的节目样点号)、同一段的 16 kHz 单声道 PCM16 WAV、`switches[]` 换源记录 |
| `switches[]` | 每口按节目样点列 `{at_sample, source_kind, source_booth?}`: `floor`=接原声, `booth`=接某译席(带 `source_booth`), `disconnected`=断开; **首条记录前视为断开**, 记录顺序不限 |

WAV 的两种提交方式(二选一):

- `multipart/form-data`: `request` 字段放上面的 JSON 文本, 或直接上传 `request.json` 文件
  (curl 的 `-F 'request=@request.json'` 会把 JSON 当文件传, 服务端两种都接受);
  每口用 `wav_file` 指明上传文件名, 文件按该名作为表单文件一起提交(推荐, 适合整段录音);
- `application/json`: 每口用 `wav_base64` 内联 WAV(方便贴小样例)。

`POST /extract?format=wav`(默认)返回 `audio/wav`。取段报告同时写进 WAV 的
`LIST/INFO/ICMT` 注释块(标准元数据, 播放器忽略, Python `wave` 仍可正常读样点),
响应头 `X-Extract-Report`(base64url)也带一份, 报告过大时省略该头。
`?format=json` 则返回 `{report, wav_base64}`。

报告字段:

| 字段 | 说明 |
|---|---|
| `intervals[]` | 目标语种**连续有录音的每个区间**: 起止样点/秒数, `pieces[]` 为实际取用的 `(录音口, 起, 止)` 片段, `port_switches` 为该区间换口次数 |
| `switch_count` | 全部区间的换口次数合计 |
| `missing_intervals[]` | 区间内无人录到目标语种的部分 —— 输出中已补静音 |
| `ports[]` | 每口的开录/结束样点、`recorded_intervals`(本口实际录到目标语种的区间)、`supplied_intervals`(最终被取用的区间)、`supplied_samples` |

取段规则:

- 输出**保持节目时间轴**: 长度恒等于 `end_sample - start_sample`, 后续声音仍在原来的节目样点上, 缺录处补 0 静音;
- 实际录到目标语种的样点**全部纳入**: 只要某口在该样点录到了目标语种, 输出该处就有声(多口重叠时只取一口, 不混音);
- 在目标语种连续有录音的每个区间里, **换口次数最少**(等价于用最少的录音片段覆盖该区间, 按"最远可达"贪心即最优);
- 录音超过 120 秒、非 16 kHz/单声道/PCM16、超过 4 口、区间超过 120 秒、换源记录指向未录入的译席等均返回 422。

## 可试用的请求

启动服务后直接执行(`examples/` 目录已附请求体):

```bash
# 1) 基本方案: A 直取原声出英语, B 听 A 出法语; D 只听得懂法语(二级信号) -> 韩语停供
curl -s -X POST http://localhost:8000/plan -H 'Content-Type: application/json' \
  -d @examples/01_basic.json | python3 -m json.tool

# 2) 锁定照接: B 被锁定听 A 的英语, 必须照接并供声
curl -s -X POST http://localhost:8000/plan -H 'Content-Type: application/json' \
  -d @examples/02_locked.json | python3 -m json.tool

# 3) 锁定冲突: D 被锁定听 B 的法语, 但 B 听不懂原声、法语必是二级译声 -> 409 只报冲突
curl -s -X POST http://localhost:8000/plan -H 'Content-Type: application/json' \
  -d @examples/03_conflict.json | python3 -m json.tool
```

### 跨口取段演示(含换口与缺录)

`examples/extract_demo.py` 现场生成 3 路 16 kHz 单声道 PCM16 录音, 调 `/extract` 取
`ja` 的 `[0, 96000)`(0~6 秒), 并把结果 WAV 落盘、打印报告。演示时间线:

| 录音口 | 开录样点 | 录音内容(接什么) |
|---|---|---|
| `hall-1` | 0 | 0~16000 接原声 ja, 16000~48000 接译席 A(en) |
| `hall-2` | 32000 | 32000~40000 接译席 B(fr), 40000~76000 接原声 ja, 76000 起断开(录到 80000) |
| `hall-3` | 70000 | 70000~96000 接原声 ja |

预期结果: `hall-1` 供 0~16000, **16000~40000 缺录补静音**, `hall-2` 供 40000~76000,
`hall-3` 供 76000~96000; 连续区间 40000~96000 内只换口 1 次(合计 `switch_count = 1`)。

```bash
# Docker Compose 一条命令跑演示(先生成演示音频, 再取段, WAV 落到宿主机 ./demo-out/)
docker compose up --build -d
docker compose --profile demo run --rm extract-demo
# 结果: ./demo-out/extract-ja.wav

# 本机直接跑(服务已在 8000 监听):
python3 examples/extract_demo.py --base-url http://localhost:8000
# 只生成演示音频与 request.json, 不调接口:
python3 examples/extract_demo.py --prepare-only
```

`examples/04_extract/` 已附同一套演示素材(3 段 WAV + `request.json`), 也可直接用 curl 试:

```bash
cd examples/04_extract
curl -s -X POST 'http://localhost:8000/extract?format=wav' \
  -F 'request=@request.json;type=application/json' \
  -F 'hall-1.wav=@hall-1.wav;type=audio/wav' \
  -F 'hall-2.wav=@hall-2.wav;type=audio/wav' \
  -F 'hall-3.wav=@hall-3.wav;type=audio/wav' \
  -o extract-ja.wav -D -
# 报告在 WAV 的 LIST/INFO/ICMT 元数据里, 也在响应头 X-Extract-Report(base64url)
```

手写一个纯 JSON 的小例子(单口、单条接原声记录):

```bash
curl -s -X POST 'http://localhost:8000/extract?format=json' \
  -H 'Content-Type: application/json' -d '{
  "floor_language": "ja",
  "booths": [{"id": "A", "output_language": "en", "understands": ["ja"]}],
  "language": "ja",
  "start_sample": 0,
  "end_sample": 16000,
  "ports": [{
    "id": "hall-1",
    "start_sample": 0,
    "switches": [{"at_sample": 0, "source_kind": "floor"}],
    "wav_base64": "<16 kHz 单声道 PCM16 WAV 的 base64>"
  }]
}' | python3 -m json.tool
```

## 目录结构

```
app/main.py      FastAPI 入口(POST /plan、POST /extract、GET /health)
app/models.py    录入模型与校验(16 席上限、输出语种互异、4 口上限、换源记录等)
app/solver.py    接线求解器: 供声最多 -> 拆线最少(枚举降级组合取最优)
app/extract.py   取段核心: 换源记录投影到节目样点、最远可达贪心换口最少、缺录补静音
app/audio.py     WAV 严格校验(16 kHz/单声道/PCM16/≤120 s)与带报告元数据的封装
tests/           接线与取段的单元测试 / API 测试(含暴力枚举对照最优性)
examples/        可直接 POST 的接线请求体、取段演示脚本与 examples/04_extract/ 素材
Dockerfile / docker-compose.yml(含 profiles: demo 的取段演示服务)
```
