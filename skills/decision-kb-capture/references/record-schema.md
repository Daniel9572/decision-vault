# 决策记录输入

save --input 接收一个 UTF-8 JSON 对象。只将用户已经提供、明确确认或可安全推断的内容写入。

## 必填字段

- title：简短、可区分的标题。
- decision：实际作出的选择或明确规则。

## 可选字段

- date：YYYY-MM-DD；省略时由脚本使用本地当天日期。
- status：默认 active，可使用 draft、active、superseded、reversed、expired 等简短状态。
- scope：适用项目、产品、团队或时间范围。
- summary：一至两句摘要；省略时脚本从 decision 截取生成。
- context：触发决策的问题、约束和必要背景。
- alternatives：字符串列表，或含 option、reason_rejected 的对象列表。
- rationale：为什么这样选，以及关键证据或权衡。
- consequences：预期影响、代价和后续动作，可为字符串或字符串列表。
- risks：主要风险与缓解方式，可为字符串或字符串列表。
- revisit_triggers：应重新评估的条件，可为字符串或字符串列表。
- revisit_date：YYYY-MM-DD。
- owner：负责人。
- stakeholders：相关人字符串列表。
- tags：2–8 个稳定、可复用的标签；使用具体主题词，避免“决策”“重要”等空泛词。
- evidence：链接或证据列表；元素可为字符串，或含 title、url 的对象。

示例：

~~~json
{
  "title": "支付供应商主备方案",
  "date": "2026-08-28",
  "status": "active",
  "scope": "中国区结算",
  "summary": "主供应商保持不变，同时接入备用通道。",
  "context": "单一通道的故障恢复时间超出目标。",
  "decision": "继续使用 A 作为主通道，在本季度完成 B 的热备接入。",
  "alternatives": [
    {
      "option": "完全迁移到 B",
      "reason_rejected": "迁移成本高且当前成功率没有显著优势"
    }
  ],
  "rationale": "兼顾稳定性、切换速度与迁移成本。",
  "revisit_triggers": [
    "A 的月成功率低于 99.5%",
    "B 的综合费率下降 15%"
  ],
  "owner": "支付团队",
  "tags": ["支付", "供应商", "容灾"]
}
~~~
