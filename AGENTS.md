# 外卖备货与沽清 Agent｜项目规则

本文件是所有 AI 编码 agent 共用的项目规则。Claude Code 通过 `CLAUDE.md` 导入本文件，其他 agent（例如 Antigravity）直接读取本文件。项目规则只在本文件维护。

## 项目定位与成功标准

出处：《项目简报》第一、三节；决策 0004、0005。

「备货专家」是一个技能包形态的餐饮 Agent，组织方式参照千问办公餐饮版的专家套件，定位是方案验证原型：

- 使用者是外卖占比高的连锁门店的店长和厨师长；
- 用外卖和堂食的需求预测，驱动门店生成次日要货单；
- 原料不够时，联动外卖菜品限量或沽清；
- 次日用实际结果复盘要货偏差，给出人工调参建议；
- 用「四关漏斗」评测，在合成数据上证明效果。

| 维度 | 标准 |
|---|---|
| 可运行 | 在开发宿主中加载技能包和本地 MCP 连接器后，用自然语言跑通三幕主线：收市要货 → 午市缺料限量或沽清、到货恢复 → 次日复盘 |
| 可评测 | 一条命令跑出一份 HTML 评测报告：默认含第一关（L3）、第三关（L4）和第二关存档判分，加开关后重新生成第二关存档、加跑第四关（L1、L2、L5）；第三关达到预设通过线，并在留出的随机种子上复现 |
| 可讲清 | 对外 README（开头一屏即方案说明）、约 3 分钟演示录屏 |
| 可公开 | 仓库的对外内容满足下方全部红线 |
| 时间 | 首版 P0 开发按 3–4 个工作日排期，见《方案设计》第 8 章 |

首版范围按决策 0004、0005 收窄，以《方案设计》为准。

## 协作约定

- 默认使用中文；代码、命令、变量名用英文。
- 汇报时结论先行，再给理由；遇到阻塞或验证失败时，说明证据和影响。
- 以下操作先停下来征得作者同意：删除文件、目录或 git 历史；修改 `.env` 和密钥；提交、推送、rebase、`reset --hard` 和强制推送；安装全局依赖或修改系统配置。
- 技能包的运行和演示宿主是 Claude Code（D11）。其他 agent 参与开发时，按 Claude Code 宿主实现。
- `docs/internal/` 被 `.gitignore` 忽略，但在本地存在，开发时要读取。宿主默认不读取被忽略的文件时（例如开启了遵守 `.gitignore` 的限制），先请作者放开该限制，或请作者在对话中提供这些文件。

## 文档体系

| 文档 | 内容 |
|---|---|
| `docs/internal/01_项目简报.md`《项目简报》 | 目的、成功标准、红线、决策记录 D01–D13、范围、待决事项 |
| `docs/internal/02_产品定位与分析.md`《产品定位与分析》 | 参照产品现状、场景选择、用户与价值、竞争与风险 |
| `docs/internal/03_形态与框架.md`《形态与框架》 | 形态、技能、数据契约、闸门、评测体系 |
| `docs/internal/04_参照套件字段级对应.md` | 参照套件与本项目的字段级对照（见决策 0002） |
| `docs/internal/对外禁用词.txt` | 不得出现在对外文件中的内部细节，由仓库卫生检查读取（见决策 0003） |
| `docs/internal/05_演示录屏脚本.md` | 演示录屏脚本与彩排清单：每幕的切面、店长原话、预期结果、弹窗操作和录屏前检查 |
| `docs/decisions/` | 本仓库的决策记录 |
| `docs/design/方案设计.md`《方案设计》 | 正式方案设计，开发的直接依据（决策 0005） |
| `docs/开发计划.md`《开发计划》 | 里程碑、闸门、冻结点和进度状态；执行顺序以它为准，契约与公式以《方案设计》为准 |

- 01 的「决策记录」和「边界与红线」是最高约束。
- 01、02、03 自 2026-12-02 起冻结为输入快照，正文不再修订（决策 0004）。决策记录经作者确认后，可以细化或修订 01、03 的内容，两者不一致时以决策记录为准；决策记录之间不一致时，以编号较大的为准。
- 文档之间按标题引用：《项目简报》= 01，《产品定位与分析》= 02，《形态与框架》= 03。
- 改动 01 的决策、03 中已定的内容或决策记录的结论时，先写决策记录；其余设计细节直接修改《方案设计》。
- 发现文档之间有冲突时，先停下来列出冲突，等作者确认后再继续。

## 目录职责

| 路径 | 职责 |
|---|---|
| `AGENTS.md` | 项目规则，所有 agent 通用（本文件） |
| `CLAUDE.md` | 导入 `AGENTS.md`，供 Claude Code 读取；只放 Claude Code 专用的补充 |
| `README.md` | 对外说明：是什么、非官方与合成数据声明、运行方法、评测结果 |
| `LICENSE` | MIT 许可证 |
| `.gitignore` | 忽略内部文档、密钥、虚拟环境、缓存、运行时数据、可重新生成的合成数据、原始执行轨迹和原始录屏 |
| `pyproject.toml`、`uv.lock`、`.python-version` | Python 项目配置与依赖锁定（Python 3.11+，用 uv 管理） |
| `.mcp.json` | 项目级 MCP 配置，启动本地连接器（服务名 `resto`） |
| `.claude/settings.json` | 项目级宿主设置：写操作闸门，启用 `resto` |
| `docs/internal/` | 内部文档：输入快照（01–04）、对外禁用词、演示录屏脚本；不进版本库 |
| `docs/design/` | 只放《方案设计》一份 |
| `docs/demo/` | 演示录屏：每幕一个打码后的 MP4，按切面命名（`act1`、`act2`、`act2-arrival`、`act3`）；原始录屏 `.mov` 放在同目录，不进版本库 |
| `docs/开发计划.md` | 《开发计划》：开发阶段的执行控制，每个里程碑收尾时更新状态 |
| `docs/decisions/` | 决策记录 |
| `kit/.claude-plugin/marketplace.json` | 本地插件市场清单（`resto-kit`），交互宿主据此在用户级安装技能包 |
| `kit/resto-replenishment-expert/` | 技能包，即 Claude Code 插件。只引用本目录内的文件（见决策 0001） |
| `kit/.../.claude-plugin/plugin.json` | 套件清单：身份信息和 3 个技能的路径 |
| `kit/.../README.md` | 技能一览、适用场景、依赖、与参照套件的概念级对应 |
| `kit/.../references/` | 套件级公共护栏 `guardrails.md`，是护栏的单一规范源 |
| `kit/.../scripts/` | 计算与编排脚本：按 `as_of` 只读取数、计算、自检，输出摘要 JSON、CSV 和 HTML 简报；内部是纯函数，技能和回测共用；只用 Python 标准库 |
| `kit/.../skills/<技能 ID>/` | 只放 `SKILL.md`（技能入口） |
| `connector/` | 本地 stdio MCP 连接器：模拟门店 POS 与供应链（只读）和外卖平台（读写）；SQLite 建表、三幕演示切面、预览与执行事务。只读写本地文件 |
| `data/generator/` | 合成数据生成器：参数化，不含演示特判 |
| `data/synthetic/` | 生成器按种子输出的合成数据，可重新生成，不进版本库 |
| `data/runtime/` | 运行时 SQLite 库、参数文件、运行记录和导出物，不进版本库 |
| `evals/cases/` | 第二关店长备注微基准、第四关契约用例 |
| `evals/backtest/` | 第三关 14 天回测仿真（`sim.py`），对照组为 B0、B1、S0、S1 和诊断组「B1 + guard」；第二关的模型解析存档放在其下 `archive/` |
| `evals/run.py` | 评测入口，输出 `evals/reports/report.html` 和 `summary.json` |
| `evals/notes.py` | 第二关：备注解析提示（系数表取自 `replenishment-plan` 技能正文）、单轮无工具调用、存档与离线判分 |
| `evals/headless.py` | 无头运行器：按《方案设计》4.4 的参数运行 Claude Code，三幕冒烟与第四关共用；原始轨迹写 `raw/`，脱敏后写 `evals/reports/traces/` |
| `evals/iterations.md` | 评测驱动的迭代记录（实现时创建） |
| `evals/reports/` | 评测报告和脱敏后的执行轨迹 |
| `evals/reports/raw/` | 原始执行轨迹，不进版本库 |
| `tests/` | 第一关（L3）单元测试；`test_repo_hygiene.py` 是仓库卫生检查 |

暂无文件的目录用 `.gitkeep` 占位；目录里有了实际文件后，删除 `.gitkeep`。

## 命名约定

- 技能 ID、插件名、MCP 服务名：小写英文，单词之间用短横线连接，例如 `replenishment-plan`。
- MCP 工具名、Python 文件、模块和包：小写英文，单词之间用下划线连接，例如 `preview_dish_status`、`test_repo_hygiene.py`。
- 技能目录名与技能 ID 相同，也与 `SKILL.md` 中的 `name` 相同。
- 技能包内的参考资料和脚本用小写英文命名。
- 渠道标识固定为 `dine_in`（堂食）、`delivery_a`（可写外卖渠道）、`delivery_b`（只读外卖渠道）；时段固定为 `lunch`、`dinner`。
- 菜品状态取值为 `on_sale`、`limited`、`sold_out`；置信标记取值为 `high`、`medium`、`low`；风险标记取值为 `none`、`stockout_risk`、`overstock_risk`、`data_incomplete`。
- `docs/` 下的文档用中文主题命名。
- 决策记录命名为 `docs/decisions/NNNN-主题.md`，编号四位、递增。

## 红线

源自《项目简报》第四节，是本仓库的最高约束：

- **真实性**
  - 所有数据都是合成数据。
  - 门店、菜品、原料和供应商的名称一律虚构。
  - README、方案说明，以及所有 HTML 产物和评测报告的页脚，都要标明「个人作品｜非官方｜合成数据」。
  - Demo 只能称为方案验证原型，不能写成上线项目或真实运营成果。
- **品牌**
  - 阿里巴巴、千问、千问办公、淘宝闪购、客如云、美团等名称，只能作为「参照对象」出现在说明文档里。
  - 不能用作产品名、套件 ID、命令名、MCP 服务名或工具名、渠道标识或 Logo。
- **数据来源**：不接入任何真实商家账号，不抓取平台数据，不登录平台后台。
- **内部文档与隐私**
  - 内部输入文档放在 `docs/internal/`，并加入 `.gitignore`。
  - 对外内容只写产品和技术内容；与参照产品的对应只写概念级，并只引用其官方公开文档。
  - 仓库里不放个人联系方式。
  - 执行轨迹提交前，要清除本机绝对路径和用户名。
- **密钥**：模型 API Key 只放在本地 `.env`，`.env` 加入 `.gitignore`；Key 不进代码、提交或日志。
- **范围**：不做自建前端界面，也不做工作流平台版本（见 D04）。

## 工作流

1. 按「方案设计 → 作者确认 → 开发 → 验证 → 评测」推进。方案设计已按决策 0005 定稿为《方案设计》；开发按《开发计划》的里程碑推进，每个里程碑按其中的闸门收尾，作者批准后提交。
2. 决策变更时，先在 `docs/decisions/` 写决策记录，再改《方案设计》和实现；01、02、03 不再修订。
3. 每轮迭代在 `evals/iterations.md` 记录改了什么，以及改动前后的评测对比。
4. 改完后运行「验证命令」一节中的命令，以新跑出的输出为准。

## 方案设计

《方案设计》是开发的直接依据，篇幅控制在 350 行以内，章节固定为：

1. 产品定义：用户与核心时刻、方案与价值、范围与分工
2. 架构与主流程：分层架构、模型与脚本分工、三幕主流程、授权与异常
3. 技能契约：3 个技能的边界、输入、产物、规则与验收
4. 连接器与数据：SQLite 表结构、`as_of`、MCP 工具契约、宿主配置
5. 计算规则：门店设定、预测、要货、沽清、复盘、脚本
6. 合成数据与演示切面
7. 评测：四关漏斗
8. 排期与待核实事项

写法：

- 结论先行，以表格和公式为主，不写背景铺垫；对外只写产品和技术内容。
- 第 1–2 章是 README 开头一屏和演示录屏脚本的来源。
- 第 3 章每条验收标准对应第 7 章的评测项或第 8 章的验收方式。
- 技术设计与产品部分冲突时，修改技术设计，或先提出修改产品部分。

## 对外内容与内部文档分离

- 对外内容包括所有进入版本库的文件，只写产品和技术内容，不转述 `docs/internal/` 中的内部背景。
- 新增需要防泄漏的内部词时，写进 `docs/internal/对外禁用词.txt`，由 `uv run pytest` 自动扫描。
- 与参照套件的字段级对照只写在 `docs/internal/04_参照套件字段级对应.md`（决策 0002）。
- 所有 HTML 产物和评测报告的页脚都印「个人作品｜非官方｜合成数据」。
- 原始执行轨迹写入 `evals/reports/raw/`。提交前清除本机绝对路径和用户名，再放入 `evals/reports/`。
- 演示录屏进版本库前，遮盖画面中的本机绝对路径、用户名和其他项目信息，并对成片逐帧做文字识别复核，确认没有残留。

## 写操作闸门

- 写操作指改变外部平台状态的操作，即 `delivery_a` 上的限量、沽清和恢复售卖，由连接器的执行工具 `execute_dish_status` 完成。
- 宿主层：在项目级 `.claude/settings.json` 的 `permissions.ask` 中按工具名配置执行工具，让它每次执行都需要人工批准。执行工具只出现在 `ask` 规则中，不放进 `allow` 列表、技能的 `allowed-tools` 或任何自动批准机制；只读工具和预览工具可以放进 `allow`。
- 项目设置不放行任何 Bash 命令。禁止使用 `Bash(python3 *)` 这类宽规则：它会让模型绕过连接器直接改库。
- `ask` 规则只在默认（询问）权限模式下生效：Auto、Bypass 模式下执行工具不弹窗（M4 桌面端实测）。演示、评测和闸门验收的会话一律用默认模式；脚本的 Bash 弹窗选「允许一次」，不选「总是允许」。
- 连接器层是最终闸门：执行工具只接受存在、未过期、属于 `delivery_a`、`items` 与预览单一致、且预览之后菜品状态未变（变过再改回也算变化）的预览单；同一预览单重复执行时返回首次结果，不重复写入。
- 参数更新属于本地配置变更，走「展示新旧差异 → 店长对话确认 → 写入并递增版本号 → 回显」，不设宿主审批。

## 环境与依赖

- 用项目内虚拟环境 `.venv/`，由 uv 创建和同步；连接器、生成器、回测和测试一律通过 `uv run` 运行。
- 套件脚本由宿主以 `python3` 调用，宿主中的 `python3` 可能是系统自带的 3.9，所以套件脚本兼容 Python 3.9+（见《方案设计》4.4）。
- 交互宿主（桌面端或终端）在用户级安装技能包一次：项目根目录运行 `"$CLAUDE_BIN" plugin marketplace add ./kit` 和 `"$CLAUDE_BIN" plugin install resto-replenishment-expert@resto-kit`。这会修改用户级配置，在新机器上先征得作者同意。无头运行用 `--plugin-dir`，不依赖安装。
- 计算脚本、连接器、生成器和回测只用 Python 标准库（含 `sqlite3`）；开发依赖只有 pytest。确需新增依赖时用 `uv add`（开发依赖用 `uv add --dev`），只装进项目环境。
- 需要安装全局依赖或全局工具时，先停下来问作者。
- 所有模型调用（第二关存档生成、第四关契约抽检）都通过 Claude Code 完成，不需要单独的 API Key（决策 0004）。无头运行前，作者用 `"$CLAUDE_BIN" auth login` 登录一次，凭据存在系统钥匙串。

## 验证命令

以下命令已在本仓库实际跑通。其余命令等对应模块实现后补充。

```bash
uv sync                                                    # 创建或同步 .venv
uv run pytest                                              # 第一关单元测试 + 仓库卫生检查
uv run python -m data.generator --seed 42                  # 生成合成数据到 data/synthetic/seed_42/；同种子逐字节一致
uv run python -m connector.db load --seed 42               # 把种子 42 装入 data/runtime/resto.db
uv run python -m connector.db scene act1                   # 切换演示切面（act1、act1-missing-recipe、act2、act2-injected-remark、act2-arrival、act3）；同时重置 params.json、exports/、records/
python3 kit/resto-replenishment-expert/scripts/plan.py     # 要货摘要 JSON（不写文件）；加 --forecast-only 只出预测
python3 kit/resto-replenishment-expert/scripts/guard.py    # 沽清评估；有动作时写 data/runtime/exports/ 下的卡片
python3 kit/resto-replenishment-expert/scripts/review.py   # 复盘昨天；写 data/runtime/exports/review_<日期>.csv
uv run python evals/run.py                                 # 第一关 + 第三关 + 第二关存档判分 + 最近一次第四关结果（缺省种子 42；缺种子数据时自动生成）；写 evals/reports/report.html 和 summary.json
uv run python evals/run.py --notes                         # 先调用模型重新生成第二关存档（微基准 + 所选种子的备注，逐条缓存、可续跑，消耗作者额度）
uv run python evals/run.py --contracts [--cases C1,C3]     # 先跑第四关 10 条契约用例（每条一轮完整宿主会话，消耗作者额度）；结果存 evals/reports/contracts.json
uv run python evals/run.py --seeds 42,101,202,303          # 四个种子全量报告，离线运行、不调用模型（留出种子在 F2 冻结后生成，见《开发计划》第 3 节）
"$CLAUDE_BIN" plugin validate kit/resto-replenishment-expert   # 校验套件清单和技能 frontmatter；结果为通过，另有不影响结果的提示
"$CLAUDE_BIN" plugin validate kit                              # 校验本地插件市场清单；结果为通过，另有不影响结果的提示
"$CLAUDE_BIN" --plugin-dir kit/resto-replenishment-expert plugin details resto-replenishment-expert   # 实际加载技能包，确认 3 个技能
uv run python -m evals.headless smoke                      # 三幕无头冒烟（约 8 轮，消耗作者额度，在临时运行目录运行）；写 evals/reports/traces/
git check-ignore -v docs/internal/01_项目简报.md .env data/runtime/resto.db   # 确认内部文档、密钥和运行时数据被忽略
```

`CLAUDE_BIN` 指向 Claude Code 可执行文件：已安装命令行工具时为 `claude`；未安装时用桌面版自带的可执行文件，其路径随版本变化，用下面的命令查找：

```bash
export CLAUDE_BIN="$(ls -d "$HOME/Library/Application Support/Claude/claude-code"/*/*/claude.app/Contents/MacOS/claude | sort -V | tail -1)"
```

无法运行 Claude Code 的 agent，在汇报中说明这四条没有运行。
