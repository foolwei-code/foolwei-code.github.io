+++
date = '2026-12-16T17:40:00+08:00'
draft = false
title = '协程调度器：三容器、epoll 钩子与性能实测'
summary = '协程库好不好用看钩子，快不快看调度器。ready 双向链表、sleep 最小堆、按 fd 索引的 wait 表加 epoll 如何协作；带超时的 co_poll 为什么同时挂在两个容器里；dlsym(RTLD_NEXT) 钩子怎么把 EAGAIN 变成让出、connect 的 EINPROGRESS 怎么等；为什么 Ubuntu 下 recv 钩子会被 _FORTIFY_SOURCE 绕过；以及 ucontext、NtyCo ucontext 与汇编三种切换路径的实测对比和 1 万并发连接压测'
weight = 15
+++

## 调度器要解决的问题

上一篇把协程拆成了三件事：控制块、上下文切换、栈。但一个协程库能不能撑起几万连接，取决于调度器怎么管它们。课程笔记里把调度器的职责归为四条：

1. **管理大量协程**：创建、回收、记录状态；
2. **决定谁下一个运行**：就绪队列与切换策略；
3. **处理 IO 等待**：协程等 fd 时挂起，fd 就绪时唤醒；
4. **处理定时任务**：`co_sleep`、带超时的 IO 等待。

NtyCo 用三个容器回答这些问题：`ready`（TAILQ 双向链表）、`sleeping`（红黑树，按 `sleep_usecs` 排序）、`waiting`（红黑树，按 fd 排序），再加一个 `epoll_fd` 和一个 `eventfd` 做事件通知。我们的 `custom-Coroutine` 保留了同样的三容器模型，但做了两处替换：

| 容器 | NtyCo | custom-Coroutine | 理由 |
| --- | --- | --- | --- |
| 就绪队列 | `TAILQ` 双向链表 | 侵入式双向链表 | FIFO 轮转，O(1) 入队/出队 |
| 定时容器 | 红黑树（按相对时间） | 最小堆（按绝对到期时间） | 只需取最小值、插任意值、删任意值，堆实现更短 |
| 等待容器 | 红黑树（按 fd） | 数组（下标 = fd） | fd 是小整数，数组 O(1) 直接索引，按需扩容 |
| 事件通知 | `epoll_fd` + `eventfd` | 同左 | 跨线程打断 `epoll_wait` |

![调度器总体结构](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261216175212542.png)

## 三容器与状态机

### 五个状态与各自的归属

每个协程同一时刻只处于五个状态之一：

| 状态 | 含义 | 在哪个容器里 |
| --- | --- | --- |
| `READY` | 可运行，等调度器取出 | `ready` 链表（`in_ready = 1`） |
| `RUNNING` | 正在 CPU 上执行 | 不在任何容器，`sched->current` 指向它 |
| `WAIT` | 等 fd 的 IO 事件 | `wait_table[fd]`，同时注册在 epoll |
| `SLEEP` | 等定时到期 | `sleep` 最小堆（`heap_idx >= 0`） |
| `EXITED` | 函数返回，待回收 | 由调度器立即 `free` 栈与 `co_t` |

![协程状态机与容器归属](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261216175221671.png)

状态流转里最值得说的是 `co_poll` 带超时的情况：**一个协程可以同时挂在 wait 表和 sleep 堆里**。我们在 `co_t` 里没有用状态位记录“在哪个容器”，而是用三个独立字段：

```c
int in_ready;        // 是否在 ready 链表
int heap_idx;        // 在 sleep 堆的下标，-1 表示不在堆中
int wait_fd;         // 正在等待的 fd，-1 表示不在等待
```

这样带超时的 `WAIT` 就是“`status = WAIT` + `wait_fd >= 0` + `heap_idx >= 0`”。谁先到就由谁负责把另一边的登记摘掉：

- **IO 先到**：`co_wake_fd` 移出 wait 表、`EPOLL_CTL_DEL`，如果 `heap_idx >= 0` 再 `co_heap_remove` 摘掉定时器，`revents = epoll 事件`；
- **超时先到**：`co_wake_expired` 弹出堆顶，如果 `wait_fd >= 0` 再取消 wait 登记，`revents = 0`。

`co_poll` 的返回值因此有两种语义：`> 0` 是 epoll 事件掩码，`0` 是超时，`-1` 是出错。NtyCo 的 `nty_poll_inner` 没填 `fds[].revents`，返回值固定是 `nfds`，调用方只能再 `poll(fd, 1, 0)` 自己探测一次；我们直接返回事件掩码，钩子层省掉一次探测。

### sleep 最小堆：按绝对时间排

`co_sleep(ms)` 不做相对时间减法，而是记录**绝对到期时间** `sleep_until = now_us() + ms * 1000`。用 `CLOCK_MONOTONIC` 的微秒时间，堆顶永远是最早到期的协程：

```c
static void co_wake_expired(co_schedule_t *s) {
    uint64_t now = co_now_us();
    while (s->sleep_n > 0) {
        co_t *co = s->sleep_heap[0];
        if (co->sleep_until > now) break;
        co_heap_remove(s, co);              // 出堆，heap_idx = -1
        if (co->wait_fd >= 0) {             // 带超时的 WAIT
            co_wait_remove(s, co->wait_fd);
            co->revents = 0;                // 0 表示超时
        }
        co->status = CO_STATUS_READY;
        co_ready_push(s, co);
    }
}
```

堆的删除操作要支持任意下标（`co_poll` 被 IO 提前唤醒时要摘掉定时器），所以 `co_t` 里存了 `heap_idx`：删除时把堆尾元素搬到空位，再根据和父节点的大小关系决定上浮还是下沉。NtyCo 用红黑树也能做到 O(log n)，但堆的代码只有几十行，缓存局部性也更好。

### 等待表与 epoll：用 level-triggered 而不是 ET

`wait_table` 是一个按 fd 索引的指针数组，初始 1024 项，遇到更大的 fd 就翻倍扩容。`co_poll` 注册时：

```c
int co_wait_add(co_schedule_t *s, int fd, co_t *co, uint32_t events) {
    if (co_wait_grow(s, fd) < 0) { errno = ENOMEM; return -1; }
    if (s->wait_table[fd] != NULL) { errno = EBUSY; return -1; }

    struct epoll_event ev = { .events = events, .data.fd = fd };
    if (epoll_ctl(s->epoll_fd, EPOLL_CTL_ADD, fd, &ev) < 0) {
        if (errno != EEXIST) return -1;
        if (epoll_ctl(s->epoll_fd, EPOLL_CTL_MOD, fd, &ev) < 0) return -1;
    }
    s->wait_table[fd] = co;
    co->wait_fd = fd;
    co->wait_events = events;
    s->nwait++;
    return 0;
}
```

这里用**水平触发（LT）**而不是 ET：`co_wake_fd` 被唤醒后直接 `EPOLL_CTL_DEL` 把 fd 移出 epoll，等协程下次再 `co_poll` 时重新 `ADD`。这样做的好处是钩子层逻辑简单——每次 `recv` 返回 `EAGAIN` 就注册一次、让出一次，不需要像 ET 那样在钩子里循环读到 `EAGAIN` 为止，也不会因为边缘事件丢失而永久挂起。代价是每次等待多两次 `epoll_ctl` 系统调用，对于以网络 IO 为主的协程来说可以接受。

两个边界处理：

- **同一个 fd 同时只允许一个协程等待**：`wait_table[fd]` 非空直接返回 `EBUSY`。真实服务器里一个连接通常只被一个协程读写，够用；要支持多协程等同一 fd，需要把表项改成等待队列。
- **`close(fd)` 时唤醒等待者**：`close` 钩子会调用 `co_wake_fd(s, fd, EPOLLERR | EPOLLHUP)`，把还在等这个 fd 的协程唤醒并让它收到错误事件，避免永久挂起。NtyCo 的 `nty_close` 是空实现（`#if 0` 掉了唤醒逻辑），fd 被别的协程关掉时等待者会一直卡着。

### 调度主循环：先处理定时，再阻塞等 IO

`co_schedule_run` 的骨架和 NtyCo 的 `nty_schedule_run` 一致：

```c
int co_schedule_run(void) {
    co_schedule_t *s = co_schedule_get();
    if (!s || s->current) return -1;          // 不允许在协程内嵌套 run

    s->running = 1;
    while (s->nco > 0) {
        if (!s->ready_head) {
            int timeout = co_compute_timeout_ms(s);   // 最近到期时间，-1 表示永久阻塞
            co_poll_once(s, timeout);
            co_wake_expired(s);
        } else {
            co_wake_expired(s);
            if (s->nwait > 0 && ++s->spin >= 16) {    // 防止饿死 IO
                co_poll_once(s, 0);
                co_wake_expired(s);
                s->spin = 0;
            }
        }

        co_t *co;
        while ((co = co_ready_pop(s)) != NULL) {
            s->current = co;
            co->status = CO_STATUS_RUNNING;
            swapcontext(&s->main_ctx, &co->ctx);
            s->current = NULL;
            if (co->status == CO_STATUS_EXITED) {
                co_destroy(s, co);            // 释放栈和 co_t
            }
        }
    }
    s->running = 0;
    return 0;
}
```

几个设计点：

1. **epoll 超时按最近定时任务算**：没有定时任务时传 `-1` 阻塞等 IO；有定时任务时传“离最早到期还差多少毫秒”，向上取整。NtyCo 在这里有一个真实的 bug：

```c
// NtyCo core/nty_schedule.c（节选）
t.tv_sec = usecs / 1000000u;
if (t.tv_sec != 0) {
    t.tv_nsec = (usecs % 1000u) * 1000u;   // bug：应为 usecs % 1000000u
} else {
    t.tv_nsec = usecs * 1000u;
}
```

当超时超过 1 秒时，纳秒部分用 `usecs % 1000 * 1000` 计算，等价于把微秒的后三位当成毫秒——例如 1.5s 会变成 `tv_sec = 1, tv_nsec = 0`，实际只睡 1 秒。我们的 `co_compute_timeout_ms` 直接 `(d - now + 999) / 1000` 转成毫秒交给 `epoll_wait`，没有这个问题。

2. **ready 非空时也定期非阻塞 poll**：如果某个协程在循环里不断 `co_yield()`，`ready` 链表永远不空，调度器会一直跑就绪协程而不再进 `epoll_wait`，等在 IO 的协程就被饿死。NtyCo 的做法是“ready 非空直接跳过 epoll”，我们改成每跑 16 批就做一次 `epoll_wait(timeout=0)`，把就绪的 IO 事件收进来。正常情况下协程都在等 IO，几乎不会触发这个分支；只有 CPU 密集型协程频繁 yield 时才起作用。

3. **`timeout_ms = 0` 的 `co_poll`**：注册 wait 后同时把 `sleep_until` 设为当前时间。调度器先 `epoll_wait(0)` 探测一次，有事件就走 IO 唤醒，没事件才由 `co_wake_expired` 以超时返回 0，顺序不能反。

4. **eventfd 打断阻塞**：`eventfd` 也被注册在 epoll 里，`co_schedule_wakeup()` 往里面写一个 8 字节整数就能让阻塞中的 `epoll_wait` 立刻返回；`co_poll_once` 读到事件后 drain 掉。目前单线程调度器用不到跨线程唤醒，但保留这个口子，后面做跨线程投递或信号处理时不用改主循环。

5. **调度器每线程一个**：用 `pthread_key_t` 绑定线程，`co_schedule_create()` 第一次调用时创建并 `pthread_setspecific`。`test_basic` 里专门起了两个线程、各自创建调度器和两个休眠协程，验证两个调度器互不干扰。

## Hook 层：把同步调用变成协程让出

### 用 dlsym(RTLD_NEXT) 拦截系统调用

钩子的原理是定义与 libc 同名的强符号，链接时覆盖 libc 版本；真实函数用 `dlsym(RTLD_NEXT, "recv")` 拿，`RTLD_NEXT` 表示“当前对象之后的第一个定义”，也就是 libc 里的原版。编译需要 `_GNU_SOURCE`（暴露 `RTLD_NEXT` 和 `ucontext`）和 `-ldl`（glibc 2.34 起 libdl 已并入 libc，但保留 `-ldl` 兼容旧系统）。

![Hook 层流程](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261216175234179.png)

以 `recv` 为例：

```c
ssize_t recv(int sockfd, void *buf, size_t len, int flags) {
    CO_RESOLVE(real_recv, "recv");           // 懒加载 dlsym(RTLD_NEXT, "recv")
    co_t *co = co_current();
    if (!co || (flags & MSG_DONTWAIT)) {     // 不在协程里或调用方要求不等待
        return real_recv(sockfd, buf, len, flags);
    }
    for (;;) {
        ssize_t n = real_recv(sockfd, buf, len, flags);
        if (n >= 0) return n;
        if (errno == EAGAIN || errno == EWOULDBLOCK) {
            if (co_poll(sockfd, EPOLLIN, -1) < 0) return -1;
            continue;                        // 被唤醒后重试真实 recv
        }
        if (errno == EINTR) continue;
        return -1;
    }
}
```

`send` 是同样的结构，只是等 `EPOLLOUT`；`read` / `write` 对应普通 fd（管道、eventfd 等），等 `EPOLLIN` / `EPOLLOUT`；`accept` 在 `EAGAIN` 时等监听 fd 可读，拿到新 fd 后立刻设成非阻塞；`socket` 创建后也统一设 `O_NONBLOCK`，因为钩子的前提就是“真实系统调用永不阻塞”。

`connect` 要复杂一点，因为非阻塞 connect 通常返回 `EINPROGRESS`，连接结果要靠 `SO_ERROR` 取：

```c
int connect(int sockfd, const struct sockaddr *addr, socklen_t addrlen) {
    CO_RESOLVE(real_connect, "connect");
    if (!co_current()) return real_connect(sockfd, addr, addrlen);

    int ret = real_connect(sockfd, addr, addrlen);
    if (ret == 0) return 0;                       // 本地回环可能立即连上
    if (errno != EINPROGRESS) return -1;

    int ev = co_poll(sockfd, EPOLLOUT, -1);       // 等可写
    if (ev <= 0) { errno = (ev == 0 ? ETIMEDOUT : EIO); return -1; }

    int err = 0; socklen_t elen = sizeof(err);
    if (getsockopt(sockfd, SOL_SOCKET, SO_ERROR, &err, &elen) < 0) return -1;
    if (err != 0) { errno = err; return -1; }     // ECONNREFUSED 等在这里暴露
    return 0;
}
```

注意 `connect` 的返回值分支：本地回环连接可能直接返回 0，此时不能再去 `co_poll`；而 epoll 报可写时连接也可能已经失败，必须用 `SO_ERROR` 判断，不能只看 `EPOLLOUT`。

### 一个真实踩坑：_FORTIFY_SOURCE 让钩子失效

钩子写完后第一次跑 `echo_client 127.0.0.1 9000 200`，结果 200 个连接全部失败，耗时只有 17ms，客户端报 `recv fail n=-1 errno=11`（EAGAIN），而服务端日志显示连接确实建立、数据也收到了。诡异的是用 `strace` 跑同一个客户端却能成功。

排查过程：

1. 加日志发现客户端的 `recv` 钩子函数**根本没被调用**；
2. `nm -u examples/echo_client | grep chk` 看到未定义符号是 `__recv_chk@GLIBC_2.4`，不是 `recv`；
3. 原因清楚了：Ubuntu 的 gcc 在 `-O2` 下默认开启 `_FORTIFY_SOURCE=3`，glibc 的 `<sys/socket.h>` 会把带缓冲区大小检查的 `recv()` 内联重定向到 `__recv_chk()`，`read()` 重定向到 `__read_chk()`，于是调用直接绕过我们定义的 `recv` 钩子，走了 libc 的 `__recv_chk` → 非阻塞 socket 返回 `EAGAIN` → 客户端立刻失败。

`strace` 下为什么成功？因为 `strace` 让客户端变慢，服务端在客户端调用 `recv` 之前就把回显数据发回来了，非阻塞 `recv` 恰好读到了数据，掩盖了钩子失效的问题。

解决办法不是让用户改编译参数，而是在钩子层把这两个 `_chk` 符号也接管：

```c
extern void __chk_fail(void) __attribute__((__noreturn__));

ssize_t __recv_chk(int fd, void *buf, size_t len, size_t buflen, int flags) {
    if (len > buflen) __chk_fail();
    return recv(fd, buf, len, flags);      // 转发到我们的钩子
}

ssize_t __read_chk(int fd, void *buf, size_t nbytes, size_t buflen) {
    if (nbytes > buflen) __chk_fail();
    return read(fd, buf, nbytes);
}
```

钩子层源码里同时 `#undef _FORTIFY_SOURCE`，保证自己定义的 `recv` / `read` 不会被内联包装干扰。改完后 200 个连接全部通过。这个问题在任何“用同名符号覆盖 libc”的项目里都会遇到，值得单独记一笔。

### 回退与边界

- **不在协程里调用**：`co_current()` 返回 NULL 时，所有钩子直接调用真实系统调用，行为退化成普通非阻塞 IO；`co_sleep` 退化成 `nanosleep`，`co_poll` 退化成真实 `poll`。这样钩子层对程序里非协程部分（比如 `main` 里初始化监听 socket）是安全的。
- **`MSG_DONTWAIT` 透传**：`recv` / `send` 带 `MSG_DONTWAIT` 时不等待，直接返回真实调用结果，尊重调用方语义。
- **`EINTR` 重试**：真实调用被信号打断时继续循环，不把 `EINTR` 抛给业务。
- **SIGPIPE**：示例程序统一 `signal(SIGPIPE, SIG_IGN)`；否则向已关闭连接 `send` 会触发 `SIGPIPE` 直接杀掉进程。

## 多核与多进程：调度器怎么扩展

一个调度器绑定一个线程，意味着单调度器只能用一个核。要利用多核，有两条路：

| 方案 | 做法 | 优点 | 缺点 |
| --- | --- | --- | --- |
| 多进程 | 每个进程一个调度器，各自监听同一端口（`SO_REUSEPORT`）或由父进程分发 | 进程间无共享状态，调度器完全无锁 | 跨进程共享数据要 IPC；连接不能随便迁移 |
| 多线程 | 每线程一个调度器，线程间投递任务或做 work stealing | 共享内存方便，任务可迁移 | 调度器本身每线程独立，但跨调度器唤醒/投递要加锁或原子队列 |

NtyCo 的 `nty_schedule_run` 主循环里没有任何锁，靠的就是“每线程一个调度器”的线程本地设计；我们的实现同理，`pthread_key_t` 把调度器隔离开，单线程内所有容器操作都不需要加锁。课程里“100 个端口 + 3 台客户端虚拟机 + 100 万连接”的测试，服务端用的就是多进程/多调度器分摊连接，单进程单调度器是撑不到 100 万的。

在我们的单机测试里（4 核 8GB），单线程单端口能稳定跑 1 万并发连接；冲到 2 万时虽然最终全部成功，但耗时 21.7 秒，原因是瞬时 SYN 太多把半连接队列打满、触发 SYN 重传退避（`tcp_max_syn_backlog=512`、`listen(4096)`），这和协程库本身无关——上一篇《服务器百万并发》里详细分析过这个现象，解决办法是扩队列或把连接分散到多个监听端口。

## 实测：切换开销、创建速度与并发能力

测试环境：Ubuntu 24.04，4 核 8GB，内核 6.8.0-136，gcc 13.3.0 `-O2`。测试程序都在 `custom-Coroutine/tests/` 下。

![实测数据](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261216175240942.png)

### 切换开销

`bench_switch` 创建 ncoro 个协程，每个 `co_yield()` 若干次，统计“一次 yield 到再次被调度”的平均耗时（包含协程 `swapcontext` 回调度器 + 调度器 `swapcontext` 到下一个协程 + 出入 ready 队列）：

| 测试 | 协程数 | 每协程 yield | 总 yield | 耗时 | 每次切换 |
| --- | --- | --- | --- | --- | --- |
| `bench_switch` | 2 | 1,000,000 | 2,000,000 | 4460.6 ms | 2230 ns |
| `bench_switch` | 100 | 100,000 | 10,000,000 | 22362.2 ms | 2236 ns |
| `bench_switch` | 1000 | 10,000 | 10,000,000 | 23817.8 ms | 2382 ns |
| `bench_rawctx` | 2（裸上下文） | — | 2,000,000 次 `swapcontext` | 4398.5 ms | 1093 ns / 次 |

`bench_rawctx` 直接用两个 `ucontext_t` 来回 `swapcontext`，不经过调度器，单次约 **1.1μs**；我们的 `co_yield` 一轮要做两次 `swapcontext`（协程→调度器、调度器→下一个协程），所以约 **2.2μs**，几乎正好是两倍——说明调度器本身的链表和状态操作开销可以忽略，瓶颈全在 `swapcontext`。

为了对比，把 NtyCo 也编出来跑了同样口径的测试（NtyCo 的 `nty_coroutine_sleep(0)` 等价于“入 ready 队尾 + yield”）：

| 实现 | 协程数 = 2 | 协程数 = 100 | 协程数 = 1000 |
| --- | --- | --- | --- |
| custom-Coroutine（ucontext，独立栈） | 2230 ns | 2236 ns | 2382 ns |
| NtyCo ucontext 路径（共享栈 + 栈拷贝） | 3793 ns | 2573 ns | — |
| NtyCo 汇编 `_switch`（重新编译关闭 `_USE_UCONTEXT`） | 1578 ns | 350 ns | 355 ns |

几个结论：

1. **我们的 ucontext 实现比 NtyCo 的 ucontext 路径快**（2236ns vs 2573ns，协程数 = 100）：NtyCo 的 ucontext 路径每次 yield/resume 都要在共享栈和 `co->stack` 之间做栈帧 `memcpy`，调用链越深越慢；我们每协程独立栈，`swapcontext` 直接切，没有这笔开销。
2. **NtyCo 汇编路径快 6 倍多**（350ns vs 2236ns），但注意 NtyCo 汇编版 2 协程时反而要 1578ns：它的 `nty_schedule_run` 每轮就绪队列跑完 `last_co_ready` 后会调用 `nty_schedule_epoll`，ready 非空时内部 `epoll_wait(timeout=0)` + `gettimeofday` 的开销被 2 个协程摊薄不了；100 个协程时 100 次 yield 摊一次 epoll 开销，就降到 350ns 了。我们的主循环在 ready 非空时只在“有 IO 等待者且连续 16 批”时才非阻塞 poll，所以 2 协程和 1000 协程的切换耗时基本一致。
3. **ucontext 为什么慢**：glibc 的 `swapcontext` 为了保存/恢复信号掩码会执行 `rt_sigprocmask` 系统调用，一次切换就有一次陷入内核；汇编 `_switch` 只做寄存器 `mov` 和 `ret`，没有系统调用。所以 ucontext 适合做原型和教学，要把切换做到几百纳秒必须换汇编（或者用不保存信号掩码的上下文切换实现）。

换算成吞吐：2.2μs 一次切换意味着单核每秒约 45 万次协程切换；350ns 意味着约 280 万次。但真实服务器里协程大多挂在 epoll 上等网络，切换频率远低于基准测试，ucontext 的 2.2μs 对 1 万连接的回显服务器完全够用。

### 创建速度与内存

`bench_create` 创建 n 个空协程并全部运行一遍，记录耗时与峰值 RSS：

| 协程数 | 栈大小 | 创建耗时 | 平均每协程 | 运行耗时 | 峰值 RSS |
| --- | --- | --- | --- | --- | --- |
| 100,000 | 64 KB | 594.0 ms | 5.94 μs | 347.1 ms | 498 MB |
| 100,000 | 16 KB | 532.5 ms | 5.33 μs | 345.5 ms | 498 MB |
| 200,000 | 16 KB | 1075.6 ms | 5.38 μs | 694.4 ms | 996 MB |

几个有意思的点：

- **10 万协程创建约 0.53~0.59 秒**，每个约 5.3~5.9μs，主要花在 `malloc` 栈 + `getcontext` + `makecontext` 上；
- **64KB 栈和 16KB 栈的 RSS 几乎一样**（约 498MB，折合每协程约 5KB）：栈是 `malloc` 出来的，但只有栈顶几页被 `makecontext` 和入口函数真正触碰，其余页按需缺页，所以虚拟地址空间差 4 倍（6.4GB vs 1.6GB），物理内存差不多；
- 20 万协程时 RSS 约 1GB，呈线性增长；单机 8GB 内存跑 50 万协程在内存上可行，但受限于单调度器的切换吞吐和文件描述符上限。

### 并发回显压测

`echo_server` 是钩子版单线程协程服务器：acceptor 协程 `accept` 后为每个连接 `co_create` 一个 client 协程，client 协程用普通 `recv`/`send` 回显；`echo_client` 一次创建 N 个协程并发建连、发一条 `hello coroutine #i`、校验回显、关闭。

| 场景 | 结果 | 耗时 | 备注 |
| --- | --- | --- | --- |
| 200 连接回显 | 200/200 通过 | 17.3 ms | 首次验证钩子修复后 |
| 2,000 连接回显 | 2000/2000 通过 | 176.9 ms | — |
| 2,000 连接，每连接 hold 1s | 2000/2000 通过 | 1174.0 ms | 1s 休眠 + 0.17s 建连 |
| 10,000 连接回显 | 10000/10000 通过 | 934.9 ms | 服务端峰值 RSS 约 96 MB，单线程 |
| 10,000 连接，每连接 hold 2s | 10000/10000 通过 | 3426.2 ms | 2s 休眠 + 1.4s 建连 |
| 20,000 连接，每连接 hold 2s | 20000/20000 通过 | 21738.1 ms | SYN 队列溢出触发重传，非协程问题 |

1 万并发连接时服务端只占约 96MB 内存、一个线程，每个连接对应一个协程、一个 fd、一个 `co_t` 和一块栈（活跃页约 5KB）。这验证了“1 连接 = 1 协程”的模型：代码是同步写法，资源占用和事件驱动模型相当。

功能测试 `tests/test_basic` 覆盖了 8 个用例，全部通过：

```text
test_resume_yield: ok
test_scheduler_round_robin: ok
test_sleep_order: ok (elapsed 301 ms, order=1 2 0 )
test_nested_yield: ok
test_many_coroutines: ok (counter=100000)
test_poll_timeout: ok (ret=0 elapsed=60 ms)
test_poll_wakeup: ok (ret=1 elapsed=30 ms)
test_multi_scheduler: ok
RESULT: ALL PASSED
```

## 读 NtyCo 源码时记下的坑

参考 NtyCo 时顺手记了几个它在教学代码里的小问题，我们的实现都规避了：

| 位置 | NtyCo 写法 | 问题 | 我们的处理 |
| --- | --- | --- | --- |
| `nty_schedule_create` | 函数末尾没有 `return` 语句 | 调用方检查返回值拿到的是未定义值（寄存器残留） | 显式返回 0 或 -1 |
| `nty_schedule.c` epoll 超时 | `tv_nsec = (usecs % 1000u) * 1000u` | 超时 ≥1s 时纳秒部分算错，1.5s 变成 1s | 微秒向上取整到毫秒传 `epoll_wait` |
| `nty_schedule_search_wait` | 没找到时也执行 `co->status = 0` | 空指针解引用；且把状态位清 0，会抹掉 DETACH/EXITED 等标记 | `wait_table[fd]` 判空后直接返回，只改指定字段 |
| `nty_poll_inner` | 返回 `nfds`，不填 `revents` | 调用方不知道哪些 fd 就绪，只能再 `poll(..., 0)` 探测 | 返回真实 epoll 事件掩码，0 表示超时 |
| `nty_close` | 唤醒逻辑被 `#if 0` 注释，等于空实现 | 关闭 fd 时等待者可能永久挂起 | `close` 钩子 `co_wake_fd(..., EPOLLERR\|EPOLLHUP)` |
| `nty_coroutine_yield` | 只切换，不重新入 ready 队列 | 直接调用 yield 的协程不会再次被调度，必须配合 `sleep(0)`/`renice` | `co_yield` 自己入 ready 队尾，语义完整 |
| `nty_coroutine_renice` | 用 `ops < 5` 计数决定是否让出 | 让出时机依赖钩子调用次数，不直观 | 不引入隐式 renice，协程只在显式 yield/sleep/poll 时切换 |

这些不影响 NtyCo 作为教学参考的价值——它的调度器分层、钩子设计、per-thread 调度器都很值得学习；但自己实现时把这些细节修掉，代码会更可靠。

## 已知限制与改进方向

1. **单 fd 单等待者**：`wait_table[fd]` 只能存一个协程，多协程等同一 fd 会返回 `EBUSY`；需要时改成等待队列。
2. **没有栈保护页**：栈是 `malloc` 的，溢出会踩坏相邻堆内存而不一定立刻崩溃；可以用 `mmap` + `PROT_NONE` 保护页，但 10 万协程会撞到 `max_map_count`，需要权衡。
3. **ucontext 切换开销**：2.2μs/轮 比汇编慢 6 倍，追求极致性能可以把 `swapcontext` 替换成 x86-64 汇编 `_switch`（接口不变，只换底层）。
4. **单线程调度器**：一个调度器只能用一个核，要利用多核需要多进程 + `SO_REUSEPORT`，或多线程调度器加任务队列/work stealing。
5. **钩子依赖动态链接**：`dlsym(RTLD_NEXT)` 在静态链接下不可用；另外只拦截了 `recv/send/read/write/accept/connect/socket/close`，`recvfrom/sendto/sendmsg` 等需要时再补。
6. **没有实现 detach / join**：协程函数返回即自动释放，调用方不能在退出后访问句柄；需要“等待子协程结束”可以用管道或条件变量式的 `co_poll` 自己封装。

## 小结

| 主题 | 结论 |
| --- | --- |
| 三容器 | ready 双向链表 FIFO、sleep 最小堆按绝对到期时间、wait 数组按 fd 索引，配合 epoll（LT）+ eventfd |
| 状态机 | READY/RUNNING/WAIT/SLEEP/EXITED；带超时的 WAIT 同时挂 wait 表和 sleep 堆，谁先到谁摘除另一边 |
| 主循环 | 先处理到期定时、再按最近到期时间 `epoll_wait`；ready 非空时每 16 批非阻塞 poll 防止饿死 IO；全部退出后返回 |
| 钩子 | `dlsym(RTLD_NEXT)` 取真实调用；`EAGAIN` → `co_poll` → 重试；`connect` 等 `EPOLLOUT` 后查 `SO_ERROR`；非协程上下文直接回退真实调用 |
| fortify 坑 | Ubuntu gcc 默认 `_FORTIFY_SOURCE` 把 `recv/read` 重定向到 `__recv_chk/__read_chk`，必须一并接管 |
| 性能 | ucontext 一轮切换约 2.2μs（裸 `swapcontext` 约 1.1μs），NtyCo ucontext 约 2.6μs，NtyCo 汇编约 0.35μs；10 万协程创建约 0.53~0.59s、峰值 RSS 约 500MB |
| 并发 | 单线程单端口 1 万并发连接 0.93s 全部回显，服务端 RSS 约 96MB；2 万突发连接受 SYN 队列限制 |
| 扩展 | 每线程一个调度器无锁隔离；多核走多进程 `SO_REUSEPORT` 或多线程调度器 + 任务队列 |

到这里，从百万并发的三道墙、POSIX API 与 TCP 状态机，到协程原理和调度器实现，这条“网络编程”主线就串起来了：**epoll 解决“谁就绪”，Reactor 解决“谁来处理”，协程解决“怎么写得像同步一样”**。协程库的完整代码、示例和测试都在下面的仓库里，`make` 之后即可运行 `examples/echo_server` 和 `tests/bench_switch` 复现本文数据。

---

代码地址：<https://github.com/foolwei-code/netWorking-Tutorial/tree/main/custom-Coroutine>
