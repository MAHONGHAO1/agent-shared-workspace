---
name: shared-workspace
description: >-
  Shared memory for multiple coding agents: init workspace, query/add/update
  tagged experiences, stage/promote/dismiss inbox candidates, record handoffs,
  create projects by SOP, guard dirty working trees, and commit to local Git
  with cross-process file locking.
---

# Shared Workspace Skill（中文参考模板）

> 提示：可直接安装的完整技能包（自带 `scripts/workspace_tool.py`）位于仓库 [`skills/shared-workspace/`](../skills/shared-workspace/)。

把「共享记忆」做成可执行的并发安全 CLI，而不是让每个 Agent 每次都读一遍全局文档。

## 前提

- 工作空间根目录由环境变量 `AGENT_WORKSPACE_ROOT` 指定；未设置时用当前目录。
- 工具：已安装 CLI 时直接调用 `agent-workspace <command>`；使用技能包时调用 `python <this-skill-dir>/scripts/workspace_tool.py <command>`（仅依赖 Python 标准库，内置 `.workspace.lock` 跨进程文件锁）。
- 首次使用运行 `init --lang zh` 或 `init --lang en`，自动生成骨架文档、`记忆收件箱.md` / `INBOX.md` 与 `workspace.config.json`。

## 什么时候用

| 时机 | 命令 |
| --- | --- |
| 初始化新工作空间 | `init --lang zh`（英文骨架传 `--lang en`） |
| 排查问题、用新库、改配置前 | `exp search "关键词"` / `exp search --tag 标签`，命中后 `exp get EXP-编号` |
| 暂存待确认的经验候选（两阶段治理） | `inbox add --title ... --source "<agent>" --tag "t1,t2" --phenomenon ... --cause ... --solution ...` |
| 查看、提升或驳回收件箱候选 | `inbox list --status pending`（或 `--status dismissed`），确认后 `inbox promote INBOX-001` 或 `inbox dismiss INBOX-001 --reason "..."` |
| 一键体检工作区健康状态 | `doctor`（或 `doctor --strict`） |
| 明确验证并写入全局经验 | `exp add --title ... --tag "t1,t2" --phenomenon ... --cause ... --solution ... --criteria ...` |
| 同一问题有新证据 | `exp update EXP-编号 --note "新证据"`，不另开条目 |
| 阶段完成 / 暂停 / 换 Agent | `handoff <编号> --agent ... --status ... --done ... --evidence ... --todo ...` |
| 新建项目 | `project new "名称" --owner "agent"`，不手动建目录 |
| 任务结束 | `guard` 巡检并 `commit -m "说明"`，禁止把改动留在未提交工作树 |

## 规则

1. 所有写操作均通过 CLI 完成，依赖文件锁避免多 Agent 并发冲突。
2. 交接只写「已完成 / 证据 / 未完成 / 下一步」，不写流水账。
3. 经验一条一件事；项目细节用 `--sink <编号>` 下沉到项目文档，全局只留一行结论和指针。
4. 没有新经验不要凑条目；同类问题优先 `exp update`。

## 命令速查

```bash
export AGENT_WORKSPACE_ROOT=/path/to/workspace
agent-workspace init --lang zh
agent-workspace status --guard
agent-workspace exp search "关键词" --tag docker
agent-workspace exp search --list-tags
agent-workspace exp get EXP-001
agent-workspace exp add --title "..." --tag "docker,linux" --phenomenon "..." --cause "..." --solution "..." --criteria "..."
agent-workspace exp update EXP-001 --note "..."
agent-workspace inbox add --title "..." --source "antigravity" --tag "windows" --solution "..."
agent-workspace inbox list --status pending
agent-workspace inbox promote INBOX-001 --agent "user"
agent-workspace inbox dismiss INBOX-002 --reason "一次性问题"
agent-workspace doctor --strict
agent-workspace handoff 001 --agent codex --status "..." --done "..." --evidence "..." --todo "..."
agent-workspace project new "项目名称" --owner codex
agent-workspace guard
agent-workspace commit -m "docs: ..."
```
