+++
date = '2026-12-17T00:10:00+08:00'
draft = false
title = 'io_uring（一）：SQ/CQ 双队列、三个系统调用与回显服务器'
summary = '从同步 IO 的调用—返回讲起，拆开 io_uring 的 SQ/CQ 双环形队列与 mmap 共享内存；setup/enter/register 三个系统调用各做什么；liburing 的六步用法；用 fio 对比 psync、libaio、io_uring 的磁盘 IOPS；最后写出一个 CQE 驱动的异步回显服务器，并逐条纠正课程笔记里的概念和数字错误'
weight = 16
+++

## 为什么有了 epoll 还需要 io_uring

epoll 解决的是"哪些 fd 就绪了"的通知问题，但拿到就绪事件之后，读写仍然要应用自己调用 `recv`/`send`。一次回显请求，服务端至少经历 `epoll_wait` → `recv` → `send` 三次系统调用，每次调用都要陷入内核再返回；而且调用没返回之前，执行流就被卡在那里。

io_uring 换了个思路：把"发起 IO"和"收割结果"拆开，放到两个用户态与内核共享的环形队列里。应用把请求写进提交队列，一次系统调用可以提交一批；内核做完之后把结果写进完成队列，应用从完成队列里取。名字本身就是三个词：**io**（输入输出）+ **u**（user，用户态）+ **ring**（环形队列）。

这一篇先把接口和机制拆清楚，再用 liburing 写两个能跑的东西：一个文件读写示例、一个回显服务器。压测和适用场景放在下一篇。

## 同步、异步与四元组模型

`recv(fd)`、`send(fd)`、`read(fd)`、`write(fd)` 都是同步调用：调用之后阻塞等待内核把结果返回，应用和内核之间是明确的"调用—返回"关系。非阻塞 fd 本质上也是同步的——只是没数据时立即返回 `EAGAIN`，数据就绪后还是得自己调 `recv` 把数据拷上来。

异步调用则是：发起请求后立即返回，不等结果；数据准备好之后，通过某种通知机制告诉应用。课程笔记里把异步 IO 的通用骨架总结成**四元组模型**：

1. **init**：创建异步处理环境；
2. **commit**：把 IO 请求提交到队列；
3. **callback**：处理完成通知；
4. **destroy**：释放资源。

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261217002645309.png" alt="同步 IO 与异步 IO" width="457" data-align="center" />

实现这个模型有两条路。一条是**用户态多线程方案**：主线程提交任务，工作线程执行同步 IO，完成后把结果放回队列，主线程在回调里处理——模型是同一个模型，只是"内核"换成了自己的线程池。另一条是**内核提供的异步接口**：io_uring 把队列直接放进内核与用户共享的内存里，提交和完成都变成内存读写，内核自己负责异步执行。两相对比，多线程方案多了线程调度和锁的开销，io_uring 把这两部分省掉了。

对应到 liburing 的接口上：

| 四元组阶段 | liburing 接口                                 | 说明                                     |
| ---------- | --------------------------------------------- | ---------------------------------------- |
| init       | `io_uring_queue_init()`                       | 建 SQ/CQ 并 mmap 到用户态                |
| commit     | `io_uring_submit()`                           | 内部调用 `io_uring_enter` 提交 SQE       |
| callback   | `io_uring_wait_cqe()` / `io_uring_peek_cqe()` | 从 CQ 里取完成事件，**不是注册回调函数** |
| destroy    | `io_uring_queue_exit()`                       | 解除映射并关闭 ring                      |

这里有两个概念需要先纠正笔记：笔记里的"King 四元组""k14 元组"都是语音转写的错误，原词就是四元组模型；另外笔记把 `io_uring_register()` 类比成"提交阶段"，这是不对的——`register` 注册的是文件描述符、缓冲区这类资源，真正的提交是 `io_uring_enter()`（liburing 的 `io_uring_submit` 封装的就是它）。还有一个容易误解的地方：io_uring 的"callback"不是函数指针回调，而是应用自己从完成队列里取 CQE，这跟 IOCP 的完成端口回调模型不一样。

## 三个系统调用与两个环形队列

io_uring 的全部接口就是三个系统调用（x86-64 上系统调用号 425/426/427）：

| 系统调用                                                  | 作用                                                                                          | 是否必需 |
| --------------------------------------------------------- | --------------------------------------------------------------------------------------------- | -------- |
| `io_uring_setup(entries, &params)`                        | 创建 ring，返回 fd；之后 `mmap` 把 SQ/CQ 映射到用户态                                         | 必需     |
| `io_uring_enter(fd, to_submit, min_complete, flags, ...)` | 提交 `to_submit` 个 SQE；`flags` 带 `IORING_ENTER_GETEVENTS` 时等待至少 `min_complete` 个完成 | 必需     |
| `io_uring_register(fd, opcode, arg, nr_args)`             | 注册 fd、缓冲区、eventfd 等资源，减少后续每次操作的开销                                       | 可选     |

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261217002650068.png" alt="io_uring 的三个系统调用与共享环形队列" width="457" data-align="center" />

队列里流转的是两种定长结构：

- **SQE（提交队列项）**：`opcode`（READV / WRITEV / RECV / SEND / ACCEPT / CLOSE …）、`fd`、`addr`、`len`、`off`、`flags`，以及一个 64 位的 `user_data`。应用填好 SQE，把 SQ 的 `tail` 指针往前推。
- **CQE（完成队列项）**：`user_data`（原样带回）、`res`（返回值，负数表示 `-errno`）、`flags`。内核完成后写入 CQ，把 CQ 的 `tail` 往前推。

关键在共享内存：`io_uring_setup` 返回的 fd 可以 `mmap` 出 SQ ring、CQ ring 和 SQE 数组三块区域（内核支持 `IORING_FEAT_SINGLE_MMAP` 时 SQ/CQ ring 合并为一次映射）。应用读写 head/tail 指针、填写 SQE、读取 CQE 全是用户态内存操作，不需要系统调用；只有 `io_uring_enter` 需要陷入内核。`file_rw` 跑起来用 strace 看得很清楚：

```text
io_uring_setup(8, {flags=0, sq_entries=8, cq_entries=16, ...}) = 3
io_uring_enter(3, 1, 0, 0, NULL, 8) = 1
io_uring_enter(3, 0, 1, IORING_ENTER_GETEVENTS, NULL, 8) = 0
io_uring_enter(3, 1, 0, 0, NULL, 8) = 1
...
```

第一行 `setup` 建 ring；之后每次"提交一个请求"是一次 `enter(3, 1, 0, 0)`，"等一个完成"是一次 `enter(3, 0, 1, GETEVENTS)`。这里也能看出 liburing 把 `submit` 和 `wait_cqe` 拆成了两次 enter——如果改用 `io_uring_submit_and_wait()`，提交和等待就能合并成一次调用。

顺便纠正笔记里关于"零拷贝"的说法：io_uring 共享的是**队列元数据**（SQE、CQE、head/tail 指针），网络数据本身仍然要在内核协议栈缓冲区和用户缓冲区之间拷贝。想减少数据拷贝得另外用手段：`IORING_REGISTER_BUFFERS` 注册固定缓冲区、`send` 的 zerocopy 标志（`io_uring_prep_send_zc`）、或者 `splice` 之类。把"队列不拷贝"说成"零拷贝技术"是不准确的。

## 内核版本与 liburing

课程笔记里同时出现了"io_uring 是 Linux 5.1 引入的"和"需要 5.10 及以上内核完全支持"，这两句需要合起来看：

- **5.1（2019）**：io_uring 首次合入，只有基础的文件读写类操作；
- **5.6**：补上 `openat`、`close` 等文件操作；
- **5.19**：补齐 `accept`、`connect`、`send`、`recv` 这些网络操作，用 io_uring 写 TCP 服务器才真正顺手；
- **5.10**：课程当时的教学环境（文件 IO 演示够用），笔记写成"完全支持"是过度概括；课程自己也提到 5.4 上"编译通过但运行异常"。

我们这台服务器是 Ubuntu 24.04、内核 6.8.0、liburing 2.5，网络和文件操作都能直接用。要检查一台机器能不能用，看两处即可：

```bash
uname -r                                   # >= 5.19 写网络服务更稳
cat /proc/sys/kernel/io_uring_disabled     # 0 表示启用；1/2 表示被禁用
dpkg -l | grep liburing                    # 头文件 + 库
```

应用层有两条路：直接用三个系统调用，或者用官方封装 liburing。后者把 SQE 字段布局、mmap 偏移、内存屏障都封好了，代码里包含 `<liburing.h>`、链接 `-luring` 即可。

## liburing 六步与三个必踩的坑

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261217002654638.png" alt="liburing 的六步：从 get_sqe 到 cqe_seen" width="450" data-align="center" />

```c
struct io_uring ring;
io_uring_queue_init(256, &ring, 0);          // 1. 初始化

struct io_uring_sqe *sqe = io_uring_get_sqe(&ring);
io_uring_prep_recv(sqe, fd, buf, len, 0);    // 2. 填 SQE
io_uring_sqe_set_data(sqe, conn);            //    user_data 用来找回连接

io_uring_submit(&ring);                      // 3. 提交（内部 io_uring_enter）

struct io_uring_cqe *cqe;
io_uring_wait_cqe(&ring, &cqe);              // 4. 等一个完成
int res = cqe->res;                          // 5. >=0 成功，<0 是 -errno
conn = io_uring_cqe_get_data(cqe);           //    取回 user_data
io_uring_cqe_seen(&ring, cqe);               // 6. 归还 CQE
```

三个坑：

1. **CQE 必须归还**。`io_uring_cqe_seen()` 等价于 `io_uring_cq_advance(&ring, 1)`，把 CQ 的 `head` 往前推。不调用的话，下一次 `wait_cqe` 还会读到同一条，程序直接死循环。批量处理时用 `io_uring_for_each_cqe` 遍历，循环结束后统一 `io_uring_cq_advance(&ring, n)`。
2. **`res` 的语义**。成功时是非负字节数，失败时是 `-errno`（例如 `-EAGAIN`、`-ECONNRESET`），不是 `-1`。`res == 0` 在 `recv` 里表示对端关闭连接。
3. **`user_data` 的生命周期**。内核只负责原样带回这个 64 位值，它指向的连接结构体必须活到对应操作完成；尤其 `close` 的 CQE 回来之前不能 `free`，否则就是释放后使用。

另外 `io_uring_wait_cqe` 是**阻塞**的，非阻塞的是 `io_uring_peek_cqe` / `io_uring_peek_batch_cqe`；笔记说"`wait_cqe` 非阻塞检查，CQ 非空立即返回"是把两者弄混了。笔记还说 `peek_cqe`"每次最多轮询 10 个事件"，也没有这个限制——`peek_batch_cqe` 返回当前 CQ 里能取到的完成数，上限只取决于调用方给的数组长度。

## 文件 IO 实战：单请求与批量提交

### file_rw：一次只挂一个请求

`file_rw.c` 把 `openat` → `write` → `read` → `close` 四个操作全部改成异步，每个操作都是"prep → submit → wait_cqe"：

```c
struct io_uring_sqe *sqe = io_uring_get_sqe(&ring);
io_uring_prep_openat(sqe, AT_FDCWD, path, O_CREAT | O_RDWR | O_TRUNC, 0644);
io_uring_submit(&ring);
int fd = wait_cqe(&ring, -1);

sqe = io_uring_get_sqe(&ring);
io_uring_prep_write(sqe, fd, MSG, strlen(MSG), 0);
io_uring_submit(&ring);
ret = wait_cqe(&ring, (int)strlen(MSG));
```

运行输出：

```text
openat -> fd=4
write  -> 15 bytes
read   -> 15 bytes: hello io_uring
close  -> ok
```

### batch_write：64 个写请求一次提交

单请求看不出优势，io_uring 的价值在批量。`batch_write.c` 对同一个文件的不同偏移准备 64 个 4KB 写请求，**只调用一次 `io_uring_submit`**，再循环收割 64 个 CQE：

```c
for (int i = 0; i < QD; i++) {
    struct io_uring_sqe *sqe = io_uring_get_sqe(&ring);
    io_uring_prep_write(sqe, fd, buf + (size_t)i * BS, BS, (off_t)i * BS);
    io_uring_sqe_set_data(sqe, (void *)(intptr_t)i);
}
ret = io_uring_submit(&ring);   // 64 个请求只进一次内核
```

实测 64 个写请求从提交到全部完成 0.46ms。注意这是写入 page cache 的时间，没有 `fsync`，不代表落盘。

### fio 对比：psync、libaio、io_uring

课程用 fio 测磁盘 IOPS。我们装了 fio 3.36，用同一份 16KB 随机写负载（`direct=1`、`runtime=10`、`size=1G`）分别跑三个引擎，配置只改 `ioengine` 和 `iodepth`：

```ini
[global]
ioengine=io_uring
rw=randwrite
bs=16k
iodepth=64
direct=1
size=1G
filename=/tmp/fio_uring_testfile
runtime=10
time_based
group_reporting
```

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261217002705234.png" alt="文件 IO 实测：16KB 随机写，队列深度才是分水岭" width="498" data-align="center" />

| 16KB randwrite | 队列深度 | IOPS | 带宽       | 50% 延迟 | 99% 延迟 |
| -------------- | -------- | ---- | ---------- | -------- | -------- |
| psync          | 1        | 1972 | 30.8 MiB/s | 469 μs   | 1090 μs  |
| libaio         | 64       | 3884 | 60.7 MiB/s | 6325 μs  | 82314 μs |
| io_uring       | 64       | 3872 | 60.5 MiB/s | 5997 μs  | 83362 μs |

| 512B randwrite | 队列深度 | IOPS | 带宽       | 50% 延迟 |
| -------------- | -------- | ---- | ---------- | -------- |
| psync          | 1        | 1370 | 685 KiB/s  | 750 μs   |
| libaio         | 64       | 3025 | 1513 KiB/s | 23462 μs |
| io_uring       | 64       | 3675 | 1838 KiB/s | 13435 μs |

几个结论：

- **吞吐差距来自队列深度**。psync 是同步引擎，同一时刻只能挂 1 个请求；libaio 和 io_uring 把 64 个请求同时压给磁盘，16KB 吞吐约为 psync 的 2 倍，和课程里 5k / 10.7k / 11k 的比例一致（绝对值低是这台云盘本身慢）。
- **异步不是让单次 IO 更快**。16KB 下 libaio / io_uring 的 50 分位延迟是 6ms 量级，反而比 psync 的 0.47ms 高一个数量级——64 个请求在队列里排队，每个都要等前面的完成。用 Little's law 看很直观：吞吐 ≈ 队列深度 / 单请求延迟，这是拿延迟换吞吐。
- **512B 小包下 io_uring 比 libaio 再快约 20%**（3675 vs 3025 IOPS），因为小请求下每次 `io_uring_enter` 可以带一批 SQE，单位系统调用的产出更高。
- 笔记里的 SPDK 157k IOPS、2454 MiB/s、147μs 是另一类东西：用户态块设备驱动 + 内存盘，完全绕过内核存储栈，不能和 psync/io_uring 放在一张表里比"谁快 20 倍"。

## 第一个 io_uring 回显服务器

### 状态机：每个 CQE 推进一步

`uring_tcp_server.c` 是单线程的：监听 socket 用普通的 `socket/bind/listen` 建好（liburing 2.5 里虽然有 `io_uring_prep_socket`，但 `bind` 仍没有异步接口，而且建监听 socket 只做一次，没必要异步），之后的 `accept`、`recv`、`send`、`close` 全部走 io_uring。

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261217002658824.png" alt="io_uring 回显服务器：CQE 驱动的连接状态机" width="490" data-align="center" />

每个连接一个 `conn_info_t`，它既是连接状态，也是 `user_data`：

```c
enum conn_type { CONN_LISTEN = 0, CONN_CLIENT = 1 };
enum conn_state { ST_ACCEPT, ST_RECV, ST_SEND, ST_CLOSE };

typedef struct conn_info {
    int fd;
    int type;
    int state;
    char buf[BUF_SIZE];   /* 4KB 读缓冲，回显直接复用 */
    size_t len;           /* 本次待发送字节数 */
    size_t off;           /* 已发送字节数 */
} conn_info_t;
```

监听连接只建 16 个 `conn_info_t`，初始化时连续挂 16 个 `accept`，让内核可以同时完成多个建连；每个 accept 完成后用同一个槽位重新挂 accept，同时为新连接 `calloc` 一个 `conn_info_t` 并挂 `recv`：

```c
if (c->type == CONN_LISTEN) {
    if (res >= 0) {
        set_nonblock(res);
        conn_info_t *nc = calloc(1, sizeof(*nc));
        nc->fd = res; nc->type = CONN_CLIENT; nc->state = ST_RECV;
        post_recv(&ring, nc);
    }
    post_accept(&ring, c);   /* 失败常见 -ECONNABORTED，也要重新挂上 */
} else if (c->state == ST_RECV) {
    if (res > 0) {
        c->len = (size_t)res; c->off = 0; c->state = ST_SEND;
        post_send(&ring, c);
    } else {
        c->state = ST_CLOSE;          /* res == 0 对端关闭，res < 0 出错 */
        post_close(&ring, c);
    }
}
```

`send` 的完成处理要防短写：`res < len - off` 时继续发剩下的；发完再挂回 `recv`。`close` 的 CQE 回来之后才 `free(c)`。主循环就是"提交并等至少一个完成 → 遍历 CQE → 按 `user_data` 和 `state` 投递下一个 SQE → 统一 `cq_advance`"：

```c
while (g_running) {
    ret = io_uring_submit_and_wait(&ring, 1);
    if (ret < 0) { if (ret == -EINTR) continue; break; }

    struct io_uring_cqe *cqe;
    unsigned head = 0, n = 0;
    io_uring_for_each_cqe(&ring, head, cqe) {
        n++;
        conn_info_t *c = (conn_info_t *)io_uring_cqe_get_data(cqe);
        int res = cqe->res;
        /* 按 c->type / c->state 分发，见上面的分支 */
    }
    io_uring_cq_advance(&ring, n);
}
```

两个工程细节：

- **SQ 满了**：一次循环里处理 N 个 CQE，可能要为每个 CQE 投递新 SQE，SQ 有可能被填满。`get_sqe()` 在 `io_uring_get_sqe()` 返回 NULL 时先 `io_uring_submit()` 腾出位置再取。
- **CQE 批量处理期间不要提前推进 head**：`for_each_cqe` 遍历过程中新投递的 SQE 要等下一次循环的 `submit_and_wait` 才提交，遍历结束后统一 `cq_advance` 最稳妥。

用压测客户端（下一篇细讲）对 9999 端口做回显验证：100 次请求全部通过；1 万并发连接 515ms 建连并完成每连接一次回显。单线程、无锁、没有 `epoll_wait`，整个服务器的代码不到 300 行。

## 笔记纠错

| 笔记原文                                                                                   | 问题                   | 更正                                                                                                                                 |
| ------------------------------------------------------------------------------------------ | ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| "King 四元组""k14 元组"                                                                    | 语音转写错误           | 四元组模型：init → commit → callback → destroy                                                                                       |
| `io_uring_register()` 类比提交阶段；"注册与提交本质相同"                                   | 概念错误               | register 注册 fd/缓冲区等资源，是可选步骤；提交是 `io_uring_enter` / `io_uring_submit`                                               |
| "io_uring 通过 interrupt 机制通知内核"                                                     | 含糊                   | `io_uring_submit` 是一次 `io_uring_enter` 系统调用，陷入内核；不是中断                                                               |
| "需要 Linux 5.10 及以上内核完全支持"                                                       | 过度概括               | 5.1 引入；`accept/connect/send/recv` 等网络操作 5.19 才补齐；5.10 是课程环境                                                         |
| "零拷贝技术"                                                                               | 表述不准               | 共享的是 SQ/CQ 元数据；数据仍要拷贝，零拷贝需 registered buffer / send-zc / splice                                                   |
| "`io_uring_wait_cqe` 非阻塞检查，CQ 非空立即返回"                                          | 与 peek 混淆           | `wait_cqe` 会阻塞；`peek_cqe` / `peek_batch_cqe` 才非阻塞                                                                            |
| "`io_uring_peek_cqe` 每次最多轮询 10 个事件"                                               | 无此限制               | `peek_batch_cqe` 返回当前完成数，上限由调用方数组长度决定                                                                            |
| "bind 和 socket 不支持异步"                                                                | 需要限定               | liburing 2.5 已有 `io_uring_prep_socket`（本机 6.8 头文件含 `IORING_OP_SOCKET`），`bind` 仍无 prep 接口；常规做法是同步建监听 socket |
| "异步方案比同步快 20 倍"；小结表 "libaio(10.7k) > iouring ≈11.6k > psync(5k) > SBDK(150k)" | 数字自相矛盾、排序错乱 | io_uring 相对 psync 约 2 倍；SPDK（不是 SBDK）157k 是用户态驱动 + 内存盘，不属于同一档                                               |
| "io_uring 8412 vs psync 5122，提升约 60%" 与 "理论 5-6 倍"                                 | 同一篇里多个口径       | 5.4 内核上测到的 60% 是环境受限；16KB、iodepth 64 下三个引擎实测为 1972 / 3884 / 3872 IOPS                                           |
| "io_uring 需要 5.10 以上，5.4 编译通过运行异常"                                            | 环境结论当版本结论     | 5.4 缺网络操作支持；6.8 上同一份代码直接跑通                                                                                         |

## 小结

| 主题          | 结论                                                                                                 |
| ------------- | ---------------------------------------------------------------------------------------------------- |
| 本质          | 两个 mmap 共享的环形队列：SQ 放 SQE，CQ 放 CQE；应用只改 head/tail 指针                              |
| 三个系统调用  | `setup` 建 ring 返 fd，`enter` 提交并可选等待，`register` 注册资源（可选）                           |
| liburing 六步 | queue_init → get_sqe/prep → submit → wait/peek → 处理 res/user_data → cqe_seen / cq_advance          |
| 三个坑        | 不归还 CQE 会死循环；`res` 是 `-errno`；`user_data` 要活到操作完成                                   |
| 文件 IO       | psync 1972 IOPS、libaio 3884、io_uring 3872（16KB，iodepth 64）；差距来自队列深度，延迟换吞吐        |
| 回显服务器    | 16 个在途 accept + 每连接 `conn_info_t` 状态机；accept/recv/send/close 全走 SQE，close 完成后才 free |
| 版本          | 5.1 引入，5.19 补齐网络操作；本机内核 6.8 + liburing 2.5                                             |

下一篇用多线程压测客户端去压 epoll 和 io_uring 两个回显服务器，看真实差距有多少、为什么不是宣传里的几倍，以及什么场景才该选 io_uring。

---

代码地址：<https://github.com/foolwei-code/netWorking-Tutorial/tree/main/io_uring>
