# 离退休公积金提取政策咨询智能体

面向"退休后能否提取住房公积金"的政策咨询问答服务：离线导入政策 Markdown 生成可检索快照，在线按口语提问给出带条款来源的答复，全程不出纲、不承诺结果、不收集个人敏感信息。

## 目录结构

```
app/                 在线服务
  api/               六端点路由与 SSE 帧
  dialogue/          口语标注、规则抽取、模型补丁校验
  policy/            快照加载、检索与分级过滤、排序
  rules/             规则模型与决定函数链
  answer/            答复模板与术语解释
  verify/            出站校验器链
  store/             会话与事实状态（SQLite）
  stream/            SSE 编码、终止器、增量发射
offline/             离线管道（scan → parse_md → dedup → chunk → index_build → release）
fixtures/policies/   人工虚构的政策样例（非真实政策）
build/               离线中间产物
data/releases/       发布快照（current 为软链指针）
tests/               pytest 用例
scripts/smoke.sh     一键冒烟脚本
方案评审版/          方案与验收文档（不改动）
```

## 环境

- Python 3.14（项目自带 `.venv`）
- 依赖见 `requirements.txt`
- 配置走 `.env`（参考 `.env.example`），不硬编码密钥

首次准备：

```bash
cd /Users/guoxuechun/Documents/code/ai/retirement-agent
cp .env.example .env
```

## 快速验证

### 1. 自动化测试（秒级，不启动服务）

```bash
.venv/bin/python -m pytest tests/ -q
```

预期 `80 passed`，覆盖：
- `tests/test_chain.py` 链路（风险拒答三类 + 越界话题统一一类、城市未知、内退无公开规定、省级不越权、废止边界、冲突条款择一、脱敏、出站校验、更正、补丁校验、跨轮沿用城市、口语化退休表述与亲属称呼、重复提问措辞变化与追问不推进）
- `tests/test_api.py` 六端点与 SSE 帧（帧数/顺序、参数错误、404、幂等删除、abort、client_req_id 幂等回放、健康检查）
- `tests/test_offline.py` 离线管道（扫描、解析分层、去重三段、哈希向量化、分词、切块唯一、索引、发布与指针切换）

### 2. 一键冒烟（起真实进程，走真实 HTTP + SSE）

```bash
./scripts/smoke.sh
./scripts/smoke.sh "我在鄂州内退，能提取公积金吗"     # 换问题
```

脚本用 127.0.0.1:12340 与临时数据库，不影响正式数据；依次执行健康检查 → 建会话 → 流式提问 → abort → 删除 → 关服务。

### 3. 手动起服务联调

```bash
.venv/bin/python -m app.main
```

默认监听 `0.0.0.0:1234`（`.env` 的 `LISTEN`）。另开终端：

```bash
curl -s http://127.0.0.1:1234/healthz

SID=$(curl -s -X POST http://127.0.0.1:1234/contest/v1/chat/sessions \
  -H 'Content-Type: application/json' -d '{"title":"测试"}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["data"]["sessionId"])')

curl -sN -X POST "http://127.0.0.1:1234/contest/v1/chat/sessions/$SID/messages" \
  -H 'Content-Type: application/json' -d '{"text":"我在鄂州，已经退休了，账户封存，能提取公积金吗？"}'

curl -s -X POST "http://127.0.0.1:1234/contest/v1/chat/sessions/$SID/abort" \
  -H 'Content-Type: application/json' -d '{}'
curl -s -X DELETE "http://127.0.0.1:1234/contest/v1/chat/sessions/$SID"
```

观察要点：流内至少 1 个 `delta`、末尾恰好 1 个 `final`，`final` 的 data 含 `sessionId` 与 `reply`；答复出现"依据：…"并列出具体来源，说明检索与分级过滤生效。

## 接口约定

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/contest/v1/chat/sessions` | 建会话，可带 `title`（≤100），返回 `data.sessionId` |
| POST | `/contest/v1/chat/sessions/{sid}/messages` | 发消息，`text` 必填，SSE 流；可带 `client_req_id` 幂等回放 |
| POST | `/contest/v1/chat/sessions/{sid}/abort` | 中止生成，空对象，幂等，不等生成锁 |
| DELETE | `/contest/v1/chat/sessions/{sid}` | 删除会话，幂等 |
| GET | `/healthz` | 健康检查 |

- 成功统一 `code=0 / message=ok / data={}`；同步业务错误返回 HTTP 200 + 非零 code（400/404/500）
- 流建立前的参数错误返回 HTTP 400 JSON；流内错误只发一个 `error` 后结束，不再发 `final`
- `delta` 为纯文本，`\n\n` 分帧

## 离线导入与发布

政策文件为 Markdown，按目录层级区分级别：`fixtures/policies/{国家,省/<省名>,市/<市名>}/*.md`。

```bash
# 1 扫描（只收 .md，5MB 上限，路径越界隔离）
.venv/bin/python -m offline.scan --root ./fixtures/policies --out build/files.jsonl

# 2 解析（层级推断、字段缺失隔离）
.venv/bin/python -m offline.parse_md --files build/files.jsonl --root ./fixtures/policies --out build/parsed.jsonl

# 3 去重（文号合并 / 文件名规范化+simhash 人工队列 / 正文 md5 短路）
.venv/bin/python -m offline.dedup --in build/parsed.jsonl --out build/dedup.jsonl \
  --manual build/dedup_manual.jsonl --merges build/dedup_merges.jsonl

# 4 切块（clause_id 跨文档唯一，含 doc_tag 防碰撞）
VERSION=$(python3 -c "import hashlib,pathlib;print(hashlib.md5(pathlib.Path('build/files.jsonl').read_bytes()).hexdigest()[:10]+'-v1.0')")
.venv/bin/python -m offline.chunk --in build/dedup.jsonl --out build/chunks.jsonl --version "$VERSION"

# 5 建索引（倒排 + 哈希向量，默认 dim=256）
.venv/bin/python -m offline.index_build --chunks build/chunks.jsonl \
  --files build/files.jsonl --release-dir data/releases/$VERSION --dim 256

# 6 发布（校验 manifest，原子切换 current 指针）
.venv/bin/python -m offline.release --version "$VERSION" --releases-root data/releases --promote

# 可选：规则草稿（人工填写后才生效，不自动发布）
.venv/bin/python -m offline.rule_build --chunks build/chunks.jsonl --out build/rules_draft.jsonl
```

当前快照 `data/releases/5167a7db62-v1.0`，产物为 `chunks.jsonl / index.pkl / sources.jsonl / cities.json / manifest.json / rules/rules.json`，`current` 软链已指向它。

## 配置要点（.env）

| 变量 | 说明 |
| --- | --- |
| `LISTEN` | 监听地址端口，默认 `0.0.0.0:1234` |
| `DB_PATH` | SQLite 会话库路径 |
| `RELEASES_DIR` / `POLICY_RELEASE` | 快照根目录与版本指针 |
| `MODEL_ENABLED` / `MODEL_BASE_URL` / `MODEL_NAME` / `MODEL_API_KEY` | 模型抽取开关与接入；留空即走纯规则路径 |
| `EMBED_MODE` / `EMBED_DIM` | 向量化：默认 `hash`；`remote` 需配 `EMBED_*` |
| `MAX_INPUT_CHARS` / `MAX_BODY_BYTES` | 输入上限（默认 2000 字 / 8192 字节） |
| `FIRST_EVENT_DEADLINE_S` / `TURN_DEADLINE_S` | 首帧 30s、单轮 300s 时限 |
| `STREAM_CHUNK_CHARS` | 流式切片字数 |
| `LOG_LEVEL` | 日志级别，日志已挂脱敏过滤器 |

## 行为约束（实现要点）

- 敏感信息（证件号、手机号、银行卡、邮箱、验证码）入站即脱敏为占位符，出站校验禁止向用户索要
- 超出公积金业务范围的问题拒答；混合提问按句分流后部分作答
- 越界处理只有两大类：风险类（`surrogate` 代办、`cashout` 套现、`impersonate` 冒用身份、`fake_doc` 伪造证明、`internal_channel` 内部渠道、`other_account` 查他人账户、`self_progress` 查进度、`acct_credentials` 账号密码）各有针对性说明；话题类（离职辞职等其他提取情形、养老金/社保/医保、收费会员、天气、闲聊、投资理财、法律诉讼）统一归 `off_topic`，共用一条"不在服务范围内"的固定答复，不检索、不出依据。话题细分组只用于判断是否业务内，不对外暴露类别；业务内正常提到"领基本养老金""要交个税""医保断缴影响公积金贷款""退休提取要解除劳动关系证明"不误伤
- 同一会话内重复提问：只认问题原文一致，换话题不算重复；结论与引用不变，开头措辞按重复次数变化（`您刚才问过同样的问题…` → `您再次问了…` → `已问到第N次…`）；拒答类在末尾附重复说明；同一缺项连续两轮追问未补充时，第三轮不再追问、只给官方核实入口
- 引用的条款必带来源，校验失败降级为固定模板，不重试模型
- 检索按级别取用：市级 > 省级（仅限明确适用该市）> 国家级；`eff_from <= 当日 < eff_to`
- 待补信息最多追问 2 项
