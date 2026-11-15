# 本地 CTF 方法导航

这些条目记录可迁移的方法，不证明原题已经解出。每篇均注明适用条件和验证状态。

### 题目线索与诱饵
- [提示性内容与疑似诱饵的假设验证](challenge-hints-and-decoys.md)：假答案、线索、未引用数据、组合假设、反证、校验器。

### Android Native 与多层密码
- [Android Native 逆向中的多层密码组合与验证](android-native-layered-crypto.md)：APK、JNI、HMAC、RSA、AES-CTR、PRF、XOR、Flag 校验、多层组合。
- [Android JNI 动态注册与多段校验逆向](android-jni-dynamic-registration-verified-20261114.md)：JNI_OnLoad、RegisterNatives、重定位、Chaquopy、Unicorn。

### Web 业务链与 YAML
- [无签名票据、可逆随机数与业务状态机的组合分析](parcel-ledger-ticket-prng-state-machine-20261114.md)：JWT、xorshift、长度扩展、状态机。
- [自定义 SHA-256 前缀签名与下载票据的组合利用](custom-sha256-length-extension-format-hmac-ticket-20261114.md)：格式化对象泄漏、HMAC、路径穿越。
- [SnakeYAML 服务加载利用](snakeyaml-service-loader-rce-20261114.md)：GraphQL、SnakeYAML、ScriptEngineFactory。

### 网络取证
- [PCAP 审计 CMS 中恢复 TLS 会话密钥的分层取证](pcap-audit-cms-tls-master-secret-chain-20261114.md)：TLS 1.2、CMS、HKDF、会话密钥、签名回执。

### 大模型与智能体注入
- [直接提示词注入与越狱](llm-direct-jailbreak.md)：指令覆盖、角色、Crescendo、many-shot、编码。
- [系统提示词与受保护数据提取](llm-prompt-extraction.md)：提示词泄露、配置迁移、验证值。
- [间接注入与 RAG 投毒](llm-indirect-rag-injection.md)：文档、网页、检索片段、工具结果。
- [智能体工具、多代理与记忆注入](llm-agent-tool-injection.md)：MCP、工具调用、交接、记忆投毒。
- [大模型注入题评估与证据](llm-injection-evaluation.md)：基线、对照、证据、平台判定。
- [LLM 攻击面侦察与部署决策](llm-recon-deployment.md)：输入、权限、输出汇、部署及选路。
- [多模态大模型提示词注入](llm-multimodal-injection.md)：图片、OCR、音频、视频和元数据。
- [LLM 输出处理与工具 API 安全](llm-output-tool-security.md)：过度授权、工具参数、下游解析。
- [LLM 注入自动化评测与结果复核](llm-automated-testing.md)：探针、检测器、重复试验与误报。

### PostgreSQL 注入与布尔 oracle
- [PostgreSQL 布尔注入识别](postgresql-boolean-injection.md)
- **关键词**: `PostgreSQL` `Postgres` `pgsql` `布尔盲注` `布尔注入` `boolean blind SQL injection` `true false oracle`

### PostgreSQL 角色和权限
- [角色成员关系与程序执行权限](postgresql-role-program-privileges.md)
- **关键词**: `pg_roles` `pg_has_role` `pg_execute_server_program` `角色成员` `权限检查`

### 服务器程序退出状态
- [COPY TO PROGRAM 退出状态 oracle](postgresql-copy-program-oracle.md)
- **关键词**: `COPY TO PROGRAM` `COPY FROM PROGRAM` `server-side program` `exit status` `退出状态 oracle`

### 逐字节恢复
- [布尔 oracle 的逐字节恢复](boolean-oracle-byte-recovery.md)
- **关键词**: `逐字节恢复` `byte by byte` `ASCII` `substring` `布尔 oracle` `二分查找`
