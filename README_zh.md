# codex-whip

[English](./README.md) | 中文文档

**把本地 OpenAI Codex CLI 驯化成静默、强约束的执行工蜂，作为默认执行层接入 Google Antigravity 与 Claude Code。**

> 由你喜欢的主控 Agent（**Gemini 4 Neon** 或 **Claude Opus**）负责思考规划、拍板前对比、验收和与你对话；**鞭策 Codex（`gpt-6.2-sol` / `gpt-6.3-astra`）**吃满你的 Pro 订阅额度去干重活、做联网调研和封顶只读审查，同时彻底挡住它的“怪话”和历史垃圾，绝不污染主对话上下文。

---

## 为什么做 `codex-whip`？

同时用着 Codex Pro 和 Antigravity / Claude Code 时，最常见的 6 个痛点：
- **被动 Skill 经常被忘掉**：不每次嘴上提醒“叫 codex”，主 Agent 就会习惯性自己埋头写代码。
- **语料污染**：Codex 中间输出冗长、偶尔跑题说怪话，直接塞进主对话会稀释主模型注意力。
- **历史列表爆炸**：自动化派活把 Codex CLI / App 侧边栏塞满一次性临时记录。
- **记忆 vs 上下文腐烂（Context Rot）**：纯无状态返工太慢，一直用同一个会话又越聊越蠢。
- **改越界 & 无意义审查死循环**：工蜂顺手改了不该动的文件，或者模型互相吹毛求疵无限拉扯。
- **现有方案过重**：为了调个 `codex exec` 还要搭常驻 daemon / MCP 服务和数据库。

`codex-whip` 用 **零常驻服务 + 原生 Antigravity 插件（可在设置一键开关）+ 共用 Claude Code Skill + 跨平台脚本 + 严格 6 字段 JSON Schema** 一次性解决上述问题。

---

## 工作流架构

```mermaid
flowchart LR
    U["你（提需求 & 拍板）"] --> M["主控 Agent（Antigravity / Claude Code）"]
    R["常驻路由规则（rules/AGENTS.md）"] -.-> M
    M -->|"1. Brief + --allow-path / --image / --search"| W["run_codex.sh / .ps1"]
    W -->|"2. workspace-write / --worktree / --mode review"| C["Codex CLI（Sol / Astra）"]
    C -->|"原始过程日志"| L["/tmp/codex-whip-latest.log（侧边终端 tail -F 围观）"]
    C -->|"3. --output-schema 6字段JSON + 越界检查"| M
    M -->|"4. 独立验收（git diff + 测试）"| V["封顶 2 轮独立 Review（--mode review 硬只读 Sol）"]
    V -->|"5. 清理会话（--delete）& 精简汇报"| U
```

---

## 核心特性

- **默认自动派活（可一键开关）**：以 **原生 Antigravity Plugin**（`plugin.json` + ~14 行 `rules/AGENTS.md` + `skills/codex-whip/SKILL.md`）形式安装，**默认开启**——方案明确后自动将成块代码、大范围调研与独立审查派给 Codex，微小改动和决策留在主控；随时可在 **Antigravity Settings → Plugins** 一键开关。
- **网络与搜索（Bash）**。Run 模式默认开启实时网页搜索和 shell 网络访问。`--no-search` 关闭搜索，`--offline` 同时关闭两者。Review 使用 `-s read-only --ephemeral`，可通过 `--search` 开启实时搜索。
- **远程配置（`--remote`）**。从 `${CODEX_WHIP_HOME:-$HOME/.codex-whip}/remotes/` 加载 JSON 配置，将远程协作约定加入提示词，并报告日志中观察到的命令。协作约定不提供内核隔离。
- **Pointer-first 薄 Brief 防断流（`--context-file`）**：已有 `plan.md` / 设计文档一律通过可重复 `--context-file <path>` 传路径让 Codex 直接从磁盘读，Brief 严控 ≤50 行，彻底避免主模型单轮吐几千字撞 90–110s 代理 SSE 断流。
- **脏仓友好的 Git 越界检查（`--allow-path` Scope Gate）**：可重复传入允许改动的相对路径前缀；启动前先对已有脏文件计算 `(staged_blob, worktree_sha256)` 基线指纹，结束后**只校验本次运行新增或变动的文件**及 `HEAD` 稳定性，既彻底消除脏仓库误报，又能在越界改动或偷跑 commit 时以退出码 `3` 精准拦截。
- **多对话并行日志隔离**：除 `/tmp/codex-whip-latest.log` 外，每个带 `--label` 的任务自动生成独立软链 `/tmp/codex-whip-<label>.log`，多对话并行派发互不覆盖，侧边终端可按任务名分别 `tail -F`。
- **防语料污染（两层输出）**：所有啰嗦日志落盘到 `/tmp/codex-whip-latest.log`（侧边终端实时 `tail -F` 围观），主 Agent 只收严格 6 字段 JSON 回执（`status`、`summary`、`files_changed`、`checks`、`evidence_refs`、`risks_or_open_questions`）。
- **双主控共享命名账本**：Antigravity 和 Claude Code 共用 `~/.codex-whip/sessions.tsv`。在 Antigravity 起的 `auth-v2` 任务，换新对话或切到 Claude Code 直接喊名字就能续跑，无需记 UUID。
- **隔离写（`--worktree`）+ 后台异步不中断讨论**：短任务同步等结果；长任务走宿主原生后台模式（Antigravity `WaitMsBeforeAsync: 500` / Claude Code `run_in_background`）配合 `--worktree`，立刻把对话权还给你继续讨论，跑完自动通知验收。
- **内置护栏与成本观测**：进程组级 `--timeout`（默认 `600s`，超时退出码 `124`）、自动统计 `codex_duration_sec` 和 `codex_tokens`、支持多张 `--image` 原图直传、一键弹出终端接管交互（`open_codex.sh` / `open_codex.ps1`）、`--delete` / `--cleanup-all` 清理历史。
- **全平台支持**。macOS / Linux 使用 Bash 和 Python 3，Windows 使用 PowerShell 和免管理员权限的目录联接安装。PS1 尚未同步到 v4。

---

## 3 步快速上手

### 前置条件
- 本机已安装并登录 [OpenAI Codex CLI](https://github.com/openai/codex)（脚本自动探测 `PATH`、macOS ChatGPT 桌面端内置路径，也支持 `CODEX_BIN` 环境变量）。
- Google Antigravity 和/或 Claude Code。

### 安装（macOS / Linux）

```bash
git clone https://github.com/EddyHai57/codex-whip.git
cd codex-whip
./install.sh          # 安装为 Antigravity 插件 + Claude Code Skill
# 或只装一边：./install.sh --antigravity  |  ./install.sh --claude
```

### 安装（Windows PowerShell）

```powershell
git clone https://github.com/EddyHai57/codex-whip.git
cd codex-whip
.\install.ps1         # 免管理员权限同时接入 Antigravity 插件 + Claude Code Skill
# 或只装一边：.\install.ps1 -Antigravity  |  .\install.ps1 -Claude
```

*(Claude Code 如需开启同款默认自动路由，可将 [`rules/AGENTS.md`](./rules/AGENTS.md) 的内容粘贴进 `~/.claude/CLAUDE.md`。)*

### 侧边终端实时围观 Codex 输出（可选）

- **macOS / Linux**：
  ```bash
  tail -F /tmp/codex-whip-latest.log
  ```
- **Windows PowerShell**：
  ```powershell
  Get-Content "$env:TEMP\codex-whip-latest.log" -Wait
  ```

---

## 日常怎么用

装好后重启 Antigravity 开新对话，直接自然沟通即可：

- **默认自动派活**：和 Neon / Opus 聊完方案说一句*「行，按这个方案开工」*，主控就会自动写 Brief 派 Codex 去实现（需要主控自己改时，说一句*「这个你自己直接改」*即可覆盖）。
- **按名续跑（跨对话 / 跨工具通用）**：*「接着 `billing-v2` 那个 codex 会话，按我们刚聊的方案动手改。」*
- **发图找 Astra 查硬骨头**：*「把这张报错截图发给 astra（`xhigh`），定位一下根因。」*
- **后台异步不中断讨论**：*「把这个重构扔后台让 codex 带着 `--worktree` 和 `--allow-path src/pipeline` 去跑，咱们继续聊下一个模块。」*
- **亲自接管终端**：*「帮我在终端里打开 `billing-v2` 那个 codex 对话。」*
- **里程碑收尾清理**：*「这块验完了，把 `billing-v2` 删掉」* 或 *「清理所有未删的 codex 会话。」*

调用 `lab` 远程配置（`remotes/lab.json`），并为本次运行追加一个只读路径。

```bash
./skills/codex-whip/scripts/run_codex.sh --remote lab --remote-ro /data/shared \
  --prompt-file /tmp/remote-brief.md
```

---

## Harness 设计理念

1. **硬约束胜过口头提醒**：与其求模型“请言简意赅、别改别的文件”，不如用 `--output-schema` 锁输出、`--mode review` 物理锁只读、`--allow-path` 校验真实 Git 路径、`--worktree` 隔离改动、进程组超时锁挂死。
2. **只信真证据，不盲信口头汇报**：主控永远核验真实的 `git diff`、单测结果和 `file:line` 引用。
3. **人审闭环的受控自进化**：禁止 Agent 无人看管地自改规则（防止规则膨胀与自我放水）；只在真实踩坑重复 ≥ 2 次时，优先把经验升级为脚本/Schema 硬门禁，经人确认并重测后再定版，定期删掉过时补丁。

---

## 开源协议

[MIT](./LICENSE) © 2026 EddyHai57
