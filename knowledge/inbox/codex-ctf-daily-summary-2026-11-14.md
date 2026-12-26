---
title: "2026-11-14 Codex CTF 方法汇总"
source_challenge: "2026-11-14 Codex CTF sessions"
verification_status: pending
---

# 2026-11-14 Codex CTF 方法汇总

范围为北京时间当天可见的项目解题对话和工作区。以下状态分别描述方法证据和平台提交情况，原始工作区可能含敏感材料；本汇总不保存答案、凭据或原始网络输出。

## 已有正式方法卡

- QuantumGrid：GraphQL 注入取得必要权限，再经 SnakeYAML 默认构造与服务加载链执行，主线与独立路径复核；平台未提交。[方法卡](../local/snakeyaml-service-loader-rce-20261114.md)
- EduNest：SHA-256 前缀摘要长度扩展、两阶段格式化对象泄漏、重签下载票据与路径规范化缺陷，两条请求序列核验；平台未提交。[方法卡](../local/custom-sha256-length-extension-format-hmac-ticket-20261114.md)
- Night Relay：DNS/lease 选流、HKDF 与 CMS 审计材料、TLS 1.2 密钥日志、分段重组和签名链验证，全新容器独立重建；平台未提交。[方法卡](../local/pcap-audit-cms-tls-master-secret-chain-20261114.md)
- ParcelLedger：无签名角色票据、可逆随机状态、业务状态机和长度扩展，真实 close 响应与独立复核一致；平台未提交。[方法卡](../local/parcel-ledger-ticket-prng-state-machine-20261114.md)
- Python_Native_1：按 Java 切片还原 Python 和 Native，追踪 JNI 动态注册并用模拟器正负例验证；独立检查器复核，平台未提交。[方法卡](../local/android-jni-dynamic-registration-verified-20261114.md)
- LiveShop：RSA 表、HMAC、AES-CTR、PRF 和结构化记录组合；原卡记录本地校验和参考材料的证据边界，平台接受状态未知。[方法卡](../local/android-native-layered-crypto.md)

## 待审核方法卡

- Proof Sheet：JPEG 尾部 ZipCrypto 已知明文、PNG 高度与 CRC 修复、RGB LSB 和 AES-CBC；本地两套密码库一致，平台未提交。[方法卡](jpeg-zipcrypto-png-height-rgb-lsb-20261114.md)
- RANDOM_CASE：已知输入置换恢复间隔 MT19937 输出、GF(2) 状态恢复及留出测试，再解置乱和识别 QR；在线预测与双解码器一致，平台未提交。[方法卡](mt19937-decimated-outputs-permutation-oracle-20261114.md)
- star_receipt：WAMR reference-types 入口的参数/结果 cell 与宿主 argv 容量不匹配；远端读取及字节核验成功，平台未提交。[原有草稿](wamr-ref-types-argv-stack-20261114.md)
- tide_qjs：QuickJS `toReversed` UAF、WeakMap 泄漏、受约束 arena 读写和 CFunctionData 调用；本地及远端复现，平台未提交。[方法卡](quickjs-uaf-weakmap-cfunctiondata-20261114.md)
- moire_luajit：特定构建的表扩容错位、低地址泄漏、PIE 定位及栈迁移；远端读取与重放，平台未提交。[方法卡](luajit-rehash-pie-leak-rop-20261114.md)
- SuperMall：字节码容器筛选、曲线和 helper、受限搜索及 Native/Frida 检查；本地候选通过检查器，白盒和部分密文仍有未解释之处，平台未提交。[方法卡](android-vm-ecc-whitebox-checker-20261114.md)
- FirmDepot：公开发布包提供恢复票据输入，恢复接口相对路径规范化后越界；靶场两次读取一致，平台未提交。[方法卡](firmware-recovery-ticket-path-traversal-20261114.md)
- Offcuts：NTFS 的 MFT、ADS、USN、ledger 与 RS/AES-GCM 组合。现有记录关于事务和分片解释互相冲突，最终认证解密未闭合。[待验证线索](ntfs-usn-rs-aes-gcm-disputed-20261114.md)

## 尚未完成的分析

- Latent Image：已从纸张控制号区分不同副本，并尝试拼接恢复高版本 QR；半分辨率特征点应用到全分辨率时必须同步调整平移。当前可见对话未给出经验证结果。
- marshal_1：已确认嵌套归档内有 Python marshal 题材脚本，静态反汇编和校验链复原已启动；当前可见对话中断，未见经验证结果。
- m1_1：APK 静态和 Android 运行时分析已启动；当前可见对话中断，未见经验证结果，不能与 Python_Native_1 的成功结果混为一题。

## 跨题经验

1. 先固定附件哈希、文件类型、目标协议和本地/远端启动差异，再选择分析工具；错误 JSON 或下载错误页可能伪装成附件。
2. 先还原状态机和数据流，再构造 exploit；每一阶段设置可观察的阳性、负例和完整性约束。
3. 区分推测、局部原语、本地复现、目标端返回、独立复核和平台接受；相同脚本重放不能自动等同于两个独立求解者。
4. 格式和字节级细节常是关键：随机输出步长、twist 回绕、PNG 行长度、填充边界、JNI 重定位、对象布局和运行环境均需按样本验证。
5. 归档时移除答案与凭据，保留可追溯的运行目录、关键步骤、验证方式和失败限制；知识库的正式索引只包含经审核发布的 local 目录。
