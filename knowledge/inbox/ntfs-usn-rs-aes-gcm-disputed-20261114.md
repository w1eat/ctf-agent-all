---
title: "NTFS 日志关联、纠删码与认证解密的取证线索"
source_challenge: "YJS5_Offcuts"
verification_status: pending
---

# NTFS 日志关联、纠删码与认证解密的取证线索

关键词：NTFS、MFT、ADS、USN、Sleuth Kit、Reed-Solomon、HMAC-SHA256、AES-GCM、证据冲突。

## 方法

1. 保持原始镜像只读，先用分区表确定文件系统起始扇区，再以一致的偏移读取 NTFS 目录、已删除 MFT 条目、常驻数据和 ADS。记录 inode、序列号和内容摘要。
2. 把业务索引中的事务引用与定长 ledger 记录、文件引用关联，再用 `$UsnJrnl` 的文件引用、父引用、原因、时间和 journal ID 交叉检查；不要只凭目录名、最新时间或一处索引决定目标。
3. 对同步程序做静态分析，确认 capsule 是否为完整对象或 RS 传输分片。由编码函数确定分片长度、数据/校验片、有限域和排列，再用全部可用分片重建并验证校验方程。
4. 追踪密钥派生函数的精确字段来源、字节序、长度前缀与序列化顺序；分别核对 MFT、USN 和 ADS 中的值。解析容器时严格区分 nonce、密文、tag 与 AAD。
5. 使用完整的 AES-GCM 认证成功作为最终约束，再解析明文和交付回执。单个前缀匹配、历史回执字段或解码后看似合理的文本都不足以证明最终结果。

## 冲突与待验证事项

同日记录曾把 capsule 的某段字节视为交付码，之后又有记录将其解释为 RS 分片；对索引指向的事务与 ledger 最后一对事务也存在不同判断。现有后续记录仍在恢复元数据并尝试 GCM 认证，未形成一致的最终验证，因此不收录任何候选答案，也不将任一解释视为定论。

对照来源：`.runtime/offcuts-20261114-150437/workspace-recon/FINDINGS.md`、`.runtime/offcuts-20261114-150437/workspace-recon/HYPOTHESES.md` 及同日相关 Codex 对话。下一步应以附件程序实际读取逻辑和 GCM tag 联合消除歧义。
