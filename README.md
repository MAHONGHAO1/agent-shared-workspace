<!-- Copywriting note: Lead with strengths and measured numbers. State scope once, in the closing 'Where it fits' section. Do not use self-labels like honest/candid/坦诚/老实/不宣称. -->
# Agent Shared Workspace

**同时用几个 Coding Agent，别让它们各记各的、同一个坑踩三遍。**

**简体中文（默认）** | [English](README.en.md)

[![Tests](https://github.com/MAHONGHAO1/agent-shared-workspace/actions/workflows/tests.yml/badge.svg)](https://github.com/MAHONGHAO1/agent-shared-workspace/actions/workflows/tests.yml)
[![PyPI version](https://img.shields.io/pypi/v/agent-shared-workspace.svg)](https://pypi.org/project/agent-shared-workspace/)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-stdlib%20only-brightgreen.svg)](#)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![互动展示页](https://img.shields.io/badge/interactive-mahonghao1.github.io%2Fworkspace-c43c1c.svg)](https://mahonghao1.github.io/workspace/)

这是我在电脑上同时混用 Codex、Claude Code、Antigravity、DeepSeek Harness 做项目时，被「多端失忆」折磨出来的纯文本共享记忆工具（当前版本 **`v0.4.1`**，只用 Python 标准库，零外部依赖）。

不想先装，可以先去 [网页互动展示页](https://mahonghao1.github.io/workspace/) 点几下，直接看多个 Agent 怎么接力、怎么抢锁、怎么查踩坑库。

---

## 一、为什么普通 `AGENTS.md` 和向量数据库都差一口气？

当你同时开着三四个 Coding Agent 做同一批项目时，很快就会撞上这几个现实麻烦：

- 同一个环境坑，昨天 Codex 踩完，今天换 Claude Code 从头再踩一遍；
- 想把当前进度交接给下一个 Agent，只能人工复制一大段聊天记录；
- 大家都直接去改同一份 Markdown？两个 Agent 并行跑起来，项目编号撞车、文件写一半撕裂；
- 上一套向量数据库（RAG）做记忆？召回像抽盲盒——搜错了不知道为什么搜出这条，想手动改一句还得重算 embedding，Agent 随手写进来的垃圾经验更是悄无声息越积越多。

这套工具选了最朴素、透明的做法：**所有长期记忆就是本地仓库里人能直接看懂、直接改的几份 Markdown；所有 Agent 通过同一个带跨进程文件锁的零依赖 CLI / MCP 读写；Git 负责版本、Diff 和回滚。**

| 怎么选记忆方案 | 手写一份 `AGENTS.md` | 向量数据库 / 云端 RAG | **agent-shared-workspace（MIT）** |
| :--- | :--- | :--- | :--- |
| **人能不能直接看懂、直接改** | 能，但越堆越长 | 召回碎片黑盒，难查难改 | **纯文本 Markdown，人直接读改 + Git Diff 回滚** |
| **多 Agent 并发写安全吗** | 没锁，并发易撞编号/覆盖 | 靠独立服务 | **内置 `.workspace.lock`（Windows `msvcrt` / Linux `fcntl`）** |
| **怎么防止 Agent 乱写垃圾记忆** | 靠自觉 | 静默入库，越用越脏 | **两阶段收件箱：未确认先落 `inbox`，你点头才进正式 `EXP`** |
| **省不省开局 Token** | 整份塞进上下文白烧 Token | 额外配 embedding 服务 | **`brief` 一跳吐出脱敏冷启动包 + 零缓存内存 BM25 中英检索** |
| **安装有多重** | 0 | 数据库 + 模型/API 依赖 | **Python 3.9+ 标准库，0 第三方依赖** |

---

## 二、`v0.4.0` 最常用的 4 个顺手设计

1. **多 Agent 并发写，不撞号、不撕文件**：所有写操作（建项目、记坑点、写交接、提交）统一抢 `.workspace.lock` 跨进程排他锁，同进程嵌套可重入不死锁；8 进程真实并发压测下编号连续无损。
2. **两阶段记忆防污染（`inbox → promote`）**：Agent 跑完发现一条疑似坑点，先放进 `记忆收件箱.md`（`INBOX-XXX`）暂存；你扫一眼觉得真有长期价值，一条命令原子提升成正式 `EXP-XXX`（或者并入老条目、下沉进单个项目，不值钱的直接 `dismiss` 驳回），彻底避免核心记忆越写越臭。
3. **人看人的，Agent 看 Agent 的（同源双视 + 中英 BM25）**：同一份本地记忆，`digest` 给你生成按领域归类的清爽总览；`brief` 给 Agent 吐出按预算裁剪、自动屏蔽个人隐私文档的脱敏冷启动包；内置零缓存内存 BM25 与中英双向同义词（比如搜「黑屏」能召回 `webgl`），`exp recommend` 还能按当前项目自动推最相关老坑。
4. **四端一行接入 + 本地安全红线**：`setup --hooks` 可预览并带 `.bak` 备份接入 Claude Code / Codex / Cursor / Antigravity / DeepSeek Harness；`hook install` 挂上本地 `pre-commit`，只拦 EXP 结构损坏、标签违规和明文密钥误提交，不卡日常开发。

![Real CLI Demo](docs/assets/cli-demo.png)

---

## 三、一行安装（4 种方式任选）

### 1. CLI 与全局命令（推荐）
```bash
uv tool install agent-shared-workspace   # 或 pip install agent-shared-workspace
agent-workspace --help
```

### 2. MCP Server（零外部依赖，Cursor / Claude Desktop / Antigravity 直接挂）
不用 clone 仓库，直接用 `uvx` 拉起：
```json
{
  "mcpServers": {
    "agent-shared-workspace": {
      "command": "uvx",
      "args": ["agent-shared-workspace"],
      "env": {
        "AGENT_WORKSPACE_ROOT": "/path/to/your-workspace"
      }
    }
  }
}
```

### 3. Agent Skill（`skills.sh` / Codex / Claude Code / Antigravity / Cursor）
```bash
npx skills add MAHONGHAO1/agent-shared-workspace
```

### 4. Claude Code 插件 / DeepSeek Harness 插件包
- **Claude Code**：`/plugin marketplace add MAHONGHAO1/agent-shared-workspace` → `/plugin install agent-shared-workspace`
- **DeepSeek Harness**：仓库内置即用包位于 [`integrations/deepseek-harness/`](integrations/deepseek-harness/)（`dsh-agent-shared-workspace`）

---

## 四、30 秒本地跑通一遍

```bash
# 1. 指定共享工作空间目录（不设默认当前目录）
export AGENT_WORKSPACE_ROOT=~/agent-workspace
# Windows PowerShell: $env:AGENT_WORKSPACE_ROOT="D:\agent-workspace"

# 2. 初始化骨架文档、workspace.config.json、.gitignore 与本地 Git（英文传 --lang en）
agent-workspace init --lang zh

# 3. 建一个新项目并自动登记（绝不重号）
agent-workspace project new "API网关改造" --owner codex

# 4. 记一条待确认坑点到收件箱，确认后提升为正式 EXP-001
agent-workspace inbox add --title "容器挂载卷非root写入报EACCES" --tag "docker,linux" --source "claude-code"
agent-workspace inbox promote INBOX-001

# 5. 下一个 Agent 开工前：查老坑 / 拉省 Token 的冷启动包
agent-workspace exp search "权限" --tag docker
agent-workspace brief --project 001 --budget 2000

# 6. 收尾写交接、巡检并提交本地 Git
agent-workspace handoff 001 --agent "codex" --status "限流联调完成" --done "令牌桶+12项单测" --evidence "pytest 12/12" --todo "灰度发布"
agent-workspace guard
agent-workspace commit -m "docs: 初始化工作区并沉淀 EXP-001"
```

> 不安装直接从仓库源码试用：把 `agent-workspace` 换成 `python src/workspace_tool.py`。

<details>
<summary>展开：目录结构、完整 24 条命令手册与各 Agent 入口表</summary>

### 目录结构（`--lang zh` / `--lang en` 自动对齐）

| 角色 | 中文骨架（`--lang zh`） | 英文骨架（`--lang en`） |
| :--- | :--- | :--- |
| 规则入口 | `AGENTS.md` | `AGENTS.md` |
| 项目登记表 | `全局工作台.md` | `WORKSPACE.md` |
| 经验索引与正文 | `全局复用与踩坑日志.md` | `EXPERIENCES.md` |
| 建项规范 | `新项目创建SOP.md` | `NEW_PROJECT_SOP.md` |
| 两阶段记忆收件箱 | `记忆收件箱.md` | `INBOX.md` |
| 文件名映射配置 | `workspace.config.json` | `workspace.config.json` |

### 完整命令表

| 命令 | 作用 |
| :--- | :--- |
| `--version` | 打印 CLI 版本 |
| `init [--lang zh\|en] [--no-git]` | 幂等初始化骨架文档、配置、`.gitignore` 与 Git（不覆盖已有文件） |
| `brief [--project 编号] [--budget 3000] [--json]` | **Agent 视图**：一跳拉取脱敏冷启动包（严禁读取个人隐私档案） |
| `digest [--write] [--days 7] [--json]` | **人类视图**：按领域生成清爽可读总览，不拖 `#tag` 尾巴 |
| `status [--guard] [--json]` | 查看活跃项目与 Git 状态；`--guard` 有未提交改动返回退出码 1 |
| `guard [--warn-only]` | 轻量未提交巡检（干净返回 0，脏返回 1；`--warn-only` 恒返 0） |
| `hook install\|uninstall\|status [--force]` | 管理本地 `.git/hooks/pre-commit` 红线守卫（只拦 EXP 损坏 / 标签违规 / 明文密钥） |
| `check-staged [--json]` | 无锁只读检查暂存区红线（供 `pre-commit` 调用，永不死锁） |
| `doctor [--strict] [--json]` | 全面只读体检：配置、核心文档、EXP 一致性、标签规范、日志体积、收件箱积压与锁忽略保护 |
| `exp search [关键词] [--tag 标签] [--list-tags] [--json]` | 零缓存内存 BM25 + 中英同义词检索，或列出全部标签统计 |
| `exp recommend [--project 编号] [--query "..."] [--top 5] [--json]` | 按项目上下文或描述推荐最相关历史 EXP |
| `exp get EXP-001 [--json]` | 查看指定经验的索引与正文详情 |
| `exp add --title ... [--tag a,b] [--sink P001]` | 沉淀新经验（标题保持纯人话，标签收口正文），自动顺号 |
| `exp update EXP-001 --note ...` | 给老经验补新证据，不重复开条 |
| `inbox add --title ... [--source ...] [--tag ...]` | 暂存候选经验到收件箱（`INBOX-XXX`） |
| `inbox list [--status pending\|promoted\|dismissed\|all] [--json]` | 按状态筛选收件箱条目 |
| `inbox promote <INBOX-ID...> [--tag ...] [--merge-into EXP-XXX] [--sink ...]` | 原子提升单条或多条候选为正式 `EXP-XXX`（支持并入老条与项目下沉） |
| `inbox dismiss <INBOX-ID> [--reason ...]` | 驳回低价值候选并保留审计状态 |
| `inbox archive [--dry-run]` | 迁出已处理条目保持收件箱轻量，后续编号不撞车 |
| `project list [--json]` | 列出全部 `Project_XXX_` / `ProjectXXX_` 项目与最大编号 |
| `project new <名称> --owner <agent>` | 按 `compact` 或 `five_folders` 模板建目录并同步登记表与索引 |
| `project update <编号> --status ...` | 同步更新项目说明与全局登记表状态 |
| `project audit [编号] [--top 10] [--min-dup-mb 5] [--json]` | 只读磁盘体检：排查可重建缓存与 SHA-256 重复大文件 |
| `handoff <编号> --agent ... --status ... --done ...` | 写入结构化交接并原子同步项目文档与登记表 |
| `setup [--client all\|claude\|codex\|cursor\|antigravity\|dsh] [--hooks] [--write]` | 接入向导：默认只读预览各端配置与 Claude Code hooks，`--write` 带 `.bak` 幂等写入 |
| `commit -m <说明>` | 暂存并提交工作空间改动（自动排除 `.workspace.lock`） |

### 接入各 Agent 的薄入口

把 [`examples/AGENTS-snippet.md`](examples/AGENTS-snippet.md) 里的短约定贴进各 Agent 入口（只写“什么时候调哪个命令”，别把整本笔记塞进系统提示词）：

| Agent | 启动入口 |
| :--- | :--- |
| Codex | `~/.codex/AGENTS.md` |
| Claude Code | `~/.claude/CLAUDE.md` |
| DeepSeek Harness | `~/.dsh/AGENTS.md` |
| Antigravity | `~/.gemini/config/GEMINI.md` 或 `<workspace>/.agents/skills/shared-workspace/SKILL.md` |
| WorkBuddy | `~/.workbuddy/MEMORY.md` + `~/.workbuddy/mcp.json` |

</details>

---

## 五、适用场景

- **最适合**：在同一台电脑上混用两个以上 Coding Agent，单人或小团队维护几十到几百条高密度实战经验。
- **检索方式**：BM25 + 中英同义词 + 标签 + 编号，结果看得懂、改得动；面向上万篇文档的语义联想检索更适合向量库。
- **跨机器**：本地优先，跨机靠 Git push/pull 同步；多人实时协同、细粒度权限和云端审计需要服务端方案。
- **只用一个 Agent 时**：手写一份 `AGENTS.md` 通常就够，开始多 Agent 接力时再接入。

---

## 六、测试与可靠性

```bash
python -m unittest discover -s tests -v
cd integrations/deepseek-harness && npm run check
```

仓库内置 **47 项 Python 端到端单测 + 4 项 Node DSh 插件校验**（全在临时目录运行，绝不碰真实工作区），在 **Ubuntu + Windows** 双平台 CI 实跑通过，重点覆盖：8 进程真实并发写压测、锁超时保护、`brief`/`digest` 隐私边界、BM25 同义词召回、两阶段 `inbox` 提升/归档、`pre-commit` 红线守卫，以及双帧格式 UTF-8 MCP stdio 完整协议测试。

[互动展示页](https://mahonghao1.github.io/workspace/) · [English README](README.en.md) · [变更记录](CHANGELOG.md) · [MIT 协议](LICENSE)
