---
title: "QuickJS UAF、WeakMap 定位与 CFunctionData 栈迁移"
source_challenge: "YJS5_tide_qjs"
verification_status: pending
---

# QuickJS UAF、WeakMap 定位与 CFunctionData 栈迁移

关键词：QuickJS、toReversed、Proxy、GC、UAF、WeakMap、typed array、CFunctionData、ROP、seccomp。

## 适用条件

目标嵌入特定 QuickJS 版本并允许脚本与 GC；利用依赖该构建的对象布局、自定义分配器、可复用 chunk 和允许的系统调用。

## 方法

1. 在代理对象的索引 getter 中触发 GC 与分配，检查 `toReversed` 结果是否出现悬空引用；以小型标记和多次受控重放区分 UAF 与脚本异常。
2. 用相近 size class 的 ArrayBuffer 数据块复占对象，利用 DataView 检查对象头。通过 WeakMap 弱引用记录定位对象；完成泄漏后及时删除弱引用，避免后续 GC 遍历被破坏的链表。
3. 逆向 typed-array 校验，确认 detached、对象指针、缓冲区及数据范围的所有约束。将伪对象放在分配器允许的 arena 内，使用哨兵搜索定位，先建立 arena 内读写，再考虑其他区域。
4. 沿真实对象的 context、runtime 和 allocator 函数指针计算 PIE 基址；偏移必须由当前二进制校准，而非沿用另一启动方式的地址关系。
5. 检查普通 C 函数对象的间接调用是否受函数表保护，以及 `C_FUNCTION_DATA` 的 record 指针是否走不同检查路径。确认寄存器与调用约定后，借可控 record 和参数缓冲区完成栈迁移。
6. 先用无敏感标记验证控制流，再按 seccomp 允许的系统调用构造文件读取链。本题采用 `openat/read/write`；输入协议要求发送脚本后保持连接，以便第二阶段读取。

## 已有证据与限制

实际 UAF 链在本地及远端两次取得一致结果；报告中的整数截断路线是题目预期分析，不等同于已按该路线端到端复现。原记录未见平台确认和项目规定的双人独立确认，先保留待审核。字段、偏移、分配顺序与沙箱规则均不能跨构建硬套。

来源：`.runtime/yjs5_tide_qjs_20261114_120601/workspace_coordinator/HWB2026_tide_qjs_solution_20261114.zip` 内的 `WRITEUP.md`。
