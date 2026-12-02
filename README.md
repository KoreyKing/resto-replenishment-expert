# 备货专家：外卖备货与沽清 Agent

> 个人作品｜非官方｜合成数据
>
> 本项目是方案验证原型，不是上线项目，也不代表任何真实运营成果。所有数据均为合成数据，门店、菜品、原料和供应商名称均为虚构。本项目不接入任何真实商家账号，不抓取平台数据。
>
> 当前状态：项目骨架阶段。技能正文、模拟 CLI、合成数据和评测尚未实现，下文描述的是设计目标。

## 是什么

一个面向外卖占比高的连锁门店的「备货专家」技能包，运行在通用 Agent 宿主（Claude Code）中：

- 用外卖和堂食的需求预测，驱动门店生成次日要货单；
- 原料不够时，联动外卖菜品限量或沽清；
- 用一套分层评测，在合成数据上验证效果。

技能包的组织方式参照千问办公餐饮版的「专家套件」形态。按其[官方公开介绍](https://docs.qwenwork.cn/blog/expert-kits)，专家套件是包含技能、数据连接、工作流与质量标准的方案包。本项目与参照产品没有隶属或合作关系，也没有使用其代码、接口或数据。

## 组成

| 部分 | 说明 | 位置 |
|---|---|---|
| 技能包 | 「备货专家」`resto-replenishment-expert`，含需求预测、备货建议、沽清联动、复盘校准 4 个技能，以及它们共用的计算脚本 | `kit/resto-replenishment-expert/` |
| 模拟取数 CLI | 提供门店、菜品、销量、活动和菜品状态的查询，以及限量、沽清和恢复售卖的预览与执行；只读写本地文件 | `mockcli/` |
| 附件通道 | 配方、原料与配送条款、库存与在途，用户以本地 UTF-8 CSV 文件提供 | 示例在 `data/synthetic/` |
| 合成数据 | 可复现的生成器，生成带事件标注的销量、店长备注、天气与日历和示例附件 | `data/` |
| 评测 | 五层评测：L1 路由、L2 取数与工具、L3 计算、L4 决策质量回测、L5 安全 | `evals/`、`tests/` |

渠道分三类：`dine_in` 堂食；`delivery_a` 可写的外卖渠道；`delivery_b` 只读的外卖渠道，只生成提醒。

改变外部平台状态的写操作，只在 `delivery_a` 上由沽清联动技能执行，并经过两道闸门：宿主层每次人工批准，CLI 层校验预览单。

## 运行方法

需要 [uv](https://docs.astral.sh/uv/) 和 [Claude Code](https://code.claude.com/docs)。

```bash
uv sync
uv run pytest
claude plugin validate kit/resto-replenishment-expert
claude --plugin-dir kit/resto-replenishment-expert
```

最后一条命令会启动一个加载了技能包的会话，技能以 `/resto-replenishment-expert:<技能 ID>` 的形式调用。

模拟 CLI、数据生成和评测的运行方法，方案设计后补充。

## 评测结果

评测跑完后补充。

## 仓库结构

```
kit/resto-replenishment-expert/   技能包（清单、README、公共护栏、共享计算脚本、4 个技能）
mockcli/                          模拟取数 CLI
data/                             合成数据生成器和生成的数据（含天气日历和示例附件）
evals/                            对话用例、回测仿真、运行器、评测报告
tests/                            单元测试与仓库卫生检查
docs/design/                      方案设计
docs/decisions/                   决策记录
```

---

个人作品｜非官方｜合成数据
