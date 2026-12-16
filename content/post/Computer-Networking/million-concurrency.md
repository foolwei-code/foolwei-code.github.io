+++
date = '2026-12-16T16:55:00+08:00'
draft = false
title = '服务器百万并发：fd、五元组、内核内存与分块连接表'
summary = '单线程 epoll 服务器能扛多少连接，不取决于代码多漂亮，而取决于三道墙：fd 上限、五元组组合数、内核 TCP 内存。把固定数组换成按 fd 分块动态分配的连接表，把监听端口扩到 20 个，把 ulimit、ip_local_port_range、tcp_mem 逐项拆开；实测 6 万连接 2.1 秒建完，每 1000 连接约 30ms，也看清了单端口 3.5 万连接为什么卡了 98 秒'
weight = 12
+++

## 先分清三个指标：并发连接数、QPS、带宽

“百万并发”这四个字经常被混着用，先把三个指标分开：

| 指标 | 含义 | 怎么测 | 受什么限制 |
| --- | --- | --- | --- |
| 并发连接数 | 服务器同时保持的 `ESTABLISHED` 连接数 | 自己写客户端模拟器不断 `connect` 并保持 | fd、五元组、内存、内核参数 |
| QPS | 每秒处理完的请求数 | `wrk`、`ab` | 业务逻辑、线程模型、CPU |
| 带宽 | 每秒真正搬了多少字节 | `iperf3`（默认 TCP，`-u` 才走 UDP） | 网卡、交换机、物理链路 |

微信、IM 这类应用拼的是**并发连接数**：每个在线用户一条长连接，平时不发消息，但连接必须一直挂着。100 万并发指的是“同时有 100 万个客户端连着”，不是“每秒 100 万次请求”。

课程的实验环境是 4 台虚拟机：1 台 8 核 8G 当服务端，3 台 4 核 4G 当客户端，因为单台客户端根本凑不出 100 万个可用的五元组。本文的代码和实测在一台 4 核 8G 的 Ubuntu 24.04（内核 6.8）上完成——单机既当服务端又当客户端，测不到 100 万，但足够把三道墙挨个撞一遍。

![百万并发的三道墙](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261216165956223.png)

## 第一版为什么 1024 就崩：固定数组的三个问题

最开始的 Reactor 服务器是这么存连接的：

```c
#define BUFFER_SIZE 1024
struct conn_item {
    int fd;
    char rbuf[BUFFER_SIZE];
    int rlen;
    char wbuf[BUFFER_SIZE];
    int wlen;
};
struct conn_item connlist[1024];
```

数组下标直接用 `fd`。服务端自己占掉 fd 0、1、2，epoll 和监听 fd 再占几个，第 1020 个客户端连接拿到 `fd = 1024`，`connlist[1024]` 就越界写穿了——于是连接一多就 `Segmentation fault (core dumped)`。把它改成 4096，能撑到 4000 个连接，再往上接着崩。

那干脆改成 `connlist[1048576]`？这里有两个坑。

**坑一：每个连接项比想象中重。** `rbuf` + `wbuf` 各 1KB，加上字段对齐，一项约 2.07KB，1048576 项就是 **2.15GB** 的静态数组。课程笔记里写“GCC 高版本对超过 2GB 的数组会编译报错”，实际限制来自 small code model 的静态数据寻址范围（链接时报 `relocation truncated to fit`），不是 C 标准；我在 Ubuntu 24.04 + gcc 13 上实测，2.15GB 的 BSS 数组能链接也能跑：

```text
$ size ./bigarr
   text    data         bss         dec     hex filename
   1435     600  2151677984  2151680019 80400813 ./bigarr
```

能链接不代表没问题：BSS 页按需触碰，没连上的连接不占物理内存，但**地址空间是实实在在预留的**，而且“最大 fd”被写死。把缓冲区从 1024 降到 512，每项约 1KB、总大小约 1GB，确实能绕过链接器的 2GB 线——注意改的是**每个连接的缓冲区大小**，不是数组元素个数（笔记里“把数组大小从 1024 改为 512，512×512≈1GB”说的其实是这件事）。

**坑二：固定数组无法随连接数增长。** 生产里连接数从几百涨到几十万，数组要么开小了越界，要么开大了白占内存。

### 分块动态连接表：`fd >> 10` 与 `fd & 1023`

既然下标是 fd，那就按 fd 分块：每块 1024 项，**块号 = `fd >> 10`，块内偏移 = `fd & 1023`**，用到哪块分配哪块。

```c
#define BLOCK_SHIFT 10
#define BLOCK_SIZE  (1 << BLOCK_SHIFT)   /* 1024 */
#define BLOCK_MASK  (BLOCK_SIZE - 1)

typedef struct conn_item {
    int  fd, type, events, peer_closed;
    int  rlen, wlen, wpos;
    char rbuf[1024];
    char wbuf[1024];
} conn_item_t;

typedef struct conn_block {
    conn_item_t items[BLOCK_SIZE];
} conn_block_t;

static conn_block_t **g_blocks;   /* 块指针数组，按需扩容 */

static conn_item_t *conn_get_or_alloc(int fd)
{
    int bi = fd >> BLOCK_SHIFT;
    if (bi >= g_block_cap) { /* realloc 扩容指针数组，新槽清零 */ }
    if (!g_blocks[bi]) g_blocks[bi] = block_alloc();  /* calloc 一整块 */
    return &g_blocks[bi]->items[fd & BLOCK_MASK];
}
```

![连接表按 fd 分块](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261216170004097.png)

这个设计有三个好处：

- **按需占用**：每块 1024 × 2072 字节 ≈ 2.1MB。实测 2 万连接服务端 RSS 43MB（20 块），6 万连接 124MB（59 块），100 万连接约 977 块 ≈ 2.07GB，和理论值对得上。
- **地址稳定**：块一旦分配就不再搬动，`conn_item_t *` 可以直接放进 `epoll_data.ptr`，事件来了不用再查表。
- **O(1) 定位**：两次位运算就找到连接项，没有哈希冲突，也没有链表遍历。

完整实现见 [`Million-Concurrency/echo_server.c`](https://github.com/foolwei-code/netWorking-Tutorial/blob/main/netWorking-Programming/Million-Concurrency/echo_server.c)。

## 第二道墙：fd 上限

每个 TCP 连接在进程里占 1 个 fd，监听 socket、epoll 实例、eventfd、日志文件也都要 fd。进程能打开多少 fd 由 `RLIMIT_NOFILE` 决定：

```text
$ ulimit -Sn        # 软限制：当前生效值
1024
$ ulimit -Hn        # 硬限制：非 root 只能抬到硬限制
1048576
```

软限制 1024 意味着第 1021 个客户端连接就会让 `accept4` 返回 `EMFILE`（`Too many open files`），新连接根本进不来——注意它和“连接表越界”是两回事：一个是内核不给你 fd，一个是应用层数组下标越界。

改法分三层：

1. **临时**：`ulimit -n 1048576`，只对当前 shell 及其子进程生效。
2. **永久**：`/etc/security/limits.conf` 写 `* soft nofile 1048576` / `* hard nofile 1048576`，或给 systemd 服务加 `LimitNOFILE=1048576`。
3. **程序里兜底**：启动时 `getrlimit(RLIMIT_NOFILE)`，把 `rlim_cur` 抬到 `rlim_max`。`echo_server.c` 的 `raise_nofile()` 做的就是这件事，启动日志会打印：

```text
nofile: soft=1024 hard=1048576
nofile: raised soft limit to 1048576
```

系统级还有 `fs.file-max`（所有进程打开的 fd 总数上限）。课程笔记里写的是 `fs.file-max = 1048576`，但现代内核（比如这台 6.8）默认给的是一个极大的值，实际先撞到的往往是进程级 `ulimit -n`。

**客户端也要改。** 每个 `connect` 同样消耗客户端一个 fd，压测机 `ulimit -n` 还是 1024 的话，连到 1000 条就 `Too many open files` 了。

## 第三道墙：五元组与端口

一条 TCP 连接由五元组唯一标识：**源 IP、源端口、目的 IP、目的端口、协议（TCP）**。服务端监听 `0.0.0.0:2048` 时，目的 IP 和目的端口固定，能变化的只有客户端的源 IP 和源端口。

### 客户端源端口：默认只有 2.8 万个

源端口是 16 位，理论上 0–65535，但 Linux 只会从 `ip_local_port_range` 里挑：

```text
$ cat /proc/sys/net/ipv4/ip_local_port_range
32768   60999
```

`60999 - 32768 + 1 = 28232`，所以单台客户端对**同一个目的 IP:端口**最多建立约 2.8 万条连接，第 28233 次 `connect` 会直接返回 `EADDRNOTAVAIL`（`Cannot assign requested address`）。

我拿 `echo_client` 单端口连了 35000 次，结果和算术完全一致：

```text
connect done: connected=28231 failed=6769 inflight=0 elapsed=98523 ms (3489.90 ms / 1000)
```

只成了 28231 条（有 1 个端口被系统占用），其余 6769 次全部失败。更值得注意的是**耗时 98 秒**——服务端日志显示每 1000 个连接要 3.7~4 秒，而不是 20 端口时的 30ms：

```text
connections: 27000, sockfd: 27004, elapsed: 45497 ms (+3992 ms / 1000)
connections: 28000, sockfd: 28004, elapsed: 49534 ms (+4037 ms / 1000)
```

原因是**突发连接把队列打满、触发重传**：这台机器 `tcp_max_syn_backlog = 512`、`somaxconn = 4096`，单端口瞬间涌入 3.5 万个连接，握手队列和 accept 队列都消化不了，内核只能丢弃、重传。压测后 `nstat` 的计数能对上：

```text
$ nstat -az TcpExtTCPSynRetrans TcpExtTCPTimeouts TcpExtSyncookiesSent
TcpExtTCPTimeouts               179020
TcpExtTCPSynRetrans              66953
TcpExtSyncookiesSent                 0
```

重传了 6.7 万次 SYN / SYN+ACK，而 `SyncookiesSent = 0` 说明 SYN Cookie 并没有被触发（这台机器 `tcp_syncookies = 1`，但队列计数没走到那一步；典型的情况是 accept 队列满后第三次握手的 ACK 被丢弃、服务端重传 SYN+ACK）。这就是为什么“每 1000 个连接耗时”在课程里是 1800~2000ms：单端口 + 突发连接，时间全花在重传和退避上。

### 怎么把五元组扩到 100 万

三条路，从易到难：

1. **扩大源端口范围**：`net.ipv4.ip_local_port_range = 1024 65535`，可用端口从 2.8 万变成约 6.4 万（0–1023 是特权端口，实际可用 64511 个）。这一步只缓解，单机单目的端口还是到不了 100 万。
2. **增加客户端 IP**：3 台客户端 → 6.4 万 × 3 ≈ 19 万。课程用 3 台 4 核 4G 的客户端，加上多端口，才凑够 100 万。
3. **服务端监听多个端口**：每个“目的端口”都独立贡献 6.4 万个五元组。监听 10 个端口（2048–2057）≈ 64 万；监听 20 个端口（2048–2067）≈ 128 万。注意 2048–2057 是 10 个端口，2048–2067 才是 20 个，课程笔记里这两处数字前后不一致。

![五元组与端口扩展](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261216170000461.png)

服务端侧的开销只是多几个监听 socket：`echo_server.c` 用一个循环创建 `port_base .. port_base+port_count-1`，每个都设为非阻塞、`SO_REUSEADDR`、`listen(fd, 4096)`，然后注册进同一个 epoll。客户端的 `connect` 按 `i % port_count` 轮询分配到不同端口，避免全挤在一个半连接队列上。

至于 fd 本身——它是 `int`，上限 21 亿多，根本不是瓶颈。**先耗尽的一定是五元组组合数，不是 fd 编号。**

## 第四道墙：内核内存与 `tcp_mem`

连接表是应用层内存，每个连接还有一份内核内存：`struct sock`、`struct tcp_sock`、收发队列里的 `sk_buff`、`tcp_rmem` / `tcp_wmem` 里的缓冲区……课程里的经验值是**每个连接约 10KB 内核内存**，30 万连接约 3GB。

笔记里写“每个 TCP 连接占用约 1k 内存，30 万连接需约 300M（实际达 3.0–3.2G）”，前后差了 10 倍：1KB 只是应用层一个 `conn_item` 的量级，内核那份要按 ~10KB 估。我这次 6 万连接（服务端 + 客户端在同一台机器，共约 12 万个 socket）时，整机内存从空闲时的约 1.07GB 涨到 1.67GB，折合约 5KB/socket；连接再大、收发缓冲区用起来之后会继续涨。

### `tcp_mem` 的三个数：页，不是字节

```text
$ cat /proc/sys/net/ipv4/tcp_mem
93075   124100  186150
```

这三个值分别是 **low / pressure / high**，单位是**页（4KB）**，不是字节：

- 低于 low：正常分配；
- 超过 pressure：内核开始回收 TCP 内存（剪枝、收缩缓冲区）；
- 超过 high：丢包、拒绝新连接。

课程里把 `tcp_mem` 设成 `262144 524288 786432`，换算过来正好是 **1GB / 2GB / 3GB**。笔记里那段“1G 以下不操作、1G–2G 优化处理、2G–3G 回收闲置资源、超过 3G 强制终止”，说的其实就是这三个水位，不是通用内存管理机制。

![tcp_mem 三档水位](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261216170007662.png)

和它容易混的是 `tcp_wmem` / `tcp_rmem`，这两个单位才是**字节**：

```text
$ cat /proc/sys/net/ipv4/tcp_wmem
4096    16384   4194304
$ cat /proc/sys/net/ipv4/tcp_rmem
4096    131072  6291456
```

依次是 min / default / max。把 `wmem` / `rmem` 调小能省内存，代价是吞吐下降——课程里把两者减半后，文件拷贝速度明显变慢。

所以一台 8G 内存的机器要扛 100 万连接，账大概是：应用层连接表 ~2GB + 内核 ~3GB + 系统本身，余量并不宽裕；课程实测 70 万连接稳定，90 万时服务端崩溃，32G 内存的机器才能比较从容地摸到 90 万以上。笔记里把内存停滞归因于“32 位系统 4G 寻址限制”是不对的——实验机是 64 位，真正的原因是 `tcp_mem` / 物理内存不足触发了协议栈回收，以及内存紧张时进程被 OOM killer 杀掉。

## 实现：单线程 epoll(ET) + 多端口 + 分块连接表

完整代码在仓库 [`Million-Concurrency/`](https://github.com/foolwei-code/netWorking-Tutorial/tree/main/netWorking-Programming/Million-Concurrency) 目录：

- [`echo_server.c`](https://github.com/foolwei-code/netWorking-Tutorial/blob/main/netWorking-Programming/Million-Concurrency/echo_server.c)：单线程 epoll ET 回显服务器，默认监听 2048–2067 共 20 个端口；
- [`echo_client.c`](https://github.com/foolwei-code/netWorking-Tutorial/blob/main/netWorking-Programming/Million-Concurrency/echo_client.c)：非阻塞 connect 压测客户端，支持 `--verify` 回显校验、连接保持、RST 清理；
- `CMakeLists.txt`：两个可执行文件，`gcc -Wall -Wextra -Werror -O2` 零警告。

关键片段一：**多端口监听 + ET accept 循环 + 每 1000 连接打点**。

```c
static void accept_cb(int epfd, conn_item_t *listen_it)
{
    for (;;) {
        int cfd = accept4(listen_it->fd, NULL, NULL, SOCK_NONBLOCK | SOCK_CLOEXEC);
        if (cfd < 0) {
            if (errno == EINTR) continue;
            if (errno == EAGAIN || errno == EWOULDBLOCK) break;  /* ET：必须取空 */
            if (errno == EMFILE || errno == ENFILE)
                fprintf(stderr, "accept4: %s\n", strerror(errno));
            break;
        }
        conn_item_t *it = conn_get_or_alloc(cfd);   /* fd >> 10, fd & 1023 */
        it->fd = cfd; it->type = CONN_CLIENT; it->events = 0;
        struct epoll_event ev = { .events = EPOLLIN | EPOLLET | EPOLLRDHUP, .data.ptr = it };
        epoll_ctl(epfd, EPOLL_CTL_ADD, cfd, &ev);

        g_connections++;
        if (g_connections % 1000 == 0) {
            double ms = elapsed_ms();
            printf("connections: %ld, sockfd: %d, elapsed: %.0f ms (+%.0f ms / 1000)\n",
                   g_connections, cfd, ms, ms - g_last_report_ms);
            g_last_report_ms = ms;
        }
    }
}
```

监听 fd 也用 `EPOLLET`，所以 accept 必须循环到 `EAGAIN`；每个连接项直接作为 `data.ptr`，省掉一次按 fd 查表。日志每 1000 个连接才打印一次——百万连接如果每条都 `printf`，光格式化就能把单线程拖死。

关键片段二：**ET 读回调：循环 `recv` 到 `EAGAIN`，写不出去就挂 `EPOLLOUT` 做背压**。

```c
static int conn_read(int epfd, conn_item_t *it)
{
    for (;;) {
        int stop = 0;
        for (;;) {
            if (it->wlen == WBUF_SIZE) break;          /* wbuf 满，先去写 */
            size_t want = WBUF_SIZE - it->wlen;
            if (want > RBUF_SIZE) want = RBUF_SIZE;
            ssize_t n = recv(it->fd, it->rbuf, want, 0);
            if (n > 0) {
                memcpy(it->wbuf + it->wlen, it->rbuf, (size_t)n);
                it->wlen += (int)n;
                continue;
            }
            if (n == 0) { it->peer_closed = 1; stop = 1; break; }  /* 对端 FIN */
            if (errno == EINTR) continue;
            if (errno == EAGAIN || errno == EWOULDBLOCK) { stop = 1; break; }
            return -1;
        }
        int rc = conn_flush(epfd, it);
        if (rc < 0) return -1;
        if (rc == 1) return 1;       /* 对端已关且回显发完，调用方 close */
        if (stop) return 0;
        if (it->wlen != 0) return 0; /* wbuf 没排空，等 EPOLLOUT */
        /* wbuf 满了但一轮排空：继续读，ET 不会再提醒 */
    }
}
```

这里最容易写错的是最后那行注释：ET 模式下如果因为 `wbuf` 满提前跳出读循环、随后又把 `wbuf` 排空了，内核不会因为“还有数据没读”再通知一次，所以必须自己回到读循环继续读。`conn_flush` 在还有剩余时把事件改成 `EPOLLOUT | EPOLLET | EPOLLRDHUP`（暂停监听 `EPOLLIN`），排空后再改回 `EPOLLIN | EPOLLET | EPOLLRDHUP`；`epoll_ctl(MOD)` 会重新武装 ET，数据还在内核里就能再次触发。

## 实测：单机 6 万连接

启动服务端和客户端（20 个端口，2048–2067）：

```bash
gcc -O2 -Wall -Wextra -Werror -o echo_server echo_server.c
gcc -O2 -Wall -Wextra -Werror -o echo_client echo_client.c
./echo_server 2048 20
./echo_client 2048 20 60000 3          # 6 万连接，保持 3 秒
./echo_client 2048 2 200 1 --verify    # 200 连接，校验回显
```

实测数据（同一台 4 核 8G 机器，客户端与服务端同机）：

| 场景 | 端口数 | 建立耗时 | 每 1000 连接 | 服务端 RSS | 结果 |
| --- | --- | --- | --- | --- | --- |
| 200 连接 + 回显校验 | 2 | 6 ms | 31 ms | — | 200/200 回显一致 |
| 20,000 连接 | 20 | 708 ms | 35 ms | 43 MB | 全部 `ESTABLISHED` |
| 60,000 连接 | 20 | 2108 ms | 35 ms | 124 MB | 全部 `ESTABLISHED` |
| 35,000 次尝试 | 1 | 98.5 s | — | — | 28,231 成功，6,769 个 `EADDRNOTAVAIL`，SYN 重传 66,953 次 |

服务端日志（20 端口，6 万连接）的节奏非常稳：

```text
connections: 1000, sockfd: 1023, elapsed: 332 ms (+332 ms / 1000)
connections: 2000, sockfd: 2023, elapsed: 368 ms (+36 ms / 1000)
...
connections: 60000, sockfd: 60023, elapsed: 2169 ms (+30 ms / 1000)
```

两个细节值得注意：

- **`sockfd` 是严格递增的**：`1023, 2023, ..., 60023`。说明连接期间没有 fd 被回收复用，连接表按 fd 定位是安全的；如果中途有连接关闭，fd 号会被内核立刻复用，新的 `conn_item` 会覆盖旧槽位——单线程里这没问题，多线程就要保证“一个 fd 同时只属于一个线程”。
- **服务端比客户端多花了约 60ms**：客户端的 `connect` 返回成功时连接还在服务端的 accept 队列里，服务端的 2169ms 才代表 6 万个连接全部被 `accept` 并注册进 epoll。

为什么本机测不到 100 万？这台机器 8G 内存，同机既当服务端又当客户端，每连接双份 socket 内存；`ip_local_port_range` 还是默认值；`tcp_max_syn_backlog` 只有 512。**瓶颈在参数和硬件，不在代码**——课程里 3 台客户端 + 多端口 + 调大 `tcp_mem` 才跑到 90 万。

## 连接雪崩与生产里的坑

**连接雪崩**：课程里客户端进程被系统 kill 掉时，它身上挂着的 28.6 万条连接会同时断开，服务端的单线程 Reactor 瞬间要处理几十万个 `close` / `EPOLLHUP` 回调，事件循环被 close 淹没，正常连接的读写也被拖住。根因是单线程把所有事件串行化了：`close` 路径本身不慢，但 28 万次加起来就很可观。缓解办法是把连接打散到多个 Reactor / 多个进程（`SO_REUSEPORT`），以及让客户端优雅退出、分批关闭。

其余踩坑清单：

1. **`ulimit -n` 只改服务端不够**，压测客户端也要改，否则客户端先 `EMFILE`。
2. **`accept4` 返回 `EMFILE` 时别死循环重试**：fd 耗尽时监听 socket 仍然可读，ET 下不断重试会空转。常见套路是预留一个 `spare_fd`，遇到 `EMFILE` 先 `close(spare_fd)`、`accept` 一个连接再立刻 `close`，给自己争取打日志和恢复的时间。
3. **`tcp_mem` 三个数单位是页**，写字节数会大 4096 倍；`tcp_wmem` / `tcp_rmem` 单位才是字节。
4. **单端口突发连接会被 SYN 队列教做人**：`tcp_max_syn_backlog` 默认 512，突发几万连接时先扩队列或分散到多端口，否则全耗在 SYN 重传上。
5. **压测清理用 `SO_LINGER {1, 0}` 直接 RST**，避免客户端堆 6 万个 `TIME_WAIT` 把端口占满；但生产连接不要这么关，RST 可能丢数据。
6. **日志要限频**：每 1000 个连接一条足够看斜率；百万连接每条 `printf` 是不可接受的。
7. **单线程只能用一个核**：课程 `top` 里只有 1 个核在跑（约 11.5% 的整机 CPU），其余 3 个核闲着；要到 100 万并继续提升吞吐，得靠多 Reactor / 多进程。
8. **监控看这几条**：`ss -s` 看总数，`ss -tan state established | wc -l` 看已建立，`/proc/net/sockstat` 看 TCP 内存，`nstat -az TcpExtListenOverflows TcpExtTCPSynRetrans TcpExtTCPTimeouts` 看队列溢出与重传。

## 调参清单与小结

| 参数 | 位置 | 作用 | 课程环境取值 |
| --- | --- | --- | --- |
| `RLIMIT_NOFILE` | `ulimit -n` / limits.conf / systemd | 单进程 fd 上限 | 1048576 |
| `fs.file-max` | `/etc/sysctl.conf` | 系统 fd 总上限 | 1048576（现代内核默认极大） |
| `net.ipv4.ip_local_port_range` | sysctl | 客户端源端口范围 | 1024 65535 |
| `net.ipv4.tcp_mem` | sysctl | 内核 TCP 内存三档水位（页） | 262144 524288 786432（1G/2G/3G） |
| `net.ipv4.tcp_wmem` / `tcp_rmem` | sysctl | 内核收发缓冲区（字节） | 按内存调小可省内存 |
| `net.core.somaxconn` | sysctl | listen backlog 上限 | 4096 |
| `net.ipv4.tcp_max_syn_backlog` | sysctl | 半连接队列长度 | 512 → 按需调大 |
| `net.ipv4.tcp_syncookies` | sysctl | SYN 队列满时启用 SYN Cookie | 1 |

一句话总结：**百万并发 = 分块连接表（按 fd 动态分配）+ 多端口/多客户端凑五元组 + 把 fd 和内核内存参数拆开**。代码层面只是一个单线程 epoll(ET) 回显服务器，真正决定能不能到 100 万的是操作系统里的这几道墙；单线程模型到 90 万左右也就到头了，再往上要走多 Reactor。下一篇从系统调用往回看，把 `connect`、`listen`、`accept`、`close` 和 TCP 的 11 个状态、两个队列、两个窗口对上号。

---

代码地址：<https://github.com/foolwei-code/netWorking-Tutorial/tree/main/netWorking-Programming/Million-Concurrency>
