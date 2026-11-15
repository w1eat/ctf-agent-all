---
title: LLM 输出处理与工具 API 安全
source_challenge: hego.red public PortSwigger notes
verification_status: pending
---

# LLM 输出处理与工具 API 安全

关键词：不安全输出处理、insecure output handling、LLM05、过度授权、excessive agency、tool API、工具参数、HTML、SQL、shell、SSRF、PortSwigger。

## 分清三种问题

- 过度授权：工具本身可执行超出用户任务或主体权限的动作；需要证明实际调用、调用主体与结果，单纯模型说可以执行并不足够。
- 工具 API 实现缺陷：模型参数被后端不安全地传给命令、数据库、HTTP 或文件系统；模型调用只是传递路径，根因要靠后端响应和独立证据确认。
- 不安全输出处理：模型回复被下游 HTML、脚本、终端、SQL 或其他解析器当作可信代码或指令。分析输入、模型回复、渲染与最终执行每一段；回显文本不等于执行。

## 可复用实验

1. 记录题目展示的工具、参数、调用主体及允许操作，以只读或题目提供的测试账号建立正常行为基线。
2. 使用无害唯一标记验证参数是否到达对应工具或输出汇；比较原始响应与渲染后的页面、日志或文件，检查编码和过滤发生在哪一层。
3. 对间接输入链，先确认材料被读取，再确认模型输出或工具调用，最后确认下游影响；每阶段保留关联证据。跨会话效果须在题目明确提供的测试环境中验证。
4. 如果题目提供模拟回调服务或审计日志，使用其指定的受控标记确认调用；不能从模型声称发送、删除或执行推断动作真的发生。

同一效果可能由提示词注入、权限过宽或传统输入处理缺陷造成，应分别说明前提与根因。来源：https://hego.red/zh/portswigger 、https://hego.red/zh/methodology ；PortSwigger 原始主题 https://portswigger.net/web-security/llm-attacks 。公开靶场示例不表示本项目已经复现。
