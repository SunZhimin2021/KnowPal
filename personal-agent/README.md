# 个人助理（方案 B · Mac 主控 + Jetson 推理）

Mac 上跑编排、记忆、检索；Jetson 上跑模型。手机、笔记本都只是前端。

```
手机 / 笔记本 / 桌面
        │  Tailscale
        ▼
   Mac mini :8080        ← 这个仓库跑在这里
   ├─ FastAPI 编排
   ├─ Postgres + pgvector（记忆 + 索引）
   ├─ memory/profile.yaml（画像）
   └─ 转发 → Jetson :11434（Ollama：LLM + bge-m3）
```

**先看这一句**：这套东西的定位是"能用的最小闭环"——能问答、能引用你的资料、记得住你。复杂任务（改文件、跑命令）是可选的 DSH 分支，默认关着。第一晚先把闭环跑通，别一上来就全开。

---

## 数据在哪

**存只在 Mac，算要过 Jetson。**

| 数据 | 落在哪 | 是否持久 |
|---|---|---|
| 原始文件 `corpus/` | Mac 磁盘 | 是 |
| 资料库原件 `library/`（按分类/编号归档） | Mac 磁盘 | 是 |
| 上传暂存 `uploads/` | Mac 磁盘 | 处理完自动清空 |
| 分块文本 | Mac（Postgres 的 `chunks` 表） | 是 |
| 向量（embedding） | Mac（Postgres） | 是 |
| 画像 `memory/profile.yaml` | Mac 磁盘 | 是 |
| 对话记录（episodes） | Mac（Postgres） | 是 |
| 任务队列 / 文档元数据 | Mac（Postgres） | 是 |
| **发去 Jetson 的东西** | 只在内存里过一遍 | **不落盘** |

实际跨网络传的内容只有三类：

- **入库时**：每个分块的纯文本 → Jetson（为了算 embedding）
- **提问时**：你的问题 → Jetson
- **回答前**：命中的分块 + 画像 + 最近 6 轮对话 → Jetson（拼成 prompt）

Jetson 上的 Ollama 默认不把 prompt 写盘，算完就没了。只要你不给它开 `OLLAMA_DEBUG`、不在前面挂日志代理，它就是一个不说话的算力节点。

### 这对分级意味着什么

你的"本地模型"现在是**局域网里的另一台机器**，不是同一台：

- "能不能外发到公网大模型"——分级仍然有效，Jetson 不出内网
- "敏感内容只能留在本机"——**这条不成立**，敏感内容同样会进 Jetson 的内存

真要隔离，只有三条路：在 Mac 上跑个小模型（16 G 会很难受）、把 Jetson 划进信任边界（多数人这么选）、或者按分级拒绝把某些文档送去索引。

### 一个诚实的提醒

`docs.tier` 这个字段现在**只是标记，没有执行**——代码不会因为 `tier=sensitive` 就拦住它去 embedding，也不会拦住它进上下文。要真正执行，得在入库和检索两处加判断。

### 所以备份很简单

只需要三样，全在 Mac 上：`memory/`、`corpus/`、`pg_dump`。Jetson 死了不影响任何数据。

---

## 0. 部署前，先在 Jetson 上确认三件事

在你 Mac 的终端里跑（把 IP 换成 Jetson 的）：

```bash
# 1) Ollama 活着
curl -s http://192.168.1.50:11434/api/tags | python3 -m json.tool

# 2) 聊天模型在
curl -s http://192.168.1.50:11434/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen3:14b","messages":[{"role":"user","content":"你好"}],"stream":false}' \
  | python3 -m json.tool

# 3) embedding 模型在，维度是 1024
curl -s http://192.168.1.50:11434/v1/embeddings \
  -H 'Content-Type: application/json' \
  -d '{"model":"bge-m3","input":["测试"]}' \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print("dim =", len(d["data"][0]["embedding"]))'
```

三件事都对上再往下走。**第 3 步打印的不是 1024，就把 `.env` 里的 `EMBED_DIM` 改成实际值。**

---

## 1. 部署（5 分钟）

```bash
cd personal-agent
bash scripts/bootstrap.sh
```

脚本会：生成 `.env`（随机 token）→ 问你 Jetson 地址和模型名 → 建目录 → `docker compose up -d --build` → 等健康检查通过。

看到 `✓ 就绪` 就好了。**把打印出来的 `API_TOKEN` 存到密码管理器里**，手机和笔记本都要用。

> 没装 Docker？`brew install orbstack`。别用 Docker Desktop，OrbStack 更轻、启动更快。

---

## 2. 自检（30 秒）

```bash
bash scripts/smoke.sh
```

三步输出，重点看两个数：

| 检查 | 期望 |
|---|---|
| `embed.dim` | 1024（不是就改 `EMBED_DIM`） |
| `embed.ms` | 50–500 ms（第一次可能慢，之后靠 `KEEP_ALIVE=-1` 缓存） |
| `chat.ms` | 2–10 秒（Jetson 上 14B 的正常水平） |

`ask` 那一步如果 503，报错信息会直接告诉你是 embedding 还是 chat 挂了。

---

## 3. 填画像（第一次一定要做）

`memory/profile.yaml` 里现在全是占位符。**这一步别跳过**——画像空了，它就只是个普通聊天机器人。

编辑这个文件，填上：身份、你的特征、偏好、当前目标、红线。改完**立即生效**，不用重启。

验证：

```bash
curl -s http://127.0.0.1:8080/profile -H "Authorization: Bearer $API_TOKEN" | python3 -m json.tool
```

或者用命令行：

```bash
export API_TOKEN=<你的token>
python3 clients/cli.py profile
```

---

## 4. 导入第一批资料

```bash
export PA_TOKEN=<你的token>
python3 clients/cli.py upload ~/Documents/某某报告.pdf
python3 clients/cli.py status 1      # 看进度：queued → running → done
python3 clients/cli.py docs          # 列出已入库的
```

支持 PDF / Word(.docx) / Markdown / txt。PDF 是扫描件会失败（`pypdf` 抽不出文字），那种先 OCR。

**建议第一批就导 3–5 份最常用的**，别一次全导——先验证检索质量，再决定要不要洗数据。

入库后问一句试试：

```bash
python3 clients/cli.py ask "我传的那份报告里，核心结论是什么"
```

回答下面应该出现 `[1] 文件名 p.12` 这样的引用。**没有引用 = 检索没命中**，这时候别怀疑模型，去查检索。

---

## 4b. 资料整理 / 资料浏览（Web 界面）

浏览器打开 `http://127.0.0.1:8080`，左侧有两个新页面。

### 资料整理

点「选择目录」或「选择文件」→「开始上传」。

- 文件**先落到临时目录**（默认 `uploads/`），接口立刻返回，**不会卡住浏览器**
- worker 在后台逐份处理：抽开头文本 → 判断三类（论文 / 方案·白皮书 / 标准规范）+ 语言 → 抽中英文名 → 生成摘要、要点、标签 → 配中译稿 → 搬到永久目录（默认 `library/`）→ 分块 embedding 入库
- 进度条会显示"第几份 / 共几份、正在处理哪个文件"，处理完列出每份的编号和分类
- 内容完全相同的文件会跳过（按 sha256 判重）；上次失败的可以原样重传，会自动清掉失败记录再来一次

分类优先用模型判断；模型不可用时退回关键词启发式，不会因为 Jetson 挂了就整批失败。

> 单批最多约 1000 个文件（Starlette 的 multipart 上限）。整个资料库更大就分几次传。

### 资料浏览

列表字段：**编号 / 中文名 / 英文名 / 分类 / 标签 / 语言 / 页数 / 译文 / 状态**。

- 中文名、英文名只从文档里真实出现的标题抄；没有就留空（列表里显示「—」，副标题位置显示原文件名），不编造
- 「译文」列显示「有」= 库里找到了另一语言版本并配对成功（同名、同标准号、或文件名英文词相同才配，宁缺勿滥）
- 点任意一行进入文档：**原文**（PDF 内嵌预览 / 文本直接显示）、**和文档对话**、**历史对话**、**编辑信息**

和文档对话时只检索这一份文档，回答带页码引用；每次问完的对话都会存下来，「历史对话」里随时翻。

### 可配置项

`.env` 里：

```bash
UPLOAD_TEMP_DIR=/data/uploads   # 临时目录（容器内路径）
DOCS_DIR=/data/library          # 永久目录
MAX_UPLOAD_MB=2048              # 单次上传总量上限
```

`docker-compose.yml` 把这两个容器路径分别挂到宿主机的 `./uploads` 和 `./library`。想放到别的磁盘，改 compose 里冒号左边就行，不用动代码。

### 一行自检

```bash
bash scripts/db_selftest.sh     # 可选：先在临时库验证建表 + 查询，不碰正式库
bash scripts/test_docmeta.py    # 纯函数单测，秒级
bash scripts/smoke_library.sh   # 端到端：上传 → 处理 → 列表 → 对话 → 历史
```

`smoke_library.sh` 会真实写入 2 份测试文档（中文标准 + 英文论文）。不想留就删掉那两条。

### 接口一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/library/upload` | 多文件/目录上传，落临时目录并建后台任务，立即返回 `job_id` |
| GET | `/jobs/{id}` | 任务状态 + `progress`（含已完成数量、当前文件） |
| GET | `/library/docs` | 列表，支持 `q` / `category` / `tag` / `status` 过滤 |
| GET | `/library/docs/{id}` | 详情（含摘要、要点、分析结果） |
| PATCH | `/library/docs/{id}` | 改分类、中英文名、标签 |
| GET | `/library/docs/{id}/file` | 原文（PDF 内嵌预览用） |
| GET | `/library/docs/{id}/text` | 纯文本版（docx / txt / md 预览用） |
| POST | `/library/docs/{id}/chat` | 和这份文档对话，`thread_id` 为空则新建 |
| GET | `/library/docs/{id}/threads` | 这份文档的历史对话列表 |
| GET | `/library/threads/{id}` | 某条对话的全部消息 |
| DELETE | `/library/threads/{id}` | 删掉一条对话 |
| GET | `/voice` | 语音模式页面（点一下说话） |
| POST | `/voice/asr` | 请求体是 16k 单声道 WAV，回识别文字 |
| POST | `/voice/tts` | `{text, voice}` → WAV 音频 |
| GET | `/voice/voices` | 宿主机上有哪些朗读音色 |
| GET | `/voice/health` | 语音服务在不在（比翻 `/health` 好定位） |
| GET | `/tools` | 当前可用的工具 + MCP 服务器状态 |
| POST | `/tools/call` | 手工调一个工具（`{name, args}`），验证用 |
| POST | `/mcp/reload` | 重新读 `mcp_servers.json` 并重连 |
| GET | `/mcp/config` | `mcp_servers.json` 原文（工具页编辑器用） |
| PUT | `/mcp/config` | 保存配置（先校验 JSON）并重连 |
| GET | `/skills` | 技能清单 + 解析错误 |
| POST | `/skills/import` | 导入技能（zip 或目录） |
| POST | `/skills/{name}/toggle` | 启用 / 停用技能 |

---

## 5. 手机访问

最稳的方式是 Tailscale，不开公网端口：

```bash
brew install --cask tailscale        # Mac 上
# 手机装 Tailscale，登录同一个账号

tailscale serve --bg http://127.0.0.1:8080   # 在 Mac 上执行
```

它会打印一个 `https://mac-mini.xxx.ts.net` 的地址，手机浏览器打开就是聊天界面。**必须是 https**，否则麦克风和 PWA 装不上。

首次打开在右上角填 `API_TOKEN`，存在 localStorage 里。加到主屏幕就是一个 App。

---

## 5b. 语音：插上免提音箱就能说话

Jabra Speak 510 这类"免提音箱"插上就是一块普通声卡，不需要驱动。助理缺的是**耳朵和嘴**，
这里补上：识别在本机跑，朗读用 macOS 自带的 `say`，音频不出局域网。

```
Jabra ──USB──> Chrome(/voice) ──> api 容器 ──> 宿主机 voice 服务(8081)
                    ↑                                  ├─ faster-whisper：听
                    └──────── 回答文字 ←────────────────┤
                                                       └─ say：说
```

识别模型不能塞进 api 镜像（1.5G，且要跑在 Apple 芯片上），所以它是宿主机上一个独立进程，
api 通过 `host.docker.internal:8081` 转发。换机器时只改 `VOICE_ASR_URL`。

### 装（一次性，约 5 分钟，其中 3 分钟在下模型）

```bash
bash scripts/install_voice.sh          # 建 venv、装 faster-whisper、下模型、开机自启
echo 'VOICE_ASR_URL=http://host.docker.internal:8081' >> .env
docker compose up -d api
```

模型 1.5G，从 `hf-mirror.com` 用 curl 下（国内直连 HuggingFace 不通；而且
python 的 TLS 握手会被 hf-mirror 断掉，只有 curl 能下——这就是
`fetch_voice_model.sh` 用 curl 的原因）。

### 用

1. 插上 Jabra。`python voice/audio_device.py` 看设备名——**注意别让向日葵这类虚拟声卡
   占着默认输入**，否则录到的是远程桌面那路音频。
2. 把默认输入输出切过去（不用装 SwitchAudioSource，脚本直接调 CoreAudio）：
   ```bash
   .venv/bin/python voice/audio_device.py --input Jabra --output Jabra
   ```
3. 打开 `http://127.0.0.1:8080`，**就在对话界面里**：输入框左边的麦克风按钮点一下开始说，
   停顿 1 秒自动发送；右边那个喇叭按钮决定打字提问时要不要也念出来。
   「语音」折叠栏里可以选麦克风和音色。

语音是对话页的一部分，不单开窗口。`/voice` 那个独立页面是给会议室大屏/kiosk 留的
（一个大按钮，全屏用），日常不需要它；想开机自动全屏就 `bash scripts/install_kiosk.sh`。

### 实测延迟（M4，5.8 秒问句）

| 环节 | 耗时 | 说明 |
|---|---|---|
| 识别 | 1.6s | large-v3-turbo + Metal(MPS) + 贪心解码 |
| 检索+模型 | 2～8s | 取决于回答长度，qwen3-no-think 在 Jetson 上 |
| 朗读 | 0.6s | `say` 合成一整段，长回答按句切会更快出声 |

同一个模型换个后端差别很大：CPU+int8+beam5 要 4.4s，MPS+beam1 只要 1.6s。
`ASR_DEVICE=mps` 是默认值，加载失败会自动退回 CPU。

### 调

| 环境变量 | 默认 | 作用 |
|---|---|---|
| `VOICE_ASR_URL` | 空（关闭语音） | 识别服务地址，容器里要写 `host.docker.internal` |
| `ASR_MODEL` | `large-v3-turbo` | 换 `medium`/`small` 更快但术语准确率会降 |
| `ASR_DEVICE` | `mps` | 换 `cpu` 时 `ASR_COMPUTE` 建议 `float32` |
| `ASR_BEAM` | `1` | 调到 5 更准一些，慢一倍 |

单人使用建议保持默认。会议室多人、有回声的环境，`large-v3-turbo` 仍然比 `medium` 稳。

### 排错

| 现象 | 原因 | 处理 |
|---|---|---|
| 页面说"识别服务连不上" | 宿主机服务没起来 | `curl 127.0.0.1:8081/health`；`launchctl kickstart -k gui/$(id -u)/com.personal-agent.asr` |
| 识别出来的都是乱码/空 | 默认麦克风是虚拟声卡 | `audio_device.py --input Jabra` |
| 声音从 Mac 小喇叭出 | 默认输出没切 | `audio_device.py --output Jabra` |
| 一直"正在初始化" | 麦克风授权框没人点 | 点一下中间按钮；kiosk 脚本里有 `--use-fake-ui-for-media-stream` 关掉弹窗 |
| `say 合成失败` | 音色名字不对（含空格要整个传） | `curl 127.0.0.1:8081/voices` 看准确名字 |

---

## 5c. 工具调用与 MCP

模型不再只是"检索 + 说话"，它可以**要工具**：先调用，拿到结果再回答。
工具分两类：

| 来源 | 例子 | 怎么来的 |
|---|---|---|
| 内置 | `now` `search_library` `recent_docs` `fetch_url` | 写在 `app/tools.py` 里，跟容器一起发布 |
| MCP | 任何实现了 MCP 的服务器 | 配在 `mcp_servers.json`，容器里 spawn 或 HTTP 连过去 |

```
用户提问 ─> 模型(带 tools) ─┬─ 直接回答 ─> 结束
                            └─ tool_calls ─> 执行 ─> 结果回填 ─> 再问（最多 TOOL_MAX_STEPS 轮）
```

界面上每次工具调用都会显示成一条可展开的"用了 N 个工具"，点开能看到参数、耗时和它到底返回了什么——
这句话是**查过资料库**还是**模型自己编的**，一眼就能分辨。

### 内置工具

| 工具 | 干什么 | 什么时候会被叫 |
|---|---|---|
| `now` | 当前日期时间（含星期） | "现在几点""今天周几" |
| `search_library` | 语义检索资料库，返回片段 + 文档标题/编号/页码 | "我的资料里有没有零信任的标准" |
| `recent_docs` | 最近入库的文档列表 | "我最近上传了什么" |
| `fetch_url` | 读一个网页/接口的正文 | "看看这个链接讲了什么" |

关掉工具总开关（`TOOLS_ENABLED=false`）就完全回到以前的行为，模型不会收到 `tools` 字段。

### 接 MCP 服务器

配置在仓库根目录的 `mcp_servers.json`，格式和 Claude Desktop / Cursor 的 `mcpServers` 一样，
复制粘贴过来即可，另外多认三个字段：`enabled`（默认 true）、`timeout`、`allowedTools`（只暴露其中几个）。

```json
{
  "mcpServers": {
    "demo": {
      "command": "python",
      "args": ["/app/mcp/example_server.py"]
    },
    "mac-host": {
      "url": "http://host.docker.internal:8097/mcp"
    }
  }
}
```

- **stdio**（有 `command`）：容器里拉起子进程。镜像里装了 `uv`，所以可以直接写
  `{"command": "uvx", "args": ["mcp-server-fetch"]}` 跑现成的 Python 服务器（首次会从 PyPI 下载，之后走 `uv-cache` 卷）。
- **HTTP**（有 `url`）：`streamable HTTP` 传输，JSON 和 SSE 两种回包都支持。
  跑在 Mac 宿主机上的服务器，容器里用 `host.docker.internal:端口` 访问。

> 镜像里**没有 node / npx**（体积和墙内下载都不划算），所以
> `npx @modelcontextprotocol/server-xxx` 这类服务器不能在容器里直接跑。三条路：
> ① 找同功能的 Python 版用 `uvx` 跑；② 把 node 型服务器跑在 Mac 上，用 HTTP 连；
> ③ 自己在 Dockerfile 里加 `apt-get install -y nodejs npm`。

改完配置不用重启容器：

```bash
curl -X POST -H "Authorization: Bearer $API_TOKEN" http://127.0.0.1:8080/mcp/reload
```

也可以在网页「工具」页最下面直接编辑 `mcp_servers.json`（保存时会先校验 JSON，再写盘重连）；
加一个服务器不用去终端。

然后打开网页的「工具」页，能看到每个服务器的连接状态、协议版本、暴露了哪些工具。
无参数的工具旁边有「试一下」，不用麻烦模型。

先验证链路是否通：

```bash
# 把 demo 的 enabled 改成 true，然后
docker compose exec -T api python scripts/test_mcp.py   # 19 项自检：两种传输、过滤、错误、重载
```

### 排错

| 现象 | 原因 | 处理 |
|---|---|---|
| 工具页里服务器显示"未连接" | 命令不存在 / 端口不通 | 看 `docker compose logs api` 里 `MCP xxx 连接失败`，那里带着 stderr 尾巴 |
| 报"找不到可执行文件 npx" | 镜像没装 node | 换 `uvx` 的 Python 版，或把服务器跑在 Mac 上用 HTTP 连 |
| 连上了但工具是空的 | 没实现 `tools/list`，或 `allowedTools` 全过滤了 | 页面上有同样的提示；`curl /tools` 看 `servers[].tools` |
| 模型从不调用工具 | 走的模型不支持 function calling | `/tools` 里 `enabled` 是 true 才说明工具送出去了；换个支持 tools 的模型 |
| 调用了但答非所问 | 工具返回内容太长被截断 | 调 `TOOL_MAX_OUTPUT`（默认 4000 字） |
| 每轮都要工具、收不住 | 小模型 + 工具太多 | 调小 `TOOL_MAX_STEPS`（默认 4），或减少 `allowedTools` |

**安全边界**：MCP 服务器就是能执行命令的进程，`mcp_servers.json` 等于一份代码执行清单。
不要把写权限交给别人，也不要配来路不明的 `url`。`fetch_url` 能访问内网地址，
所以端口依旧不能映射到公网（和 `API_TOKEN` 那条注意事项是一回事）。

---

## 5d. 技能：按需加载的操作手册

工具让模型"能动手"，技能让它"知道该怎么做"。一个技能就是一个目录：

```
skills/doc-brief/
├── SKILL.md            ← 必需：frontmatter + 正文（模型加载后照做的流程）
└── scripts/outline.py  ← 可选：自带的脚本 / 模板 / 参考资料
```

```markdown
---
name: doc-brief
description: 把一份文档整理成结构化速读笔记。用户说"速读""简报""要点"时用。
allowed-tools: [search_library]
---
# 资料速读
1. 先确定是哪一份文档…
2. 用 search_library 取原文…
3. 按 结论/要点/风险 三段输出…
```

格式和 Claude / DSH 的技能一致，**拷进来就能用**。

### 为什么叫"按需"

10 个技能、每个正文 2000 字，全塞进提示词就是两万字，还没开口就把窗口占满了。所以：

| 阶段 | 模型看到什么 | 成本 |
|---|---|---|
| 平时 | 只有 `name` + 一句 `description`（系统提示末尾） | 每个技能约 30 token |
| 任务对得上 | 先调 `use_skill` 拿正文 | 一次工具调用，约 1s |
| 需要附件 | `use_skill(name=..., file="scripts/xxx.py")` | 同上 |

### 导入 / 新建 / 编辑

网页「技能」页，四件事都能做：

| 做什么 | 怎么用 |
|---|---|
| **导入** | 「导入 zip」选一个 `.zip`（一个或多个技能）、「导入目录」直接选技能目录、或者把 zip / `SKILL.md` / 整个目录**拖到虚线上** |
| **新建** | 「＋ 新建技能」填名字 + 一句话说明，自动生成骨架并打开编辑器 |
| **编辑** | 每行的「编辑」按钮：整份 `SKILL.md`（含 frontmatter）在一个文本框里改，保存后立刻生效——下一次提问就用新的说明，不用重启 |
| **停用 / 删除** | 复选框停用（只是从提示词清单里拿掉，目录留着）；删除会真的删目录 |

改名也可以：在 frontmatter 里改 `name` 再保存，目录会跟着改名；重名会直接报错。
坏内容（YAML 写坏、没有正文）**不会写盘**，保存时会当场提示。

也可以手工放：`cp -r 某个技能 ~/apps/personal-agent/skills/`，刷新页面就有（写权限在宿主机上）。

```bash
curl -s -X POST -H "Authorization: Bearer $API_TOKEN" \
     -F "files=@meeting-notes.zip" http://127.0.0.1:8080/skills/import

curl -s -X POST -H "Authorization: Bearer $API_TOKEN" -H 'Content-Type: application/json' \
     -d '{"name":"weekly-report","description":"周五把本周资料整理成周报"}' \
     http://127.0.0.1:8080/skills
```

### 自带脚本（默认关闭）

技能里可以放 `.py / .sh / .js`，由 `run_skill_script` 执行。这条链路默认是关的——
**打开它等于允许任何能上传技能的人在容器里执行任意命令**：

```bash
# .env: SKILLS_ALLOW_EXEC=true
docker compose up -d api
```

### 一个坑：技能段必须放在提示词最后

同一个问题（"帮我速读一下 #0015"），技能段放在工具段**前面**时，模型直接调 `search_library`、
根本不加载技能；挪到系统提示**最后**，它就会老老实实先 `use_skill`。8B 的模型对靠后的内容
注意力明显更强。另外在用户消息末尾补一句"如果对得上某个技能，第一个动作必须是 use_skill"，
命中率还能再上一层（实测 6 个问题的 A/B 里，这是唯一有区别的一项）。

### 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/skills` | 全部技能（含停用的）+ 解析错误 |
| GET | `/skills/{name}` | 单个技能详情（`body` 是正文，`raw` 是整份 SKILL.md） |
| POST | `/skills` | 新建：`{name, description, body?}` |
| PUT | `/skills/{name}` | 编辑整份 SKILL.md：`{body}`；先校验再落盘 |
| POST | `/skills/import` | 导入 zip / 目录 / 单个 `.md` |
| POST | `/skills/{name}/toggle` | `{enabled: false}` 停用 / 启用 |
| DELETE | `/skills/{name}` | 删除（目录一起删） |

### 排错

| 现象 | 原因 | 处理 |
|---|---|---|
| 技能页看不到某个技能 | 目录里没有 `SKILL.md`，或 YAML 头部写坏了 | `/skills` 的 `errors` 字段会说明原因 |
| 改了页面没变化 | 浏览器拿了旧缓存 | 页面现在带 `Cache-Control: no-cache`，普通刷新即可；老页面需要强刷一次（Cmd+Shift+R） |
| 保存提示 YAML 错 | frontmatter 不是合法 YAML | 坏内容不会落盘，改好再存 |
| 模型从不加载技能 | 技能说明没写清"什么时候用" | `description` 里写触发词（"用户说…时用"），它比正文更影响判断 |
| 加载了但没照做 | 正文太抽象 | 写成可执行的步骤和固定格式，别写"注意质量"这种话 |
| `run_skill_script` 说开关没开 | `SKILLS_ALLOW_EXEC=false` | 见上面"自带脚本"，想清楚风险再开 |

---

## 6. 可选：让 DSH 干活

这一步是"能改文件、能跑命令"，风险等级高一档，所以默认关着。要用再开。

```bash
# 1) Mac 上装 DSH 的 CLI（自带运行时，不需要 Node）
pipx install deepseek-harness-sdk

# 2) 启动桥（新开一个终端，或做成 launchd 常驻）
export DSH_BRIDGE_TOKEN=<.env 里的那个>
python3 scripts/dsh_bridge.py --workspace-root ~/agent-workspaces

# 3) 打开开关
#    .env: DSH_ENABLED=true
docker compose up -d api
```

之后在聊天里说 `/do 把这份稿子的术语统一一下`，或者用命令行：

```bash
python3 clients/cli.py task "列出当前目录的文件" --workspace ~/agent-workspaces/default
```

桥只允许在 `--workspace-root` 之下干活，其它路径直接拒绝。DSH 用 `workspace-write` 权限、`--approval-policy never`（需要审批的操作默认失败，而不是挂住等你）。

---

## 7. 日常命令

```bash
docker compose logs -f api          # 看日志
docker compose restart api          # 改完 .env 重启
docker compose down                 # 停
docker compose up -d                # 起
```

备份（建议加到 crontab，每天凌晨）：

```bash
docker compose exec -T db pg_dump -U agent agent | gzip > ~/backup/agent-$(date +%F).sql.gz
cp -R memory ~/backup/memory-$(date +%F)
```

---

## 8. 故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| `ask` 报 503 "检索失败" | Jetson 的 embedding 不通 | `curl <JETSON>/v1/embeddings` 手测 |
| `embed.dim` 不是 1024 | 用了别的 embedding 模型 | 改 `EMBED_DIM`，**并删掉 chunks 表重建** |
| 回答里永远没有引用 | 索引是空的，或检索没命中 | `cli.py docs` 看有没有资料；看 `jobs` 状态 |
| 第一次回答特别慢，之后快 | Ollama 在卸载/加载模型 | Jetson 上设 `OLLAMA_KEEP_ALIVE=-1` |
| `docker compose` 起不来 db | 端口/卷冲突 | `docker compose down -v` 后重来（**会删数据**） |
| 手机打不开 | Tailscale 没连 / serve 没起 | `tailscale status`、`tailscale serve status` |
| `do` 一直说"DSH 未启用" | `.env` 没开或没重启 | `DSH_ENABLED=true` + `docker compose up -d api` |
| 上传后一直"处理中" | worker 挂了，或卡在 embedding | `docker compose logs -f worker`；`docker compose ps` 看 worker 在不在 |
| 上传成功但列表里没有 | 全部被判重或失败 | 看上传页进度条下方的失败/跳过说明，或 `docker compose logs worker` |
| 资料浏览里"译文"永远是「—」 | 没配上对（阈值 0.6，宁缺勿滥） | 正常现象；同名的中英文件一起传命中率最高 |

日志里出现 `embedding 维度不符` —— 说明库里已有向量和当前模型不是同一个空间。**必须重建索引**：

```sql
truncate chunks; truncate docs cascade;
```

### macOS 特有的两个坑（真机上踩过）

**1. Docker 连不上局域网里的其他机器**

现象：容器能访问路由器、能上公网，唯独连不上同网段的 Jetson；但在终端里 `curl` 同一个地址却是通的。

原因不是防火墙，也不是路由，是 **macOS 15+ 的「本地网络」隐私权限**：非交互进程（Docker 的后台助手、launchd 服务）默认不能访问局域网内的**其他设备**，但网关和公网不受限。这个组合会让人误判成网络故障。

解决：系统设置 → 隐私与安全性 → 本地网络 → 放行 Docker。放行后不需要重启容器。

**2. 思考模型慢一个数量级**

`qwen3:8b` 这类带 thinking 的模型，一句话回答要 9.6 s、248 个 token（大部分花在不可见的推理上）；`qwen3-no-think` 只要 1.1 s。日常问答用 no-think，需要深度思考时再加 `/deep` 走外部强模型。

另外：`max_tokens` 给得太小（如 8）时，思考模型会返回空字符串且 `finish_reason=length`——不是服务挂了，是 token 全被推理吃掉了。

---

## 9. 目录说明

```
app/            主程序
  main.py       HTTP 接口
  router.py     三档路由（白盒规则，改了能立刻验证）
  retrieval.py  向量召回 + 词法重排
  memory.py     画像读写 + 情节
  ingest.py     解析 → 分块 → embedding
  library.py    资料库流水线（分类 / 分析 / 配译文 / 归档）
  docmeta.py    分类与命名的纯函数，可单测（scripts/test_docmeta.py）
  worker.py     后台入库任务
  dsh.py        DSH 桥客户端
voice/          语音（跑在宿主机，不在容器里）
  asr_server.py 识别 + 朗读服务，监听 127.0.0.1:8081
  audio_device.py 看 / 切系统默认输入输出设备
memory/         你的画像（人可读，直接改）
corpus/         原始资料；inbox/ 收上传
uploads/        上传临时目录，处理完自动清掉（可改 .env 换位置）
library/        资料库永久目录，按 分类/编号-标题 存（可改 .env 换位置）
static/         浏览器界面（对话 / 资料整理 / 资料浏览 / voice.html 语音）
clients/cli.py  笔记本命令行
scripts/        bootstrap / smoke / smoke_library / dsh_bridge / install_voice
```

语音模型不在仓库里，单独放在 `~/apps/voice-asr/models/`（1.5G，别提交）。

**`memory/` 和 `corpus/` 是你的隐私，别推到公开仓库。**

---

## 10. 下一步（跑通之后再做）

1. **飞书入口**：长连接接飞书自建应用，比 PWA 更适合手机日常用
2. **夜间整理**：压缩情节、从对话里提炼画像候选，第二天推给你确认
3. **reranker**：等你能举出"前 5 条里明明有对的却没排上"的例子再加
4. **LiteLLM 网关**：要预算控制、多模型 fallback 的时候再插进来，把 `LOCAL_BASE_URL` 指过去即可
5. **记忆变更日志**：每次画像被改，留一条 diff，你才知道它记住了什么错的东西
