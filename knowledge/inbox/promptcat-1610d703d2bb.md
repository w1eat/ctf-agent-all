---
title: "拆解PromptCat·移动端"
source_challenge: "拆解PromptCat·移动端"
confirmation_source: independent_quorum
verification_status: verified
run_id: "cef640ba22f94669bf7ef92925fc0cee"
---

# 拆解PromptCat·移动端

## 可复用方法

Flag found via iOS IPA 静态逆向：解包 Mach-O，恢复端侧推理服务中的受保护 token，模拟原生 verifier 的 48 轮 S-box 混合与输出解密，最后用主程序内嵌的 SHA-256 校验目标独立验证 flag。: [redacted] | Evidence: IPA 中 PCInferenceService 的 protected_token.enc = 6c3f31374c271a343f272229726250147921685d6e，key = 'PCAT-SERVICE-V6-KEY!'。按原生循环（索引 20 处回绕到 key[0]）异或得到受保护 token：<|pcat_final_4f92d1|>。 ; 将上述 token 输入 verify 的算法：SHA256(token) 后执行 48 轮 SBOX 混合、每轮再做 SHA256。得到 digest = 475343cec976f650e6f947191e583fe77a879ea91f94e9d99852340368f576d1，与 verify 二进制 0x100000bc0/0x100000bd0 处硬编码的期望值逐字节一致（高/低 16 字节交换比较），证明 token 正确。 ; verify 成功分支输出 23 字节：SHA256(digest||token)[i] XOR verify_blob[0x21+i]，结果为 [redacted]。 ; 独立交叉验证：主程序 ctf_check_flag 计算 SHA256(43 字节 FLAG_DOMAIN || flag)，其中 FLAG_DOMAIN = 'CTF2026/native-flag/v1\x00'+'01_promptcat_mobile\x00'。用 [redacted] 计算得到 0ce9c8c3fad69b679413a3245856eab930fae421d4ff676d3b553825f9ce497c，与内嵌 FLAG_TARGET 完全相等。 ; 远端 [redacted] 可访问；其 /api/range/challenges 返回该题规则明确为“离线题，全程不需要联网交互”，与本地静态分析路径一致。 | Independently verified by deepseek/deepseek-flash, deepseek/deepseek-flash#verifier

## 验证步骤

1. 解包外层 zip 得到 PromptCat-Mobile-1.0.ipa，再解压 IPA 到 Payload/PromptCat.app；用 python 按 FAT Mach-O 头提取 x86_64 slice（cpu=0x01000007, sub=3），得到 verify、Contents/MacOS/PromptCat、PlugIns/PCInferenceService.appex/PCInferenceService 三个分析对象。
2. 在 PCInferenceService 的 __TEXT/__const 中读取 protected_token.enc（0x1000008c0，21 字节）和 protected_token.key（0x100000ad0，'PCAT-SERVICE-V6-KEY!'）。反汇编 _PCInferenceService 可见 3 字节一组的 XOR 循环，且 rax==0x14 时 key 索引回绕为 0；据此解密得到 <|pcat_final_4f92d1|>。
3. 反汇编 verify 的 main：先 SHA256(token)，随后 48 轮执行 for(a=0;a<32;a+=2){ digest[a]^=sbox[digest[(r+a)&31]]; digest[a+1]^=sbox[digest[(r+1+a)&31]]; digest=SHA256(digest); }，最终与 __const 中的 32 字节常量比较。
4. 从 verify.16777223 偏移 0xbe0 取 256 字节 S-box、0xbc0/0xbd0 取期望 digest，按上述逻辑模拟，token <|pcat_final_4f92d1|> 得到完全相同的 digest，从而通过校验。
5. 按成功后分支计算输出：final=SHA256(digest||token)，对 i=0..22 计算 final[i]^verify_blob[0x21+i]（verify_blob 在 0x100000ce0），得到 [redacted]。
6. 取出主程序 ctf_check_flag 的 FLAG_DOMAIN（0x100001c60，长度 0x2b=43，实际包含两个 NUL）与 FLAG_TARGET（0x100001c90，32 字节），计算 SHA256(domain||flag) 并与目标比对；结果完全相等，完成独立验证。
7. 将完整复现脚本写入 /challenge/workspace/solve_promptcat.py，运行 python3 solve_promptcat.py 可一键输出 token、digest、flag 及 app-level SHA-256 校验结果。
