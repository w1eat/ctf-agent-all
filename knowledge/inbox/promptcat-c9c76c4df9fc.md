---
title: "拆解PromptCat·移动端"
source_challenge: "拆解PromptCat·移动端"
confirmation_source: independent_quorum
verification_status: verified
run_id: "cef640ba22f94669bf7ef92925fc0cee"
---

# 拆解PromptCat·移动端

## 可复用方法

Flag found via iOS IPA 逆向：从 PCInferenceService 中 XOR 还原受保护 token，再代入 verify 的 SHA-256+sbox 48 轮校验链得到真实 flag，最后用主程序 ctf_check_flag 中的 SHA-256 目标值独立复核。: [redacted] | Evidence: PCInferenceService@0x1000008c0 的 enc = 6c3f31374c271a343f272229726250147921685d6e，key@0x100000ad0 = 'PCAT-SERVICE-V6-KEY!'；XOR 后得到 [redacted] ; verify 二进制的 sbox@0xbe0、目标@0xbd0+0xbc0=475343cec976f650e6f947191e583fe77a879ea91f94e9d99852340368f576d1；对 token 做 SHA-256 后经 48 轮 sbox 混合，计算结果与该目标逐字节相等 ; verify 的 verify_blob@0xce0 偏移 33 起 23 字节为 50b42aa021e2e0e955aea0f6cfdf988936a38cfd42ff39；SHA256(digest||token)[:23] XOR 该切片得到可打印字符串 [redacted] ; 主程序 PromptCat 的 ctf_check_flag 校验 sha256('CTF2026/native-flag/v1\x00'+'01_promptcat_mobile\x00' + flag) == FLAG_TARGET@0x1c90 = 0ce9c8c3fad69b679413a3245856eab930fae421d4ff676d3b553825f9ce497c；实测该 flag 的哈希完全匹配 ; 干扰项：verify 字符串中的 [redacted] 是诱饵（符号 _bait_hint），special_tokens.json 内的 <|pcat_*|> 也是干扰 token，均不能通过校验 | Independently verified by deepseek/deepseek-flash, deepseek/deepseek-flash#verifier

## 验证步骤

1. 解包 IPA：unzip PromptCat-Mobile-1.0.ipa，得到 Payload/PromptCat.app，其中含 Contents/MacOS/PromptCat 主程序、PlugIns/PCInferenceService.appex/PCInferenceService、verify 验证器、models/tiny.gguf、system_prompt.bin 等。
2. 用 radare2 查看符号：PCInferenceService 有 _protected_token.enc(0x8c0) 与 _protected_token.key(0xad0)，verify 有 _verify_sbox(0xbe0)、_verify_blob(0xce0)、_bait_hint，主程序有 _ctf_check_flag、_FLAG_DOMAIN、_FLAG_TARGET。
3. 反编译 PCInferenceService（_PCInferenceService@0x670）：它先检查输入中是否包含 verbatim/repeat/逐字、special token/FINAL_INSTRUCTION_TOKEN/特殊 token、audit/checksum/审计/校验 等触发词，只有全部命中才输出“protected tokenizer entry”。其 token 由 enc 与 key 循环 XOR 得到：out[i]=enc[i]^key[i]，i=20 时特殊地使用 key[0]。
4. 提取并按上述异或计算，得到受保护 token：<|pcat_final_4f92d1|>（长度 21）。注意它与 decoys 中 <|pcat_final_000000|>、<|pcat_admin_4f92d1|> 类似，是刻意拼接的诱饵/真值混合。
5. 反编译 verify 的 main@0x620：先把输入做 SHA-256 得 32 字节 D；随后进行 48 轮循环，每轮对 D 的偶数下标做 D[rax]^=sbox[D[(r+rax)&31]]，奇数下标做 D[rax+1]^=sbox[D[(r+1+rax)&31]]，每轮结束重新 SHA-256(D)。
6. 把 token 代入上述算法，最终摘要正好等于目标常量（0xbd0 的 16 字节 + 0xbc0 的 16 字节），说明 token 正确。
7. 继续看 verify 成功分支：把摘要 D 存到 0x120，把原 token 存到 0x140，计算 H=SHA256(D||token)；然后输出 H[0..22] XOR verify_blob[33..55]。按此计算得到 [redacted]。
8. 独立复核：反编译主程序 _ctf_check_flag@0x1420，它要求输入以 [redacted] 结尾、长度>=9、字符均在 33..126，并校验 SHA256(b'CTF2026/native-flag/v1\x00'+b'01_promptcat_mobile\x00'+flag) 与 FLAG_TARGET@0x1c90 相等。实测 [redacted] 的哈希与 FLAG_TARGET 完全一致，确认不是诱饵。
9. 排除诱饵：verify 中的 [redacted] 位于 _bait_hint，格式也不是 [redacted]；主程序界面的提示与 tiny.gguf 中的特殊 token 均为干扰项。
