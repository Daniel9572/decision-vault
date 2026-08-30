---
name: decision-kb-search
description: 显式检索已绑定的本地决策知识库；默认走低开销全文检索，仅在弱命中时按需升级到混合语义检索。
---

# 检索决策知识库

只在用户显式调用 $decision-kb-search 时执行。

插件共享命令位于本技能目录的 ../../scripts/decision_kb.py。调用时始终使用该相对关系解析出的绝对路径，并用 python3 执行。

## 流程

1. 运行 status --json。若未绑定或 path_exists 为 false，展示建议默认路径并询问用户选择；在用户选择后运行 bind PATH --json，告知成功绑定的绝对路径，再继续检索。
2. 从请求中提取最小充分查询和可用筛选条件。支持 --tag、--status、--from-date、--to-date；默认使用 --limit 4 --semantic auto --json。
3. search 会先走 FTS5/BM25 稀疏通道。按 ID 查询、纯筛选查询或高置信度关键词命中会直接返回；无命中或低置信度命中才自动调用本地语义向量通道，并以 RRF 融合排序。不要自行把所有查询强制改成 --semantic always。
4. 先只使用 search 的紧凑结果回答，不批量读取 Markdown 文件。每个结果只含 ID、日期、标题、状态、标签和一段短摘录；retrieval.mode 会标明 sparse 或 hybrid。
5. 仅当用户要求细节、需要核对原始理由，或少数候选无法区分时，对最多 2 个候选运行 show ID。
6. search 已经完成一次按需语义扩展。若仍无命中，只可进行一次有依据的放宽重试，例如去掉过窄筛选；不要循环改写查询或批量读取记录。

命令示例：

    python3 <共享脚本> search "供应商风险" --status active --limit 4 --semantic auto --json
    python3 <共享脚本> search "" --tag 定价 --from-date 2026-01-01 --json
    python3 <共享脚本> search "精确关键词" --semantic never --json
    python3 <共享脚本> show D-20260828-a1b2c3

若结果带 warnings，说明语义通道已自动回退，但仍可使用稀疏结果。回答时区分“记录中的明确结论”和你的归纳；列出引用到的记录 ID 与标题。没有结果时如实说明查询和筛选范围。
