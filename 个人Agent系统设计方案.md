# 个人 Agent 系统设计方案

> 目标：一个"记得住我、说得上话、干得成事"的个人 agent。自己有资料库，有自己的记忆（重点资料 + 我的特征），手机能随时接入；日常用自有模型，难题升级外部大模型，复杂任务交给 DSH 执行。
>
> 文档版本：2026-12-07 ｜ 参考实现：本机 DSH 0.2.2-rc.5 + `deepseek-harness-sdk` 0.2.3a3

---

## 0. 结论先行

**一句话架构**：把"助理"和"执行器"拆成两个东西。

- **助理**（自己写，约 1500 行）：管记忆、管对话、管路由、管手机接入。
- **执行器**（直接用 DSH）：管多步工具调用、写代码、改文件、跑命令。

中间只用一条窄接口连接：**任务 + 上下文 + 权限 + 结果**。不要把记忆系统塞进 DSH，也不要把 DSH 的 agent loop 抄一遍。

**三档执行**：

| 档位 | 谁来做 | 什么时候 | 成本/延迟 |
|---|---|---|---|
| L1 快答 | 本地模型（Ollama） | 闲聊、改写、摘要、简单问答、带本地资料的问答 | 免费，1–3s |
| L2 强答 | 外部模型（DeepSeek / Claude，经 LiteLLM） | 复杂推理、长文档、专业判断，但**不需要动手** | 几分钱，3–10s |
| L3 干活 | DSH | 要读文件、写代码、跨系统操作、多步任务 | 较贵，分钟级，异步 |

**开源怎么选**：

- **第一周先跑起来**：Open WebUI + Ollama + LiteLLM，配一个 `headless` 工具调 DSH。一天能通。
- **最终形态**：自己写编排层（FastAPI + Postgres/pgvector + LiteLLM + DSH Python SDK + 飞书机器人）。
- **想直接抄手机端**：`拾忆 shiyi-agent`（Android，已内置「切换 DSH」）和 `Muse`（Android，四层记忆 + "About You" 画像）是最接近你需求的现成实现，值得读源码。

**配套工程**：`personal-agent/` 是可部署的最小实现（Mac 主控 + Jetson 推理），部署步骤见其中的 `README.md`。

---

## 1. 需求 → 能力映射

| 你的要求 | 对应的系统能力 | 关键设计点 |
|---|---|---|
| 重点处理我自己的资料 | 资料库 + 检索增强 | 不是"上传个 PDF 就完了"，要有文档级摘要、分级、引用回原文 |
| 有我自己的记忆 | 记忆系统 | 记忆 ≠ 向量库。画像要**结构化、可读、可改、可审计** |
| 记忆包括我的特征 | 画像记忆 | 显式画像 + 被动抽取 + 用户确认，三者结合；不能全靠模型自动抽取 |
| 语言会话能力 | 语音链路 | ASR + LLM + TTS 三段式，中文 ASR 单独选型，别指望前端自带 |
| 手机远端接入 | 接入层 | 跑在常开主机上，手机只是终端；国内优先飞书长连接 |
| 复杂任务调用 DSH | 执行层 | headless CLI 或 Python SDK；权限与审批要接回手机 |
| 一般任务用自有模型 | 模型层 | 本地模型做默认档；路由可编程，不是"让模型自己决定" |
| 复杂任务用外部大模型 | 模型层 | 统一走 LiteLLM，一家网关管住 key、预算、fallback |

---

## 2. 总体架构

```mermaid
flowchart TB
  subgraph Phone["手机端"]
    FS["飞书 / Telegram Bot"]
    PWA["PWA · Tailscale"]
    VO["语音消息"]
  end

  subgraph Core["编排层 Orchestrator"]
    GW["Gateway<br/>鉴权 · 附件 · 语音转写"]
    RT["Router<br/>三档判定 + 升级"]
    MA["记忆组装器<br/>token 预算"]
  end

  subgraph Mem["记忆层"]
    P["画像<br/>profile.yaml"]
    K["资料库<br/>pgvector + BM25"]
    E["情节<br/>episodes + 摘要"]
    C["夜间整理<br/>consolidation"]
  end

  subgraph Models["模型层"]
    L["本地模型<br/>Ollama"]
    X["外部模型<br/>LiteLLM"]
  end

  subgraph Exec["执行层"]
    D["DSH<br/>headless / Python SDK"]
    W["隔离工作区<br/>workspace-write"]
  end

  FS --> GW
  PWA --> GW
  VO --> GW
  GW --> RT
  RT --> MA
  MA --> L
  MA --> X
  RT -->|"任务+权限"| D
  MA --> P
  MA --> K
  MA --> E
  L --> C
  X --> C
  D --> W
  C --> P
  C --> E
```

纯文本版（不方便看图时）：

```
手机(飞书/PWA/语音)
      │
   Gateway ── 鉴权、附件、ASR
      │
   Router ── 判定走哪一档，失败则升级
      │
  记忆组装 ── 画像(常驻) + 检索(按需) + 摘要(滚动)，按 token 预算裁剪
      │
 ┌────┴─────┬──────────┐
 L1 本地    L2 外部     L3 DSH
 Ollama    LiteLLM    headless / SDK
                        │
                   隔离工作区 + 沙箱
      │
  夜间整理 job ── 提炼画像、压缩情节、衰减过期记忆
```

三个设计原则：

1. **执行器无状态，记忆在执行器之外。** DSH 每次任务一个干净工作区，需要的历史由编排层注入。这样 DSH 可以随便换、随便升级。
2. **默认本地，显式外发。** 任何内容发到外部模型前都要过一次分级过滤，这是治理底线，也是省钱手段。
3. **长任务异步化。** L3 动辄几分钟到几十分钟，手机端必须是"提交 → 推送结果"，不能挂着等。

---

## 3. 记忆系统（核心）

### 3.1 四层记忆，各管一件事

| 层 | 存什么 | 存哪里 | 何时进入上下文 |
|---|---|---|---|
| L0 工作记忆 | 当前会话最近若干轮 | 进程内 / Redis | 永远 |
| L1 情节记忆 | 每次对话的事件 + 摘要 | Postgres（JSONB） | 滚动摘要（约 500 token） |
| L2 语义记忆 | 你的资料：文档、笔记、决策记录 | pgvector + 全文索引 | 按需检索，2–4k token |
| L3 画像记忆 | 你是谁：身份、特征、偏好、目标、关系、红线 | `profile.yaml`（纯文本，git 版本化） | **永远常驻**（约 400 token） |

关键判断：**L2 和 L3 必须分开建。**

- 资料库是"内容检索"问题，向量库是对的。
- 画像是"结构化事实"问题，塞进向量库会漂移、会丢、没法审计。用 YAML/JSON 存，人能直接读、直接改，diff 出来就是变更历史。

> 一句话：记忆不是数据库，是**编辑过的判断**。

### 3.2 画像 schema（可直接用）

```yaml
# memory/profile.yaml
identity:
  name: 孙某某
  roles: [AI 治理研究, 安全评估]
  org: ...
  timezone: Asia/Shanghai

traits:                      # 稳定特征：怎么说、怎么想、怎么干活
  - id: t-001
    claim: 偏好先给结论，再给论证；讨厌铺垫
    confidence: 0.95
    source: explicit         # explicit | inferred | confirmed
    evidence: [ep-20261203-01]
    updated_at: 2026-12-03
  - id: t-002
    claim: 写材料默认用简体中文，术语保留英文原词
    confidence: 0.8
    source: confirmed
    evidence: [ep-20261128-03]

preferences:                 # 可执行偏好，直接进 prompt
  format: 结论 → 要点 → 展开；表格优先于长段落
  tools: 常用 Markdown、docx、xlsx
  avoid: 不要叫我"您"，不要加"希望对你有帮助"

goals:                       # 当前目标，带时间
  - id: g-01
    text: 完成智能体治理框架的中文译校
    horizon: 2026-Q1
    status: active

people:                      # 关系网，帮助理解上下文
  - name: 某某
    relation: 合作者
    notes: 负责 XX 章节

red_lines:                   # 硬约束，违反即拒绝
  - 未经确认不得对外发送任何材料
  - 不得删除 corpus/ 下原始文件
  - 涉密内容只允许本地模型处理

sensitive_tiers:             # 数据分级规则
  public: 可发外部模型
  internal: 发外部模型前脱敏
  sensitive: 仅本地模型
```

**怎么填这个画像**（三条路一起用，缺一不可）：

1. **显式初始化**：第一次对话做一轮 10 分钟的"访谈"，直接生成 v1 画像。这是性价比最高的一步，别跳过。
2. **被动抽取**：每轮结束后，本地小模型抽取"候选事实"，写进 `candidates.yaml`。**不直接进画像**。
3. **确认升级**：候选事实在合适时机（比如每晚推送一条）让你确认，确认后才进 `profile.yaml`，`source: confirmed`。

只有 `explicit` / `confirmed` 的条目才允许作为强约束进入 prompt；`inferred` 的只作为软提示，且带置信度。**这一条能挡掉 80% 的"画像漂移"。**

### 3.3 资料库怎么建

```
corpus/                          # 原始资料，只读，不覆盖
  2026-s869-paper.pdf
  Google_AI智能体安全方法概述.pdf
  notes/
    2026-11-20-与某某讨论.md
memory/index/                    # 派生数据，可重建
  docs/{doc_id}/
    meta.json                    # 标题、来源、日期、分级、实体
    summary.md                   # 文档级摘要（200–400 字）
    chunks.jsonl                 # 分块 + 页码 + 标题路径
```

处理流水线：

```
PDF/Word/MD
  → MinerU 或 Docling 解析成 Markdown（保留标题层级和页码）
  → 按标题切块（300–600 字，带父级标题路径）
  → 文档级摘要（本地模型生成，成本低）
  → 索引：pgvector(bge-m3) + Postgres 全文(BM25/中文分词) 双路
```

检索：**混合检索 + 重排**。只用向量会漏掉专有名词和编号（比如 "s869"、"HAMMER"），只用 BM25 会漏掉同义表述。两路各取 20 条，用 bge-reranker 重排取前 4–6 条。

回答时**必须带引用**：`[来源: HAMMER框架_简体中文译本.pdf, p.12]`。这既是可信度，也是治理要求。

### 3.4 写入、冲突、整理、遗忘

**写入门槛**（三道闸，全过才写）：

1. 长期有效吗？（"今天下雨"不写，"我不喜欢下雨天出门"写）
2. 会影响未来回答吗？
3. 有证据吗？（来自哪条消息/哪个文档）

**冲突消解**（画像最容易烂的地方）：

- `explicit` > `confirmed` > `inferred`
- 新证据覆盖旧证据，但旧条目**标记 `invalid_at` 而不是删除**（可回溯）
- 相似条目先做去重判断（embedding 相似度 > 0.9 时让模型判"合并/并存/覆盖"）

**夜间整理（consolidation）**——这是让记忆"越用越准"的关键，别省：

```
每晚 03:00 跑一次：
  1. 把当天 episodes 压缩成 3–5 条要点
  2. 从要点里提炼候选画像（进 candidates.yaml）
  3. 合并重复条目、给久未命中的条目降权
  4. 对 30 天未命中的 inferred 条目做衰减
  5. 生成"今日记忆变更"摘要，第二天推给你
```

第 5 步很重要：**记忆的变化要让你看得见**，否则你不知道它记住了什么错的东西。

**遗忘**：用户说"忘掉 X"要能真的删（画像 + 向量库 + 情节三处都删）。这是隐私底线，不是可选项。

### 3.5 上下文组装与 token 预算

每次请求按固定预算拼装，超了就裁：

| 块 | 预算（8k 上下文的本地模型） | 裁剪策略 |
|---|---|---|
| system prompt | 800 | 固定 |
| 画像 + 偏好 | 400 | 全量常驻 |
| 资料检索结果 | 2500 | 按 rerank 分数截断 |
| 会话摘要 + 最近 4 轮 | 3000 | 摘要优先，轮次保最近 |
| 预留（输出） | 1000 | — |

外部模型上下文大得多，可以放宽到 32k，但**不要把整个资料库塞进去**——检索质量比上下文长度重要得多。

---

## 4. 模型路由

### 4.1 判定逻辑（先规则，后模型）

```python
def route(msg, ctx) -> Literal["L1", "L2", "L3"]:
    if (override := parse_override(msg)):          # /deep /do /fast
        return override

    if needs_execution(msg):                       # 改文件、跑代码、跨系统
        return "L3"
    if is_trivial(msg) and ctx.warm:               # 闲聊、改写、翻译短句
        return "L1"
    if is_question(msg) and ctx.good_hits:         # 有高质量检索结果
        return "L1"                                # 本地模型 + 资料即可
    if complexity(msg) > T:                        # 长文、多约束、专业推理
        return "L2"
    return "L1"
```

`complexity()` 不要用大模型判（太慢太贵），用**特征 + 轻量分类器**：

- 长度、是否含多个子问题、是否要求比较/论证/推演
- 是否命中"高难意图"原型（用 embedding 和几十条样例比对，`semantic-router` 这类库直接可用）
- 历史同类问题本地模型答得好不好（用反馈累积）

只有特征落在灰区（0.4–0.6）时才让本地模型做一次 one-token 判定，避免每次都多一跳。

### 4.2 升级策略（比判定更重要）

判定一定会错，所以要有**运行中升级**：

| 触发条件 | 动作 |
|---|---|
| 本地模型输出"我不确定 / 资料里没有" | 升级 L2，并把"本地答不上来"写进上下文 |
| 用户说"不对""再想想""换个思路" | 本次会话锁定 L2 |
| 输出自评不通过（结构化 checklist） | 重试一次 L1，仍失败升 L2 |
| L2 判断需要动手 | 转 L3，并给用户一句确认 |
| L3 任务超过 N 分钟 | 推送进度，别让用户干等 |

**成本闸门**：L2/L3 各设日预算（比如 L2 每天 ≤ 50 次、L3 每天 ≤ 10 次），超了降级并告知。这条不做，路由误判会烧钱。

### 4.3 网关

用 **LiteLLM** 一个进程管住所有模型：

```yaml
model_list:
  - model_name: local
    litellm_params: { model: ollama/qwen3:14b, api_base: http://ollama:11434 }
  - model_name: strong
    litellm_params: { model: deepseek/deepseek-v4-flash, api_key: os.environ/DEEPSEEK_API_KEY }

router_settings:
  fallbacks: [{ local: [strong] }]
  routing_strategy: simple-shuffle

litellm_settings:
  max_budget: 30          # 美元/月，硬闸
```

好处：一个 OpenAI 兼容端点、统一 key、统一预算、统一日志（谁在什么时候用了什么模型，治理要用）。

---

## 5. 让 DSH 干活

DSH 提供两条接法，按场景选。

### 5.1 方式 A：headless 子进程（简单、隔离好，推荐 v1）

```python
import json, subprocess

def run_dsh(task: str, workdir: str, session_id: str | None = None) -> dict:
    args = ["dsh", "--profile", "headless", "--json",
            "--permission-mode", "workspace-write",
            "--approval-policy", "never", "-"]
    if session_id:            # 续跑才带；新任务不要带，不存在的 id 会直接失败
        args[4:4] = ["--session-id", session_id]

    p = subprocess.run(args, input=task, text=True, capture_output=True,
                       cwd=workdir, timeout=1800)
    events = [json.loads(l) for l in p.stdout.splitlines() if l.strip()]
    open_ev = next((e for e in events if e["type"] == "session"), None)
    final = next((e for e in events if e["type"] == "final"), None)
    ok = (p.returncode == 0 and final is not None
          and (final.get("reason") or {}).get("kind") == "completed")
    return {"ok": ok,
            "session_id": open_ev["sessionId"] if open_ev else None,
            "text": final["text"] if final else "",
            "events": events}
```

要点：

- `--json` 输出 NDJSON，事件有 `session` / `text` / `thinking` / `tool_call` / `tool_result` / `final`，可以直接转成手机端的进度消息。
- **第一次调用不要带 `--session-id`**：它会去认领一个已存在的会话，不存在的 id 会在任务开始前就报错。新任务用默认生成的 id，从开头 `session` 事件里读出来存库。
- **退出码 0 不等于任务成功**：必须同时检查 `final.reason.kind == "completed"`。
- 续跑要求同一工作目录、同一 preset，适合"改一版再改一版"。
- `--permission-mode workspace-write` 默认够用；绝不要在这个入口开 `danger-full-access`。

### 5.2 方式 B：Python SDK（要流式、要审批，推荐 v2）

```python
from deepseek_harness import DeepSeekHarness

with DeepSeekHarness(
    dsh_home="/srv/personal-agent/dsh-home",   # 必须显式给，SDK 不猜 ~/.dsh
    cwd="/srv/personal-agent/workspaces/task-001",
    provider="deepseek-official",
    model="deepseek-v4-flash",
    on_user_question=ask_on_phone,             # DSH 反问 → 手机上的选择题卡片
) as h:
    result = h.run("把这份治理框架译稿的术语统一一遍")
    print(result.final_response, result.finish_reason)
```

SDK 的价值在于**把 DSH 的交互接回手机**：

- `on_user_question`：DSH 的 `ask_user_question` 变成手机上的一张选择题卡片，回调在独立线程跑，可以安全地等用户点。
- 审批：在 `DeepSeekHarnessConfig(approval_requests=True)` 打开后，用 `client.next_request()` 收 `approval/request`，转发成手机的"允许 / 拒绝"；不接这个通道时，就配 `--approval-policy never` 让危险操作默认失败（fail closed）。
- `on_notification` / `RunResult.notifications`：流式事件，手机上能看到"正在读文件 → 正在改第 3 节"。
- `/plan`、`/goal`、`/compact` 原生命令可直接当输入发进去，长任务可以挂 goal 自动多轮。
- `resume_session(id)` 恢复历史继续干，适合"接着昨天那个任务"。

> 版本提示：SDK 要求 Python ≥ 3.10，自带运行时（不需要系统装 Node.js）；`pip install deepseek-harness-sdk` 会一并装对应平台的 `deepseek-harness-runtime-bin`。本机 DSH 是 0.2.2-rc.5，PyPI 上 SDK 已到 0.2.3a3，注意版本对齐。

### 5.3 安全边界（这条最重要）

L3 是唯一能"真的动手"的档位，必须设死边界：

| 边界 | 做法 |
|---|---|
| 文件 | 每个任务一个独立工作区，只挂载必要目录；原始资料 `corpus/` 只读 |
| 网络 | 默认禁出站，需要时按任务放行 |
| 权限 | `workspace-write`；`danger-full-access` 只在人工在场时用 |
| 审批 | 破坏性操作（删除、覆盖、发送）必须手机确认 |
| 身份 | DSH 用独立的服务账号 / 独立 `dsh_home`，不和你的桌面环境共用凭据 |
| 留痕 | 全部事件落库，可回放 |

---

## 6. 手机接入

| 方案 | 优点 | 缺点 | 建议 |
|---|---|---|---|
| **飞书自建应用**（长连接） | 国内可达、无需公网 IP、卡片交互强、语音消息现成 | 要配应用和权限 | **首选** |
| Telegram Bot | 最简单，API 干净，语音消息原生 | 国内需代理 | 有代理则首选 |
| PWA + Tailscale | 完整 UI，最安全（零公网暴露） | 需要主机常开，手机装 Tailscale | **兜底 + 管理后台** |
| 企业微信 / 公众号 | 官方合规 | 配置繁琐，交互弱 | 备选 |
| 个人微信 bot | 体验最好 | **封号风险高**，2026-12 微信安全中心已明确打击模拟点击/协议控制 | **不要用** |
| OpenClaw / LangBot | 现成的"聊天软件 → agent"桥 | 多一层依赖 | 想省事可以用 |

推荐组合：**飞书主入口 + PWA 管理后台**。手机上只做三件事：说话、看结果、点确认。复杂编辑回桌面。

一个容易忽略的点：**主机必须常开**。个人 agent 跑在 NAS / 小主机 / 旧笔记本上，Docker Compose 一把起，别跑在你自己的主力机上——休眠、重启、换网络都会让它"失联"。

---

## 7. 开源选型

### 7.1 三条路线

| | 路线 A：拼装现成 | 路线 B：自己写编排（推荐） | 路线 C：抄手机端 |
|---|---|---|---|
| 做法 | Open WebUI + Ollama + LiteLLM + headless 工具 | FastAPI 编排 + pgvector + LiteLLM + DSH SDK + 飞书 bot | fork 拾忆 / Muse，接自己的模型和 DSH |
| 见效 | 1 天 | 2–3 周 | 3–5 天 |
| 记忆可控性 | 低（黑盒自动抽取） | **高**（schema 自己定） | 中（要读源码改） |
| 路由可控性 | 低 | **高** | 中 |
| 治理/审计 | 弱 | **强** | 弱 |
| 适合 | 先验证"我会不会天天用" | 长期主力 | 想要原生 App 体验 |

**建议路径：A 先跑一周验证习惯 → B 作为最终形态 → C 作为参考实现（读它的记忆分层和 DSH 切换怎么做）。**

### 7.2 记忆层选型

| 项目 | 存什么 | 自托管 | 许可 | 对你的判断 |
|---|---|---|---|---|
| **Letta**（原 MemGPT） | 核心记忆块（persona/human）+ 归档 + 睡眠期整理 | 是，Docker | Apache-2.0 | **画像记忆的最佳参考**：记忆块显式、可编辑、可审计。但运维重，整套搬进来性价比一般 |
| **mem0** | 自然语言记忆 + 元数据，向量存储 | 是 | Apache-2.0 | 做"偏好/事实"的即插即用层最省事；但**没有画像 schema**，v3 起 OSS 版还去掉了图记忆 |
| **Graphiti**（Zep 的图引擎） | 双时态知识图谱（`valid_at`/`invalid_at`） | 是（需 Neo4j/FalkorDB） | Apache-2.0 | 适合"事实会随时间变化"（职位、项目、关系）。Zep CE 已弃用，只用 Graphiti |
| **Cognee** | 文档 → 图 + 向量，带记忆修剪 | 是 | Apache-2.0 | "资料变知识图谱"最强；摄入成本高 |
| **LangMem** | 语义/情节/**Pydantic 类型化画像** | 库，自己托管 | MIT | 唯一自带"类型化用户画像"抽象的，和你 3.2 的 schema 思路一致 |
| Supermemory | 向量+图+画像 | 引擎闭源 | 混合 | 不满足"记忆归我" |
| MemOS | MemCube 分层 | 是（Neo4j+Qdrant） | Apache-2.0 | 组件最多，偏研究 |

> 结论：**不要指望一个库同时解决"资料"和"画像"**。资料用向量检索，画像用你自己的 YAML + 一个抽取/确认流程。Letta 和 LangMem 是抄设计的好对象。

### 7.3 前端 / 现成助手选型

| 项目 | 记忆 | 手机 | 机器人 | 扩展 | 许可 | 判断 |
|---|---|---|---|---|---|---|
| **Open WebUI** | 内置 Memory + 独立 Knowledge | PWA，移动端好 | Telegram/Discord/Slack/WhatsApp | Tools/Functions/Pipelines/MCP | BSD-3（v0.6.6+ 有品牌条款） | **最快出成果**：聊天+文档RAG+记忆+PWA+bot 一锅端 |
| LibreChat | 工具式记忆，token 上限 | 响应式 | 无原生 | 每 agent 独立 MCP | MIT | agent 体验最好，但要自己接手机 |
| AnythingLLM | Observer 后台抽事实 | 桌面端为主 | 无 | MCP + Skills | MIT | 本地文档 RAG 强，远程最弱 |
| Khoj | 显式记忆 + 笔记索引 + 定时任务 | Web/桌面/**手机** | WhatsApp/Telegram | 自定义 agent | AGPL-3.0 | 最像"第二大脑"，但 AGPL、UI 偏旧 |
| LobeChat | 用户记忆（身份/工作/偏好/习惯） | PWA + 桌面 | Discord/Slack/Telegram | 插件市场大 | 社区许可（有商用限制） | UI 最好看，画像记忆最接近你的需求 |
| Dify | 无个人长期记忆 | 无 | 靠插件 | 工作流强 | Apache-2.0 + 条件 | 形态不对，是团队应用搭建器 |

### 7.4 现成的"手机个人 agent"（值得读源码）

| 项目 | 平台 | 记忆 | 本地 RAG | 切 DSH | 许可 | 备注 |
|---|---|---|---|---|---|---|
| **拾忆 shiyi-agent** | Android + Windows | 长期记忆（偏好/决策/项目），全文检索 | 有，文件读写 + 终端 | **已支持在本地引擎和 DSH 之间切换** | GPL-3.0 | **和你需求重合度最高**，直接看它怎么接 DSH |
| **Muse** | Android | **四层记忆** + 独立"关于你"五维画像 + 夜间 Dream 整理（可回滚） | 本地混合检索，`@文档` 引用 | 无（自带 harness + 设备自动化） | GPL-3.0 | 记忆架构最值得抄；单人项目，注意维护风险 |
| nanoMuse | Android/桌面/Web | Muse 系 | 有 | 内部 harness | GPL-3.0 | 跨设备会话合并，早期 |
| Vyron | 桌面，语音优先 | 有 | — | 按任务分模型（chat/vision/code/voice） | 未确认 | 语音 + 路由的参考 |
| OpenClaw | 自托管网关 | — | — | 桥接 Discord/Slack/Telegram → 编码 agent | MIT | "聊天软件 → DSH"现成桥 |

> 注意：拾忆、Muse、nanoMuse 都是 **GPL-3.0**。自己用没问题，想闭源分发就不行。

### 7.5 推荐栈（路线 B 的完整清单）

| 层 | 选型 | 理由 |
|---|---|---|
| 接入 | 飞书自建应用（长连接）+ PWA | 国内可达、免公网 IP、卡片交互 |
| 编排 | FastAPI + 自写 router | 轻、可控、易调试 |
| 本地模型 | Ollama（Qwen3-8B/14B 档） | 中文好、部署简单 |
| 外部模型 | DeepSeek / Claude，经 LiteLLM | 一家网关管 key/预算/日志 |
| 记忆 | Postgres + pgvector + Markdown 画像 | 结构化 + 可读 + 可 diff |
| Embedding | bge-m3 | 中文 + 多语言，性价比高 |
| 重排 | bge-reranker-v2（v2 再加，v1 用 RRF） | 显著提升检索准确率，但要多跑一个服务 |
| 文档解析 | MinerU / Docling | 中文 PDF 版面还原好 |
| 语音 | FunASR 或 SenseVoice + edge-tts | 中文 ASR 强，TTS 便宜 |
| 执行 | DSH（headless → Python SDK） | 现成，工具/沙箱/审批齐全 |
| 部署 | Mac 跑主控（Docker/OrbStack），Jetson 跑推理 | 控制面与算力解耦，各自可换 |

---

## 8. 目录与数据模型

```
personal-agent/                 # ← 整棵树只在 hub 上
├── docker-compose.yml
├── app/
│   ├── gateway/          # 飞书事件、PWA 接口、附件、ASR
│   ├── orchestrator/     # router、会话、上下文组装
│   ├── memory/           # 画像读写、检索、夜间整理
│   ├── workers/          # 索引队列、夜间整理（独立进程）
│   ├── executors/
│   │   ├── local.py      # Ollama
│   │   ├── external.py   # LiteLLM
│   │   └── dsh.py        # headless / SDK 封装
│   └── voice/            # ASR + TTS
├── clients/
│   ├── cli/              # 笔记本命令行（pa ask / pa upload）
│   └── pwa/              # 手机与笔记本共用的前端
├── memory/               # ← 人可读，git 版本化，不同步
│   ├── profile.yaml
│   ├── candidates.yaml
│   ├── episodes/2026-12.jsonl
│   └── summaries/
├── corpus/               # 原始资料，只读；inbox/ 收上传
├── index/                # 派生索引，可重建，不同步
├── workspaces/           # DSH 任务工作区（一次性）
└── dsh-home/             # DSH 独立 home
```

同步规则（Syncthing，只在 hub ↔ 笔记本之间）：

```
同步：  corpus/  notes/                （双向，hub 开版本历史）
跳过：  index/  memory/  workspaces/  dsh-home/  .git/
```

核心表（Postgres）：

```sql
-- 情节
create table episodes (
  id text primary key,
  ts timestamptz not null,
  channel text,                 -- feishu / pwa / voice
  role text,                    -- user / assistant
  content jsonb,
  summary text,
  session_id text
);

-- 资料块
create table chunks (
  id bigserial primary key,
  doc_id text, page int,
  heading_path text,
  content text,
  embedding vector(1024),
  tier text default 'internal'   -- public / internal / sensitive
);

-- 记忆条目（画像的可查询镜像，画像本身仍是 YAML 主副本）
create table memories (
  id text primary key,
  kind text,                    -- trait / preference / goal / person / fact
  claim text,
  confidence real,
  source text,                  -- explicit / confirmed / inferred
  evidence jsonb,
  valid_from timestamptz,
  invalid_at timestamptz,       -- 软失效，不物理删
  sensitive boolean
);

-- 执行记录
create table runs (
  id text primary key,
  kind text,                    -- L1 / L2 / L3
  task text,
  session_id text,
  status text,
  events jsonb,
  cost_usd numeric,
  started_at timestamptz,
  ended_at timestamptz
);
```

---

## 9. 多机部署：家庭主机 + 笔记本 + 手机

### 9.1 拓扑：单主多终端

一句话：**家庭主机是唯一写入者，笔记本和手机都是终端。**

> 这台"家庭主机"在推荐方案里就是那台 Mac；Jetson 只做推理，不持有状态——见第 10 章。不管谁当主机，单主原则不变。

原因很实在：记忆（尤其画像）不是日志，是"编辑过的判断"。两台机器同时写，冲突没法自动合并——程序没法替你决定"哪个 `traits` 版本更对"。所以别做双主。

但"单主"不等于笔记本不能干活。按数据分三类，三种策略：

| 数据 | 谁拥有 | 怎么共享 | 为什么 |
|---|---|---|---|
| 画像 / 情节 / 索引 / 会话 | hub 独占 | 只走 API，**不做文件同步** | 双写必冲突；索引重建成本高 |
| 文档（`corpus/`、`notes/`） | 双机可编辑 | Syncthing 双向 + hub 侧版本历史 | 你会在两台上都改稿 |
| DSH 工作区 / `dsh-home/` | 各自本地 | 不共享 | 任务临时目录；凭据不能乱放 |

```
    手机(飞书/PWA)                笔记本(PWA + CLI)
          \                          /
           \   Tailscale 私有网     /
            \                      /
          +------------------------+
          |       HOME HUB         |
          |   FastAPI / Postgres   |
          |   pgvector / index     |
          |   LiteLLM / DSH        |
          +-----------+------------+
                      |
          +-----------+------------+
     外置盘备份              Syncthing → 笔记本
                           (只有 corpus / notes)
```

### 9.2 对方案 B 的九处改动

1. **服务只绑内网**。FastAPI / Postgres 监听 `127.0.0.1` 或 tailnet 地址，公网零端口。手机和笔记本只通过 Tailscale 进。
2. **多设备认证**。`Authorization: Bearer <device_token>`，一设备一 token，表里带 `device_id`、签发时间、最后使用时间。手机丢了能单独吊销，不用全换。
3. **数据模型加两个字段**。`episodes` / `runs` 加 `client_id`（哪台设备发起），`memories` 加 `revision int` 做乐观锁——即使只有 hub 写，后台整理任务和手动编辑也可能撞车。
4. **上传改成异步队列**。笔记本传 PDF → `POST /files`（分片）→ 落 `corpus/inbox/` → 触发索引任务 → 队列里跑 MinerU + 分块 + 向量化。别在上传请求里同步解析 50 页 PDF。
5. **索引流水线独立成 worker**。Redis 或 Postgres `LISTEN/NOTIFY` 做队列，worker 和 API 分进程。笔记本批量上传不会卡住手机对话。
6. **笔记本装 CLI**。`pa ask "..."`、`pa upload ./x.pdf`、`pa task "把这份稿子改一遍"`，全打同一个 API。比开浏览器快，也方便写脚本。
7. **TLS 用 `tailscale cert`**。PWA 要 https（麦克风、剪贴板、Service Worker 都强制），`tailscale cert home.<tailnet>.ts.net` 拿真证书交给 Caddy，别自签。
8. **主机不许睡**。禁用休眠、BIOS 设"来电自启"、配个 UPS；加 healthcheck，掉线推飞书。个人 agent 最常见的故障不是代码，是主机睡了。
9. **备份反过来利用笔记本**。hub 每天 `pg_dump` + `memory/` + `corpus/` 清单 → 外置盘；每周一份到笔记本。笔记本本来就要同步文档，顺手就是异地副本。

> 如果 hub 是 Windows：WSL2 + Docker Desktop 能跑，但 WSL 的 IP 每次重启会变（`networkingMode=mirrored` 可缓解），Docker Desktop 还要用户登录后才自启。不想折腾的话，几百块的小主机或 NAS 装 Linux 更省心。

### 9.3 笔记本的三种角色

**角色 A：纯终端**（先做这个）
浏览器 / CLI 都是薄客户端，推理和执行全在 hub。零同步逻辑、零冲突。代价是断网就废。

**角色 B：本地执行器**（你在笔记本上写代码时必需）
代码仓库在笔记本上，DSH 就该在笔记本上跑，而不是让 hub 隔着网络去改。做法：

- 笔记本跑一个小 agent 服务（或者直接开 SSH 只允许 hub 连），hub 把 `{task, workspace, session_id}` 派过去
- 笔记本本地跑 `dsh --profile headless`，事件流回传 hub，hub 再转推手机
- 原则一句话：**执行可以在本地，记忆必须在中心**

**角色 C：离线影子**（别急着做）
SQLite 缓存最近 N 天记忆 + 只读索引子集，写操作进 outbox 队列，联网回放。要正确处理幂等（`client_id + seq` 去重）和冲突提示。工作量差不多是前两者的两倍，等你真的经常在高铁上干活再说。

### 9.4 hub 挂了怎么办

个人系统不用追求高可用，但要能算清代价：

- **RPO 24h**：每天备份一次，最坏丢一天对话
- **RTO 1h**：笔记本留同一份 `docker-compose.yml`，恢复备份、改个 IP 就能顶上
- 平时不双活。一台备机空转不值当，冷备够了

### 9.5 多机之后的安全面

- Tailscale ACL 写死：只有自己的设备能访问 `hub:443`，其余 deny
- 设备丢失 = 吊销 tailnet 设备 + 作废该 `device_token`，两件事一起做
- 飞书走长连接，不暴露公网 webhook，省掉一整个攻击面
- 笔记本上不存 `profile.yaml` 明文副本——它在 hub 的 `memory/` 里，走 API 读

---

## 10. 硬件分工：Mac 主控 + Jetson 推理

### 10.1 结论：这个分工是对的

> **Mac 管"记得住、管得住、备份得了"；Jetson 管"算得快"。**

- **Mac（16G）= 控制面**：编排、记忆、Postgres/pgvector、LiteLLM、DSH 执行、前端托管、备份
- **Jetson（64G）= 计算面**：LLM、embedding、rerank、ASR —— 全部无状态
- **手机 / 笔记本 / 桌面 = 前端**：只负责输入输出

三条支撑理由：

1. 控制面要的是"文件系统正常、能备份、能跑 Docker 和 Homebrew、崩了能救"——Mac 完胜 Jetson。
2. 计算面要的是"显存大、带宽高、坏了能重启"——Jetson 完胜。
3. 两者解耦之后，**Jetson 可以随便重刷、随便重启、随便换模型，记忆一点不丢**。这是这个方案最大的好处，比省的那点功耗值钱得多。

一句话对比上一版的"Jetson 全栈"：那版是一台机器干所有事，坏了全没；这版是"记忆在一台不折腾的机器上，算力在一台随便折腾的机器上"。

### 10.2 三台机器各干什么

| 机器 | 角色 | 跑什么 | 常开 | 功耗 |
|---|---|---|---|---|
| **Mac 16G** | 主控 | 编排、记忆、PG+pgvector、LiteLLM、DSH、前端、备份 | 是 | 6–30 W |
| **Jetson 64G** | 推理 | Ollama / llama.cpp、bge-m3、reranker、ASR | 是 | 10–60 W |
| 桌面 x86 | 可选执行器 | 只在需要 x86 构建/测试时 WOL 唤醒 | 否 | — |
| 手机 / 笔记本 | 前端 | 浏览器、CLI、飞书 | — | — |

**Mac 16G 的内存预算**（这条决定了能不能成）：

| 项 | 占用 |
|---|---|
| macOS + 后台 | 3–4 GB |
| Docker VM（或 Homebrew 服务） | 1–2 GB |
| Postgres + pgvector | 0.5–1 GB |
| FastAPI + worker | 0.5 GB |
| DSH 任务（每个） | 0.5–1.5 GB |
| 浏览器 | 2–4 GB |
| **合计** | **8–12 GB，剩 4 GB 余量** |

结论：16 G 够用，但**一个本地模型都别放**，连 embedding 都放 Jetson。Mac 上跑 7B 会挤掉 Postgres 的缓存，得不偿失。

> 唯一例外：留一个 3B 级的极简模型做"Jetson 挂了"的降级兜底？不建议——16 G 上开模型会触发 swap，体验比直接报错还差。Jetson 不可用时，降级到外部 API 更干净。

### 10.3 Jetson 能跑多快：带宽是天花板

Orin 64G 的内存带宽是 **204.8 GB/s**。单用户生成速度基本由这个数决定：

```
生成速度 ≈ 带宽 ÷ 权重体积 × 效率系数(0.6–0.7)
```

4-bit 量化的量级估算（batch=1，60W 模式，实测为准）：

| 模型 | 权重占用 | 生成速度 | KV cache @8k | 评价 |
|---|---|---|---|---|
| 4B | ~2.5 GB | 45–60 tok/s | ~1 GB | 快，适合分类/抽取/摘要 |
| **8B** | ~5 GB | **25–35 tok/s** | ~2 GB | **甜点**，日常问答够用 |
| **14B** | ~9 GB | **13–18 tok/s** | ~3.5 GB | 质量明显更好，体感可接受 |
| 32B | ~19 GB | 6–9 tok/s | ~8 GB | 能用但偏慢，适合不着急的活 |
| 70B 级 | ~40 GB | 2–3 tok/s | ~16 GB | 别想，读一句话等半分钟 |

> 64 G 统一内存是 Jetson 的核心价值：x86 上跑 32B/4bit 要 24 G 显存，一张卡就上万；Orin 直接装得下。**这也是"敏感档只走本地模型"能成立的硬件前提。**

**真正的痛点不是出字速度，是首字延迟。** 预填充（prefill）在 Orin 上通常只有几百 tok/s，一次塞 4k token 的检索结果，用户要等 5–15 秒才看到第一个字。三条对策：

1. **prefix cache 必须开**：system prompt + 画像 + 偏好这几百 token 固定不变，缓存住了每次只算增量。
2. **检索结果砍到 2–3k token**：宁可少给两条，也别让用户等。
3. **RAG 问答用 8B，不用 14B/32B**：准确率差不多，延迟差一倍。

并发：单个用户在手机 + 笔记本同时说话时，llama.cpp 会分摊吞吐，2 路大约各剩 60%，3 路各剩 40%。个人用够了，但要**排队 + 流式**，别让第三个请求超时。

### 10.4 软件栈的 ARM64 坑（按痛感排序）

1. **DSH 能不能跑？能，而且在 Mac 上更顺。** `deepseek-harness-runtime-bin` 同时发布了 `manylinux_2_28_aarch64`（Jetson，glibc 2.35 满足）和 `macosx_14_0_arm64`（Mac，要求 macOS 14+）两个轮子，两边都能原生安装，`pip install deepseek-harness-sdk` 即可。
   **但"跑得起来"不等于"该在这儿跑"**：ARM 上跑改代码、跑测试，产出的是 ARM 产物；要验证 x86 行为还是得靠桌面。
2. **推理后端别自己编。** 用 [jetson-containers](https://github.com/dusty-nv/jetson-containers) 里预编译好的 `ollama` / `llama_cpp` 镜像，或者直接用 NVIDIA 的 Orin 专用构建。自己 `pip install vllm` 基本会失败——vLLM 没有官方 Jetson 支持。
3. **PDF 解析放 Mac。** MinerU / Docling 在 Jetson 的 aarch64 上依赖难搞；改成 Mac 解析成 Markdown，Jetson 只负责 embedding。省掉一整类问题。
4. **Python 轮子缺 aarch64 是常态。** 用 uv 装、优先选有预编译包的库；OCR、量化、某些 tokenizer 最容易缺。
5. **基础设施都没问题。** Postgres / pgvector / Redis / Caddy / Node.js 都有 arm64 官方镜像或构建，这块不用担心。

### 10.5 推荐的完整形态

```
  手机(飞书/PWA) ──┐
  笔记本(PWA+CLI) ─┼── Tailscale 私有网 ──▶  Mac 16G · 控制面
  桌面(可选) ──────┘                          ├─ 编排 / 路由
                                              ├─ Postgres + pgvector（持久）
                                              ├─ memory/ · index/（持久）
                                              ├─ LiteLLM 网关
                                              └─ DSH 执行
                                                     │
                                        OpenAI 兼容 HTTP（局域网）
                                                     ▼
                                        Jetson 64G · 计算面（无状态）
                                        LLM / embedding / rerank / ASR
```

职责边界三条，写进代码里：

1. **Jetson 上没有任何持久状态。** 每个请求都是"文本进、token/向量出"，进程挂了拉起就行，模型换了下线重载就行。
2. **Mac 上不跑模型。** Mac 的 GPU 只用来画前端。所有推理请求都指向 `http://jetson:11434`（或 llama.cpp 的 8080）。
3. **桌面不参与日常。** 它只在需要 x86 产物时醒来，跑完回睡。没有它，系统照样完整。

好处很直接：`docker compose down` 掉 Jetson、重刷系统、换 32B 模型，Mac 上的记忆和索引一个字节都不受影响。反过来，迁移 Mac（换机、重装）时，Jetson 也不用动。

### 10.6 Mac 侧的运维

| 项 | 做法 | 不做的后果 |
|---|---|---|
| 别让它睡 | `caffeinate -s` 常驻，或系统设置勾"显示器关闭时防止自动睡眠" | 睡了 = 手机全断 |
| 自动更新 | 关掉自动安装，只手动更 | 半夜重启，服务全挂 |
| 网络 | 有线优先；至少给 Mac 和 Jetson 做 DHCP 保留 | 局域网地址飘了，配置全要改 |
| Docker | 用 OrbStack 或 Colima，别用 Docker Desktop | 更轻、启动快、VM 内存占用小 |
| PG 数据 | 用命名卷（named volume），别用 bind mount | macOS ↔ Docker VM 跨层读写很慢 |
| 备份 | Time Machine + 每天 `pg_dump` 到外置盘 | Time Machine 不保证数据库一致 |
| 电源 | 常插电，笔记本开"优化充电" | 电池长期 100% 会鼓包 |
| 散热 | 底部留空，别放沙发/床上 | 长时间负载降频 |

**一个前提：这台 Mac 必须是"留在家里"的机器。** 如果它是你要带走的笔记本，这个方案不成立——你出门时手机就失联了。两个改法：

- A：主控换到桌面/NAS，Mac 降级为前端（回到第 9 章）
- B：Mac 留家里当主控，另配一台便宜笔记本当外出前端

**Mac 上跑 DSH 要先验证两件事**：一是需要 macOS 14+（预编译轮子只发到 `macosx_14_0_arm64`）；二是 DSH 的本地沙箱在 macOS 上的行为需要在你自己机器上实测——先用 `--permission-mode read-only` 跑一次，确认没问题再放开到 `workspace-write`。

### 10.7 前端可以任意多个，前提是无状态

这是"多前端"能成立的关键设计：

- **记忆是全局的，会话是按前端的。** 手机上一个会话、笔记本上一个会话，共享同一份记忆和资料库。切设备时从会话列表里接着上次继续，而不是让两个前端抢同一个上下文。
- **同一会话要加单飞锁（single-flight）**：同一个 session 同时只允许一个前端在跑，另一端提示"正在另一端回答"。不同 session 可以并发。
- **前端上报能力**：`capabilities: [voice, file, screen]`，hub 按能力决定推什么。手机推语音卡片，桌面推 diff 和文件。
- **前端不存状态**：不缓存画像、不缓存索引，只租一个 `device_token`。这样换手机、重装浏览器都没有迁移成本。

### 10.8 Jetson 侧运维清单

| 项 | 做法 | 不做的后果 |
|---|---|---|
| **NVMe 必须** | 模型和数据库放 M.2 SSD | eMMC 会写坏，且装不下模型 |
| 功耗模式 | 插电用 MAXN（60W），备用 30W | 30W 模式吞吐掉 30–40% |
| 散热 | 放通风处，别塞柜子 | 过 85℃ 降频，速度断崖 |
| UPS | 小 UPS 撑 10 分钟 | 无 ECC，断电可能写坏数据库页 |
| 内存预留 | 给系统和容器留 8–10 GB | OOM 杀推理进程 |
| 监控 | `tegrastats` + 温度/显存告警 | 降频了你还在奇怪为什么变慢 |
| 备份 | 模型文件、镜像、启动脚本各留一份 | 重刷后要重下几十 GB |

一条经验：**Orin 开发套件默认是 64 GB eMMC，M.2 插槽要自己装 SSD**。如果你的机器还在 eMMC 上跑，先把系统迁到 NVMe 再谈"当最终后端"。

### 10.9 embedding 放哪、怎么放

**结论：和 LLM 用同一个 Jetson Ollama，但必须改三个配置**，否则两个模型会互相踩。

#### 为什么放 Jetson，不放 Mac

| | Jetson（GPU） | Mac 16G（CPU） |
|---|---|---|
| 吞吐 | ~30–80 分块/秒 | 慢一个量级 |
| 内存成本 | 已在 64 G 预算内 | 再吃 0.6–2.3 GB，16 G 上很贵 |
| 与聊天争抢 | 有，靠队列解决 | 无 |
| 网络 | 多一跳（局域网 1–3 ms） | 零跳 |

那 1–3 ms 的局域网延迟，在单条 30–50 ms 的 embedding 耗时面前可以忽略；而 Mac 上那几百 MB 是实打实的。

#### 配置（Jetson 侧）

```ini
# /etc/systemd/system/ollama.service.d/override.conf
[Service]
Environment="OLLAMA_HOST=0.0.0.0:11434"
Environment="OLLAMA_KEEP_ALIVE=-1"        # 永不卸载
Environment="OLLAMA_MAX_LOADED_MODELS=3"  # LLM + bge-m3 + 以后的 reranker
Environment="OLLAMA_NUM_PARALLEL=2"       # 聊天 2 路并发
Environment="OLLAMA_FLASH_ATTENTION=1"
```

`KEEP_ALIVE=-1` 是这里最关键的一条。默认 5 分钟卸载，你隔一会儿问一句就要重新加载 5 GB 模型，首字延迟从 2 秒变 8 秒——很多人以为 Jetson 慢，其实是这个。

#### 调用路径：统一走 LiteLLM

Mac 上的 LiteLLM 加一条，应用只认 `http://mac:4000/v1`：

```yaml
model_list:
  - model_name: local-chat
    litellm_params: { model: ollama/qwen3:14b, api_base: http://jetson:11434 }
  - model_name: local-embed
    litellm_params: { model: ollama/bge-m3, api_base: http://jetson:11434 }
```

好处是聊天和 embedding 的日志、重试、超时都收敛在一个地方。

**批量是关键**：`/api/embed` 的 `input` 收数组，一次传 32–64 条。一条一条调，光请求开销就能吃掉一半时间。

#### 索引一致性（最容易埋雷）

embedding 模型一换，旧向量全部作废，但检索不会报错——只会悄悄变差。所以：

```sql
create table index_meta (
  id              int primary key default 1,
  embedding_model text not null,   -- bge-m3
  dimension       int  not null,   -- 1024
  normalized      boolean not null,
  built_at        timestamptz not null
);
```

启动时校验：模型名、维度、归一化方式任一不一致就拒绝服务，逼你重建索引，而不是让你在坏结果上跑一个月。

还有一条常被忽略：**入库和查询必须用同一个模型、同一套归一化**。这是 RAG 里最常见也最难查的 bug。

#### 批量摄入 vs 实时聊天

两者抢同一块 GPU，解法不是加卡，是排队：

```
上传 → Mac 解析(PDF→Markdown) → Mac 分块
     → 批量 embed(Jetson, 32/批) → 写 pgvector(Mac)
```

- 白天：摄入并发=1，聊天优先（聊天请求进来就暂停下一批发 200 ms）
- 夜间：全速跑，反正整理任务本来就在半夜

#### reranker 先别上

Ollama 只能做 bi-encoder embedding，**做不了 cross-encoder 重排**——重排要的是"每个 query-doc 对"的打分，不是向量。硬要上得单独起服务（Infinity / TEI / 自写 FastAPI）。

v1 用 **BM25 + 向量 → RRF 融合** 就够了。等你举得出"前 5 条里明明有对的却没排上"的具体例子，再加 reranker；那时它才有明确收益。

#### 实测预期

- 1500 个分块（约 300 页 PDF）：30–60 秒
- 单条 query embedding：30–50 ms
- bge-m3 常驻内存：约 1.2 GB

---

## 11. 治理与安全（对齐你的 AI 治理视角）

个人 agent 是你自己数据的"高权限代理"，它天然带来四类风险。这块正好可以按你熟悉的框架来设计：

| 风险 | 控制手段 |
|---|---|
| **越权行动** | agent 用独立身份（服务账号），最小权限；DSH 默认 `workspace-write`；破坏性操作人在环确认 |
| **数据外泄** | 数据分三级；`sensitive` 只走局域网内的 Jetson、不出公网；**注意这仍会离开 Mac 主机**，Jetson 必须算在信任边界内 |
| **记忆污染** | 写入门槛 + `inferred/confirmed` 区分 + 可查看可编辑可删除 + 变更日志 |
| **不可审计** | 每条记忆带 provenance（来源消息/文档/时间）；每次模型调用与工具调用落库；prompt/router 版本化 |
| **模型漂移** | 维护一个小回归集（50 条问答 + 20 条路由样例），换模型/prompt 前后跑一遍 |
| **单点失效** | 主机常开 + 每日备份（`memory/` + `corpus/` + Postgres dump）到异地 |

三条"必须做"的底线：

1. **记忆可删**：说"忘掉 X"就真的三处全删，并给回执。
2. **外发可见**：每次调用外部模型，日志里能查到发了哪些内容。
3. **动作可拒**：任何写操作、发送操作、花钱操作，都能一键拒绝，且默认拒绝。

---

## 12. 路线图

### 第 0 周：验证习惯（1–2 天）
- 在 Jetson 上把 Ollama（或 llama.cpp）跑起来，**实测 8B / 14B 的 tok/s 和首字延迟**——这一步决定后面所有档位怎么配
- 同一个 Ollama 拉 `bge-m3`，测一次 32 条的批量 embed 耗时——决定摄入管线怎么排
- Docker Compose 起 Open WebUI + Ollama + LiteLLM
- 导入 3–5 份最常用资料，测 RAG 质量
- 手机装 PWA，试一天
- **目的：确认"我真的会天天用"，且本地模型的体感能接受，再投入**

### 第 1–2 周：助理骨架
- FastAPI 编排 + 飞书机器人（或 Telegram）
- 画像 v1（访谈生成）+ 注入 prompt
- 资料库索引流水线（MinerU → 分块 → bge-m3 → pgvector）
- L1/L2 路由 + LiteLLM 网关
- Tailscale 组网 + `tailscale cert` + 笔记本 CLI（角色 A 纯终端）
- **验收：手机上问"我上周讨论的那个框架叫什么"，能答对并给引用；笔记本上 `pa ask` 问同一句，答案和记忆完全一致**

### 第 2–3 周：接管执行
- DSH headless 封装，做成 `run_task` 工具
- 任务工作区管理、事件流转手机进度
- 审批与反问接回手机（SDK 或简化版确认卡片）
- **验收：手机上说"把这份稿子的术语统一一下"，DSH 跑完，手机上看到 diff 并确认**

### 第 3–5 周：记忆闭环 + 多机加固
- 夜间整理 job（压缩、提炼、衰减）
- 候选确认流程（每日一条推送）
- 记忆变更摘要 + 一键删除
- 上传队列 + 索引 worker 拆进程
- 每日备份到外置盘、每周一份到笔记本
- 回归集 + 评测脚本
- **验收：一周后画像准确率主观评分 ≥ 8/10，随机抽 10 条记忆没有明显错误；拔掉 hub 的网线 25 秒内收到飞书告警；用笔记本上的备份能在 1 小时内把服务在一台临时机器上拉起来**

### 第 5 周以后：体验
- 语音链路（ASR + TTS，流式）
- 主动推送（日程、待办、整理结果）
- 笔记本本地执行器（角色 B，hub 派任务到笔记本跑 DSH）
- 成本面板、审计面板

---

## 13. 容易踩的坑

1. **把画像塞进向量库** → 会漂移、会丢、改不了。画像必须是结构化文本。
2. **全靠模型自动抽取记忆** → 三个月后画像里全是错的。必须有人工确认环节。
3. **让本地小模型做编排/工具调用** → 它做不好。本地模型只做"读和写"，不做"规划"。
4. **路由让大模型判** → 每次多 1–2 秒和一笔钱。用特征 + 轻量分类器。
5. **不设预算** → 一次路由误判可能把整天的额度烧光。
6. **手机端同步等待长任务** → 必然超时。一律异步 + 推送。
7. **DSH 用 full-access** → 远程入口 + 全权限 = 灾难。默认 `workspace-write`，必要时人工开。
8. **跑在主力机上** → 一休眠就失联。用常开小主机。
9. **不做备份** → `memory/` 丢了你几个月的心血就没了。每日异地备份。
10. **笔记本和主机各跑一份、双向同步记忆** → 双主必冲突，画像会撕裂。记忆只留中心，笔记本按终端用。
11. **拿 Syncthing 同步整个项目目录** → 索引和 SQLite 文件被互相同步会直接损坏。同步白名单只放文档和笔记。
12. **把模型和数据库放在 eMMC / SD 卡上** → 写坏是迟早的事，容量也不够。先迁 NVMe。
13. **指望 Jetson 当编译机** → 它是 ARM，跑出来的产物和你 x86 的目标不是一回事。代码类任务回桌面。
14. **一次接太多东西** → 先跑通"手机问、有记忆、能查资料"三件事，再加执行。

---

## 14. 参考

**DSH（执行层）**
- headless 一次性任务：`dsh --profile headless --json`，支持 `--session-id` 续跑、`--permission-mode`、`--approval-policy`
- Python SDK：<https://pypi.org/project/deepseek-harness-sdk/>（MIT，Python ≥3.10，自带运行时）
- 仓库：<https://github.com/deepseek-ai/deepseek-harness>

**记忆层**
- Letta 自托管：<https://docs.letta.com/self-hosting/>
- mem0：<https://docs.mem0.ai/open-source/overview>
- Graphiti / Zep CE 弃用说明：<https://help.getzep.com/faq.html>
- Cognee：<https://www.cognee.ai/self-hosted-ai-memory-layer>
- LangMem：<https://github.com/langchain-ai/langmem>

**前端 / 助手**
- Open WebUI 记忆：<https://docs.openwebui.com/features/chat-conversations/memory>
- Open WebUI 许可：<https://docs.openwebui.com/license>
- Khoj：<https://github.com/khoj-ai/khoj>
- LibreChat 记忆：<https://www.librechat.ai/docs/features/memory>

**手机个人 agent**
- 拾忆：<https://github.com/JIUSIS/shiyi-agent>
- Muse：<https://github.com/Zer0Qing/Muse>
- OpenClaw：<https://docs.openclaw.ai/>
- LangBot：<https://langbot.app/en>

**路由**
- LiteLLM 标签路由：<https://docs.litellm.ai/docs/proxy/tag_routing>
- RouteLLM：<https://github.com/lm-sys/RouteLLM>
- semantic-router：<https://www.aurelio.ai/semantic-router>

**接入**
- 飞书事件订阅（长连接）：<https://open.feishu.cn/document/server-docs/event-subscription-guide/overview>
- Tailscale Funnel：<https://tailscale.com/docs/features/tailscale-funnel>
