---
title: "JPEG 附加 ZipCrypto、PNG 高度修复与 LSB 载荷"
source_challenge: "YJS5_Proof_Sheet"
verification_status: pending
---

# JPEG 附加 ZipCrypto、PNG 高度修复与 LSB 载荷

关键词：JPEG、尾随 ZIP、ZipCrypto、bkcrack、PNG IHDR、CRC32、IDAT、RGB LSB、AES-CBC。

## 适用条件

图片或归档混合封装了其他文件，且同批文件之间存在可验证的共同明文；适用 ZipCrypto，不适用于直接攻击 AES ZIP。

## 方法

1. 分别识别容器签名与边界，检查 JPEG 末尾是否存在追加 ZIP。对 ZIP 的压缩方式、CRC、长度与现有 JPEG 前缀逐项比对；已知明文必须对应同一条目的实际压缩流。
2. 用已知明文恢复 ZipCrypto 密钥并校验解出的条目；保留原始文件，单独输出恢复结果。
3. 比较 PNG IHDR 声明的尺寸、原 CRC 与 IDAT 解压后的完整行数。按位深、颜色类型与过滤字节计算每行大小，确定候选高度后重新验证 CRC，检查底部是否有隐藏内容。
4. 用恢复出的归档口令先测试压缩包，再提取下一张图。不要把隐写扫描器的文件类型猜测直接当成答案。
5. 针对本题的 `cloacked-pixel` 格式，按图像像素顺序提取 R/G/B 最低位，按高位优先打包；前 4 字节为小端加密数据长度，随后为 IV 和 AES-CBC 密文，密钥取口令的 SHA-256。解密时核对载荷长度、CBC 块边界和全部填充字节。
6. 该实现对消息采用 32 字节对齐填充，不能只因 AES 块长为 16 字节就固定使用 16 字节填充检查。用不同密码库验证明文，再根据题目要求确定提交格式。

## 已有证据与限制

原题已完成本地链路，PyCryptodome 与 cryptography 解出相同明文；项目题解标记为独立复现，但现有记录不满足自动发布所需的双人确认，且未见平台提交。不同隐写工具的位序、长度头和填充规则可能不同。

来源：`.runtime/yjs5-proof-sheet-20261114-090316-ce954fc7/analysis/SOLUTION.md`。
