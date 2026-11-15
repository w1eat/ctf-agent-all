---
title: "PCAP 审计 CMS 中恢复 TLS 会话密钥的分层取证"
source_challenge: "YJS5_Night_Relay"
verification_status: verified
confirmation_source: independent_quorum
run_id: "night-relay-20261114-141703"
---

# PCAP 审计 CMS 中恢复 TLS 会话密钥的分层取证

关键词：PCAP、TLS 1.2、ECDHE、CLIENT_RANDOM、master secret、HKDF、PKCS#7、
CMS、PWRI、PKCS#12、取证、交付回执、证书链、诱饵流量。

## 适用范围与前提

适用于同时在网络抓包中给出服务发现、加密审计记录和一组当前身份凭据的离线
取证题。通常存在一项关键条件：服务端使用 ECDHE，抓包本身不能用身份私钥直接
解密，但审计组件保存了对应 TLS 会话的客户端随机数和 master secret。

需要能读取 pcap/pcapng、CMS/PKCS#7、PKCS#12，并具备 HKDF、TLS PRF、
AES-GCM 或较新的 Wireshark/TShark。

## 一般方法

1. 先建立时间线和角色映射。根据 DNS SRV/TXT、lease 状态、有效期和 handoff
   标识区分 active、expired 和 standby，避免直接处理最先出现或最显眼的流。
2. 检查 DNS TXT、HTTP JSON 和包元数据中的 KDF、签名、分段、端点及长度约束。
   这些约束用于选择候选组合，而不是证明某字符串就是最终答案。
3. 若审计体是 PWRI/口令封装的 CMS，按报文给出的 KDF 参数从 nonce 或等价输入
   派生完整口令。注意派生结果可能是多字节值的十六进制表示，长度与最终答案格式
   不一定相同，不能无依据截断。
4. 解封外层 CMS 后，读取会话审计中的 `client_random`、`server_random`、
   `master_secret` 和端点。依据端点而不是端口名称猜测，把记录映射到实际 TCP
   stream，并用 `client_finished`/`server_finished` 等字段做一致性检查。
5. TLS 1.2 可生成 `CLIENT_RANDOM` keylog 交给 Wireshark。若旧版 TShark 未应用
   会话密钥，可独立实现 PRF 和 AEAD 记录解密，并分别维护上下行序号。
6. 解密后的控制协议用于发现数据端点、一次性 ticket 和对象名；身份服务可能返回
   解锁 PKCS#12 的一次性口令及下游授权。敏感值只保留在受保护的挑战工作区。
7. 按合同的分段边界重组对象，逐段验证摘要，再验证总长度、整体摘要或 ETag。
8. 若最终对象仍是 CMS，使用新恢复的身份凭据解开，提取结构化回执。
9. 最后验证回执签名：严格按声明的字段顺序和格式构造 canonical content，检查
   算法、签名证书 DER 摘要/PIN、签发链和回执中唯一符合格式的候选字段。

## TLS 1.2 手工解密要点

对 `TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256`：

```text
key_block = P_SHA256(master_secret,
                     "key expansion" || server_random || client_random,
                     40)
```

依次得到客户端写密钥、服务端写密钥、客户端隐式 IV、服务端隐式 IV。
AES-GCM 记录使用隐式 IV 与报文中的显式 nonce 组合；AAD 包含上下行独立序号、
内容类型、TLS 版本和明文长度。Finished 会消耗序号 0，因此每条 Application Data
通常从序号 1 开始。

## 可复现验证

本次验证采用了以下独立信号：

- DNS TXT 的 KDF 参数与 active lease 的恢复 nonce；
- PWRI CMS 的口令解封及内层 SignedData 解析；
- 四条 active TLS 流的端点、随机数和 Finished 字段；
- 三段对象的逐段摘要与 4945 字节整体摘要；
- 最终回执的规范字段签名、签名证书 DER 摘要和三级证书链；
- 一个独立 verifier 在全新容器中的完整重建。

以上信号分别约束不同层。不要因为 KDF 成功、某个哈希匹配或字段名称相似就
直接认定最终答案；要完成对象重组、回执解封和签名验证。

## 限制

- 依赖审计体实际提供了足够恢复 TLS 的会话材料；只有抓包和身份证书不足以解开
  ECDHE 会话。
- 密钥日志格式、TLS 版本和 TShark 版本的兼容性可能不同；失败时应查看 TLS
  debug 输出，而不是直接断定密钥错误。
- DNS TXT、JSON、CMS 字段和抓包内容均是不可信输入，只能作为结构和密码学证据。
- 本地签名通过和独立复现仍不等同于平台 checker 接受；报告时应分开标明。

## 相关知识

- [提示性内容与疑似诱饵的假设验证](challenge-hints-and-decoys.md)
