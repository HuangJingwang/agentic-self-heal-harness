# Agentic Self-Heal Harness（代理工程自愈底座）

> **零第三方核心依赖、MIT 协议开源的通用工程自愈框架：**  
> **自动验证 → 不可变证据归档 → 确定性故障归因 → 隔离 `git worktree` 派发 AI 修复 → 复验与护栏校验 → 追加式账本防循环熔断。**

[![CI](https://github.com/HuangJingwang/agentic-self-heal-harness/actions/workflows/ci.yml/badge.svg)](https://github.com/HuangJingwang/agentic-self-heal-harness/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/HuangJingwang/agentic-self-heal-harness?color=2d56c8)](https://github.com/HuangJingwang/agentic-self-heal-harness/releases/latest)

[English](README.md) | 简体中文 · [架构深度拆解（博客）](https://www.asterh.me/posts/agentic-self-heal-harness-design)

![Agentic Self-Heal Harness Studio 控制台实景](docs/assets/studio-preview.png)

---

## 核心价值

将 AI 编程代理直接接入自动化测试或线上告警时，最常见的工程风险有三类：
1. **污染主工作区**：Agent 直接修改当前开发目录甚至误操作 `main` 分支；
2. **无限死循环烧 Token**：面对设计冲突或不可自动解决的问题，反复重试却始终无法收敛；
3. **缺少可审计证据**：每次验证现场、脱敏日志、代码 Diff 和状态转移难以回溯。

**Agentic Self-Heal Harness** 使用纯 Python 标准库（零第三方核心依赖）提供了一套开箱即用的 6 阶段受控闭环：

1. **可插拔验证引擎（`verifier.py`）**：内置 `ShellCheck`（单测/构建命令）、`HttpCheck`（状态码/延迟/JSON 断言）、`ContractCheck` / `JsonSchemaCheck`（契约漂移检测）和 `LogPatternCheck`（日志错误模式阈值）。
2. **不可变证据仓库（`evidence.py`）**：每次运行落盘 `evidence/<run_id>/`（含 `manifest.json`、`checks.json`、经 `SecretRedactor` 自动脱敏的 `artifacts/`、`summary.md`），支持历史查询与基线回归对比。
3. **确定性归因与指纹引擎（`triage.py`）**：剥离时间戳、UUID、随机临时路径与行号抖动，生成跨运行稳定的 `FailureFingerprint`，归类为 `code_bug` / `contract_drift` / `flaky_env` / `config_error` / `design_escalation`，并结合历史复发频率决定自动派发或升级人工决策。
4. **真实 Git Worktree 隔离管理（`worktree.py`）**：为每张工单创建独立 `autofix/<ticket_id>` 分支与独立 `git worktree` 目录（支持 `worktree_bootstrap` 自动软链 `.venv`/`node_modules` 与初始化命令），通过 `git -c core.quotepath=false status --porcelain -uall` 彻底封堵未跟踪子目录绕过，要求复验必须存在真实代码改动并回归全量必需检查，**绝不污染主工作区与 `main` 分支**。
5. **跨进程追加式审计账本与多层熔断器（`ledger.py` + `io_utils.py`）**：基于 `fcntl.flock` / `msvcrt.locking` 跨进程文件锁与 `fsync` 原子写实现严格状态机与原子占槽（`queued → running → verifying → pending_review | resolved | needs_decision | circuit_broken`），内置单指纹最大尝试次数、冷却窗口、全局预算上限与基于单调事件序号的修复后复发熔断。
6. **反思式重试、反测试作弊与 OTel Trace 控制台（`orchestrator.py` + `server.py` + `web/`）**：第 2 次及以上重试自动注入脱敏后的前次失败反思（Prior Attempt Critique）；Diff 护栏拦截净删除断言以及 `@unittest.skip` / `pytest.mark.skip` / `xfail` / `.skip(` / `#[ignore]` 绕过；提供亮/暗双主题暖纸编辑台风格 Studio、运行基线对比（`/api/runs/<id>/compare`）与 OpenTelemetry GenAI Span 导出（`/api/runs/<id>/otel`）。

---

## 架构闭环

```mermaid
flowchart LR
    A["1. 自动验证\nShell / HTTP / Contract / Log"] --> B["2. 不可变证据归档\n自动脱敏 + 基线对比"]
    B -->|全绿通过| Z["归档结束"]
    B -->|发现失败| C["3. 确定性故障归因\n归一化指纹 + 5 类根因分类"]
    C -->|设计升级 / 复发| H["转人工决策\n生成决策摘要"]
    C -->|允许自愈| D["4. 多层熔断门禁\n单指纹次数 / 冷却 / 全局预算"]
    D -->|熔断开启| CB["Circuit Broken\n拒绝继续烧 Token"]
    D -->|熔断关闭| E["5. 隔离 Git Worktree\nautofix/<ticket_id> + AgentAdapter"]
    E --> F["6. 隔离复验与护栏检查\n重跑校验 + 爆炸半径护栏"]
    F -->|验绿且合规| PR["仅在隔离分支提交\n进入 Pending Review"]
    F -->|失败或越界| L["写入追加式账本\n触发熔断或升级人工"]
```

---

## 60 秒快速体验

### 1. 一键运行真实双场景 Git Worktree 端到端 Demo

无需安装任何第三方依赖，在临时 Git 仓库中真实走完「可修复代码 Bug 自愈」与「顽固冲突触发熔断」两大场景：

```bash
python3 examples/run_e2e_demo.py
```

### 2. 启动 Studio Web 控制台（内置一键故障注入演示）

```bash
pip install --no-deps -e .
heal-harness serve --port 8792 --demo-mode
# 或免安装直接启动：
PYTHONPATH=src python3 -m self_heal_harness serve --port 8792 --demo-mode
```

浏览器打开 `http://127.0.0.1:8792`，依次点击 **Inject Bug & Auto-Heal** 与 **Trip Circuit Breaker**，即可实时观察：
- 故障检测 → 证据归档 → Worktree 隔离修复 → 复验通过 → Diff 高亮审阅 → 人工 Approve；
- 顽固冲突连续失败 → 达到 `max_attempts_per_fingerprint` → Circuit Breaker 精准熔断并产出人工决策摘要。

### 3. 接入你自己的仓库

```bash
heal-harness init --dir /path/to/your-repo
heal-harness verify --config harness.yaml
heal-harness heal --config harness.yaml --adapter antigravity
heal-harness ledger
heal-harness tickets
heal-harness review <ticket_id> --show-diff --approve
heal-harness breaker reset --fingerprint <fp> --note "已修复根因"
heal-harness worktree cleanup
```

`heal-harness heal` 返回精准退出码：`0`（全部通过或已产出待审补丁）、`2`（触发熔断或需人工决策）、`1`（未收敛或运行异常）。配置解析优先使用可选 `PyYAML`，未安装时自动回退至严格内置 YAML 子集解析器（遇不支持语法抛出精确行号错误，绝不静默截断）。

---

## 内置 Agent 适配器对比

| 适配器 | 通信方式 | 环境变量 / 配置要求 | 适用场景 |
| :--- | :--- | :--- | :--- |
| `AntigravityAdapter` | HTTP+JSON（注入 `worktreePath` + 指数退避轮询至终态） | `ANTIGRAVITY_LS_ADDRESS`、`ANTIGRAVITY_CSRF_TOKEN` | 对接 Antigravity 编排会话 |
| `CodexCLIAdapter` | 托管子进程（`codex exec --sandbox workspace-write -c approval_policy=never -` + stdin 传 prompt） | PATH 中存在 `codex` | 无头 Codex CLI 自动修复 |
| `ClaudeCodeAdapter` | 托管子进程（`claude -p --permission-mode acceptEdits --max-turns 15` + stdin 传 prompt） | PATH 中存在 `claude` | 无头 Claude Code CLI 自动修复 |
| `ShellAgentAdapter` | 托管子进程命令模板（白名单占位符替换 `{worktree}`、`{prompt_file}`） | `command_template` 参数列表 | 适配任意本地或云端编码 Agent |
| `RuleBasedDemoAdapter` | 进程内确定性规则（支持 `FixRule` 与 YAML dict 列表） | 无（完全离线） | 可复现 E2E Demo 与 CI 自动化测试 |

---

## 延伸阅读

- [架构深入设计、熔断边界条件与自定义插件开发指南](docs/ARCHITECTURE.md)
- [真实 E2E Demo 运行验证记录](docs/DEMO_VERIFICATION.md)
- [安全模型与漏洞报告](SECURITY.md)
- [贡献指南](CONTRIBUTING.md)
