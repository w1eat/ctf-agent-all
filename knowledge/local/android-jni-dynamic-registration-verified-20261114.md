---
title: "Android JNI 动态注册与多段校验逆向"
source_challenge: "YJS5_Python_Native_1"
verification_status: verified
confirmation_source: independent_quorum
run_id: "yjs5-python-native-20261114-01"
---

# Android JNI 动态注册与多段校验逆向

关键词：Android、APK、Chaquopy、Python、JNI_OnLoad、RegisterNatives、ELF 重定位、Unicorn、S-box。

## 适用条件

APK 将输入拆成多个片段，分别交给 Python 和 Native 检查；Native 库既暴露常规 JNI 导出，又可能通过 `RegisterNatives` 注册另一实现。需取得 APK、匹配架构的 ELF 和 Java 方法签名。

## 方法

1. 从 Activity 或调用方记录总长度、切片位置、库加载顺序与每段返回值的组合方式，避免对完整输入套用单个检查器。
2. 检查应用资源中的 Python 包，提取实际模块并反汇编或还原逻辑。若按半字节查 S-box 后比较常量，建立逆映射并验证每个目标字节在值域内。
3. 跟踪 `JNI_OnLoad` 的类名、签名和 `RegisterNatives` 表，对函数指针继续解析 ELF 重定位。将真实注册目标与同名 `Java_...` 导出分别反汇编；仅看到名字相同不能证明导出函数真正被调用。
4. 对 Native 分组变换明确字节序、32 位截断、符号位分支及循环次数。逆运算应在相同整数宽度下进行，再用原始实现正向校验。
5. 若 Android 库不能在 glibc 环境直接加载，可用 Unicorn 映射匹配架构 ELF、实现最小 JNI 函数表，并处理必要重定位。遇到指令不支持，检查模拟器 CPU 模型是否提供对应指令集。
6. 对真实注册检查器分别运行精确候选与至少两个近似负例；再独立复核 Python 与 Native 拼接长度和调用位置。

## 验证与限制

原题的协调分析和独立验证分别确认注册入口与逆变换；Unicorn 对正确输入通过、对两个近似输入拒绝。平台未提交。该样本使用 x86-64；其他 ABI、动态注册失败、壳保护或 JNI 表偏移变化都需要重新核验。

证据位于 `.runtime/yjs5-python-native-20261114-01/workspaces/verify2/EVIDENCE.md`。原有待审核草稿保留在 inbox，避免覆盖既有内容。
