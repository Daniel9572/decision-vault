---
name: decision-kb-configure
description: 显式绑定、查看或更改 Decision Knowledge Base 插件使用的本地知识库路径。
---

# 绑定决策知识库

只在用户显式调用 $decision-kb-configure 时执行。

插件共享命令位于本技能目录的 ../../scripts/decision_kb.py。调用时始终使用该相对关系解析出的绝对路径，并用 python3 执行。

## 流程

1. 先运行 status --json，读取当前绑定、路径是否存在、建议的默认路径和配置文件位置。
2. 若尚未绑定，或 path_exists 为 false，且用户没有给出路径，展示建议默认路径并询问要绑定到哪里。不得默选或创建目录。
3. 若用户已明确给出新路径，可运行 bind PATH --json。脚本会创建必要目录并返回规范化后的绝对路径。
4. 若已有不同绑定，先说明重新绑定不会复制、移动或删除旧库中的记录；除非用户已明确要求“只重新绑定”，否则先获得确认。
5. 成功后明确告知：
   - 当前绑定的绝对路径；
   - 原知识库若存在仍保留在原路径；
   - 配置文件位置。

不要手工编辑配置文件，也不要自行迁移、覆盖或删除任何旧知识库。

## 语义第二通道

仅当用户明确要求安装、查看或禁用混合语义检索时管理它：

    python3 <共享脚本> semantic status --json
    python3 <共享脚本> semantic setup --json
    python3 <共享脚本> semantic disable --json

setup 使用独立 Python 运行时安装 FastEmbed 和中文小型嵌入模型，不改变知识库绑定。模型只会在弱稀疏命中或显式 --semantic always 时运行；禁用操作保留运行时、模型缓存和已生成向量，以便日后快速恢复。完成后告知运行时和模型缓存的绝对路径。
