+++
date = '2026-12-17T00:20:00+08:00'
draft = false
title = 'io_uring（二）：TCP 压测、epoll 对比与适用场景'
summary = '多线程压测客户端怎么写：getopt 解析、t×c×n 的负载分配、长连接与短连接两种模式、每线程独立计数；用同一个客户端压 epoll 和 io_uring 两个回显服务器：长连接 64~512B 下 io_uring 快约 20%，短连接反而慢 30%；为什么不是宣传里的几倍；建连、QPS、并发三组指标怎么测；以及 SQPOLL、IOPOLL、registered buffer、multishot 等进阶特性和选型建议'
weight = 17
+++

## 压测要回答的三个问题

上一篇把 io_uring 回显服务器跑起来了，也写了对照组的 epoll 版本（端口 2048，io_uring 版端口 9999，和课程一致）。但"哪个快"不能靠感觉，课程笔记里把网络服务的性能测试拆成三组指标：

1. **QPS**：每秒处理多少请求，用 `请求数 / 总耗时` 算；
2. **最大并发连接数**：服务端同时挂住多少条连接（多端口 + `ulimit -n` 那一套，前面百万并发一篇讲过）；
3. **建连耗时**：建立 N 条连接要多久，以及短连接下"建连 + 一次收发 + 断开"的完整开销。

这三组指标需要一个统一的客户端来测：同一个程序、同样的参数，分别打 2048 和 9999，结果才有可比性。

## 压测客户端的设计

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261217002709874.png" alt="压测客户端：t 个线程 × c 个连接 × n 个请求" width="495" data-align="center" />

`test_qps_tcpclient.c` 的参数与课程里的测试工具保持一致，并补了一个包长和模式开关：

| 参数 | 含义                                              | 默认      |
| ---- | ------------------------------------------------- | --------- |
| `-s` | 服务器 IP                                         | 127.0.0.1 |
| `-p` | 端口                                              | 2048      |
| `-t` | 线程数                                            | 1         |
| `-c` | **每个线程**的连接数（总连接数 = t × c）          | 1         |
| `-n` | 总请求数（均分给各线程，余数给前面的线程）        | 10000     |
| `-b` | 每个请求的字节数                                  | 64        |
| `-m` | `long` 连接复用；`short` 每个请求 connect + close | long      |

负载划分是：每个线程建 `c` 条连接，线程负责 `n / t` 个请求，请求在这 `c` 条连接上轮询发送。每个请求就是"发 `pkt_size` 字节 → 收 `pkt_size` 字节 → `memcmp` 逐字节校验"，回显服务端原样返回，所以收发长度必然相等，不需要额外协议头。

### 连接与收发封装

```c
static int connect_tcpserver(const char *ip, int port)
{
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return -1;

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons((uint16_t)port);
    if (inet_pton(AF_INET, ip, &addr.sin_addr) != 1) { close(fd); return -1; }
    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) { close(fd); return -1; }

    int one = 1;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    return fd;
}
```

`TCP_NODELAY` 关掉 Nagle 算法，否则 64B 的小包会被攒着发，测出来的延迟是假的。收发都写成"循环到收满/发完"，因为 TCP 是字节流，`recv` 一次不保证读满：

```c
static int one_request(int fd, const char *wbuf, char *rbuf, size_t len)
{
    if (send_all(fd, wbuf, len) < 0) return -1;
    if (recv_all(fd, rbuf, len) < 0) return -1;
    if (memcmp(wbuf, rbuf, len) != 0) return -1;
    return 0;
}
```

### 线程函数：两种模式，各自计数

```c
static void *worker(void *arg)
{
    thread_arg_t *ta = (thread_arg_t *)arg;
    const test_context_t *ctx = ta->ctx;
    size_t pkt = (size_t)ctx->pkt_size;

    /* 请求数均分：前 rem 个线程各多拿 1 个 */
    long base = ctx->request / ctx->threadnum;
    long rem = ctx->request % ctx->threadnum;
    long my_req = base + (ta->tid < rem ? 1 : 0);

    if (ctx->short_conn) {
        for (long i = 0; i < my_req; i++) {
            int fd = connect_tcpserver(ctx->serverip, ctx->port);
            if (fd < 0) { ta->fail++; continue; }
            if (one_request(fd, wbuf, rbuf, pkt) == 0) ta->ok++;
            else ta->fail++;
            close(fd);
        }
    } else {
        /* 先建好 c 条连接，失败的那条记一次 fail 并跳过 */
        for (int i = 0; i < nconn; i++) {
            fds[i] = connect_tcpserver(ctx->serverip, ctx->port);
            if (fds[i] < 0) ta->fail++;
        }
        for (long i = 0; i < my_req; i++) {
            /* 从上次用过的下一个连接开始找，跳过建连失败的 fd */
            int fd = -1;
            for (int k = 0; k < nconn; k++) {
                int idx = (int)((i + k) % nconn);
                if (fds[idx] >= 0) { fd = fds[idx]; break; }
            }
            if (fd < 0) { ta->fail++; continue; }
            if (one_request(fd, wbuf, rbuf, pkt) == 0) ta->ok++;
            else ta->fail++;
        }
    }
    return NULL;
}
```

主线程用 `getopt` 解析参数，`pthread_create` 起线程，`pthread_join` 之后把各线程的 `ok` / `fail` 相加，再用 `gettimeofday` 的首尾差算耗时和 QPS：

```c
gettimeofday(&begin, NULL);
for (int i = 0; i < ctx.threadnum; i++)
    pthread_create(&ptid[i], NULL, worker, &args[i]);
for (int i = 0; i < created; i++) {
    pthread_join(ptid[i], NULL);
    ok += args[i].ok;
    fail += args[i].fail;
}
gettimeofday(&end, NULL);
double elapsed_ms = (end.tv_sec - begin.tv_sec) * 1000.0 +
                    (end.tv_usec - begin.tv_usec) / 1000.0;
double qps = elapsed_ms > 0 ? (double)ok / (elapsed_ms / 1000.0) : 0;
```

这里有个刻意的选择：**每个线程只写自己的 `ok` / `fail`，线程间不共享计数器，join 之后相加**。课程笔记里多个线程共用一个 `filed` 计数、失败就 `p_context->filed++`，非原子自增在并发下会丢更新，统计出来的失败数偏小；失败数本身不重要，但既然可以不共享，就没必要留这个隐患。IP 地址、端口、`t/c/n` 都打包进 `test_context_t`，通过 `pthread_create` 的第四个参数传给线程，每个线程只读不改。

## 实测：epoll vs io_uring

测试环境：Ubuntu 24.04 / 内核 6.8.0 / liburing 2.5 / 4 核 8GB / gcc 13.3 `-O2`。客户端和服务端在同一台机器上走 loopback，`ulimit -n 65535`，服务端单线程。同机测试的好处是环境完全一致，适合做相对比较；缺点是客户端和服务端抢 4 个核，绝对 QPS 比独立部署低。

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261217002714467.png" alt="epoll vs io_uring：长连接快约 20%，短连接反而慢" width="461" data-align="center" />

### 长连接：5120 连接，不同包长

命令：

```bash
./epoll_tcp_server 2048 &
./uring_tcp_server 9999 &
./test_qps_tcpclient -s 127.0.0.1 -p 9999 -t 16 -c 320 -n 500000 -b 64
```

| 包长 | epoll QPS | io_uring QPS | 差距              |
| ---- | --------- | ------------ | ----------------- |
| 64B  | 55.2k     | 65.8k        | io_uring 高约 19% |
| 128B | 52.5k     | 66.3k        | 高约 26%          |
| 256B | 52.2k     | 64.7k        | 高约 24%          |
| 512B | 54.1k     | 62.5k        | 高约 16%          |

64B 一组把请求数加到 100 万，各跑两次：

| 服务端   | 第 1 次   | 第 2 次   |
| -------- | --------- | --------- |
| epoll    | 51.6k QPS | 54.9k QPS |
| io_uring | 63.2k QPS | 66.3k QPS |

线程数从 4 加到 50（连接总数保持 5000，请求 100 万，64B）时，io_uring 在 60k~68k 区间，epoll 在 53k~58k 区间，差距稳定在一两成，没有出现数量级变化。

### 短连接：每个请求都 connect + close

```bash
./test_qps_tcpclient -s 127.0.0.1 -p 9999 -t 16 -c 1 -n 200000 -b 64 -m short
```

| 服务端   | 请求数 | 耗时   | QPS   |
| -------- | ------ | ------ | ----- |
| epoll    | 200000 | 9.84s  | 20.3k |
| io_uring | 200000 | 13.47s | 14.8k |

短连接下 epoll 反而比 io_uring 快约 37%。这个结果和"io_uring 全面碾压 epoll"的印象相反，但和课程笔记里的数据方向一致——课程里 100 线程 100 万次请求，传统 TCP 9 秒、io_uring 7.4 秒，差距也只有 18% 左右。

### 建连耗时：1 万连接 + 每连接一次回显

```bash
./test_qps_tcpclient -s 127.0.0.1 -p 9999 -t 50 -c 200 -n 10000 -b 64
```

| 服务端   | 耗时   |
| -------- | ------ |
| epoll    | 585 ms |
| io_uring | 515 ms |

建连场景 io_uring 快约 12%，但优势不大。

## 差距为什么只有一两成

先把"每个请求在服务端要过几次内核"数清楚：

| 服务端      | 每个回显请求的系统调用/陷入次数         | 说明                                                                      |
| ----------- | --------------------------------------- | ------------------------------------------------------------------------- |
| epoll（LT） | 约 3 次：`epoll_wait` + `recv` + `send` | `recv` 和 `send` 在同一个事件处理函数里连续完成                           |
| io_uring    | 约 2 次 `io_uring_enter`                | recv 的 CQE 回来后投递 send 并进入下一次 wait；send 完成后投递下一个 recv |

io_uring 确实少了一次陷入，但少得有限。更重要的是下面几点：

1. **每个连接同时只有一个在途请求**。回显是一问一答，客户端发一个、等一个，服务端每条连接队列深度只有 1。io_uring 最强的是"一次提交一批 SQE、一次收割一批 CQE"，在途请求只有 1 个时批处理无从谈起。
2. **请求太小**。64B~512B 的回显，服务端时间主要花在协议栈处理和线程唤醒上，系统调用本身占比不高；少一次 `recv`/`send` 系统调用只能省下两成左右。
3. **同机 4 核，客户端也是瓶颈**。16 个客户端线程和服务端抢 CPU，客户端的 `send`/`recv`/`memcmp` 和线程调度同样吃时间，服务端再快也会被客户端拖住。
4. **服务端仍是单线程**。两台服务器都只用一个核处理所有连接，4 核机器上另外几个核在跑客户端；这是为了公平对比 IO 模型，不是生产部署方式。

所以这组数字的合理读法是：**在"每连接一个在途小请求"的典型 echo 负载下，io_uring 比 epoll 快 15%~25%，而不是几倍**。课程环境（50 线程 × 100 连接、100 万请求）测出 112k vs 100k，也是 10%~15% 这个量级；笔记小结里"12 万 vs 11.2 万"和正文"112,000 vs 100,000"本身就不一致，以同一环境同一次测试的成对数据为准。

## 短连接为什么反而慢

epoll 版本处理一个短连接，路径是：

```text
epoll_wait(返回 listen 可读) → accept → 加入 epoll
epoll_wait(返回 conn 可读) → recv 拿到 64B → send 回 64B   ← 同一轮事件处理里完成
epoll_wait(返回 conn 可读) → recv 返回 0 → close
```

`recv` 完直接 `send`，中间不经过事件循环，一问一答在一次事件处理里就结束了。io_uring 版本则是每一步都要走"投递 SQE → 等 CQE"：

```text
accept 完成 → 投递 recv → enter 等 recv 完成 → 投递 send → enter 等 send 完成
→ 投递 recv → enter 等 recv 返回 0 → 投递 close → enter 等 close 完成 → free
```

一条短连接在服务端要经历 5 轮提交/完成往返，每轮一次 `io_uring_enter`。连接存活时间又短，批处理很难攒起来。我们一开始只挂了一个 accept SQE，怀疑是建连串行化导致慢，于是把监听槽位加到 16 个（同时在途 16 个 accept），短连接 QPS 仍是 14.9k，几乎没变——说明瓶颈确实是**每连接的队列往返次数**，不是 accept 并发度。

如果真要让 io_uring 在短连接场景追上甚至反超，方向是减少每连接的往返次数：`IORING_ACCEPT_MULTISHOT` 一次 accept 处理多个新连接、`IORING_OP_RECV` 的 multishot + provided buffers、用 `IOSQE_IO_LINK` 把相邻操作串起来，以及多线程多 ring（每个线程一个 io_uring 实例 + `SO_REUSEPORT`）把 4 个核都用上。这些都属于"进阶优化"，代码量和复杂度都会明显上升，而收益要先看你的负载是不是真的高队列深度。

## 什么时候 io_uring 才拉开差距

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261217002718931.png" alt="从多线程到 io_uring：演进路线与选型" width="512" data-align="center" />

| 场景                  | 为什么 io_uring 占优                                         | 本文/前文证据                                                                                                                                |
| --------------------- | ------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------- |
| 存储 IO、数据库       | 队列深度 32~64，批量提交把磁盘压满                           | fio 16KB：3872 vs psync 1972 IOPS，约 2 倍                                                                                                   |
| 小包文件 IO           | 每次 `enter` 带一批 SQE，单位系统调用产出高                  | fio 512B：io_uring 3675 vs libaio 3025 IOPS，高约 20%                                                                                        |
| 批量写/批量读         | 64 个请求一次 `submit`                                       | `batch_write`：64 个 4KB 写一次提交，0.46ms 收完                                                                                             |
| 高并发长连接代理/网关 | 大量连接、每连接持续有在途请求                               | 长连接 echo 已快 20%，生产负载在途更多时差距更大                                                                                             |
| 极致延迟/吞吐         | SQPOLL 内核线程轮询 SQ（应用零系统调用）、IOPOLL 轮询块设备  | 需内核配置与权限，本文未展开                                                                                                                 |
| 减少每次操作开销      | registered buffers / fixed files 注册后不再重复映射和查找 fd | `io_uring_register` + `IOSQE_FIXED_FILE`                                                                                                     |
| 连接建立密集          | multishot accept + provided buffers                          | liburing 2.5 提供 `io_uring_prep_multishot_accept`、`io_uring_prep_recv_multishot`、`io_uring_prep_provide_buffers`、`io_uring_prep_send_zc` |

反过来，下面这些场景 epoll 仍然是更省心的选择：

- 小请求一问一答、短连接为主，每连接在途请求少（本文实测 epoll 快 37%）；
- 生态成熟：nginx、libevent、libuv、muduo 都是 epoll，资料和排障经验多；
- 需要兼容 5.10 以下内核或非 Linux 平台；
- 团队对 `io_uring` 的 CQE 生命周期、`user_data` 管理不熟时，epoll 的"事件来了直接 recv/send"更不容易写出释放后使用。

还有一条架构上的经验：**一个 io_uring 实例不要被多个线程抢**。SQ 的提交需要同步，多线程共享一个 ring 要么加锁、要么用 `IORING_SETUP_ATTACH_WQ` 共享内核侧工作队列；更简单的做法是每个线程/每个进程一个 ring，配合 `SO_REUSEPORT` 把连接分到多个监听 socket 上。

## 笔记里的其他内容与纠错

课程笔记第二篇里除了压测，还有不少现场敲代码的记录（头文件缺失、结构体赋值报错、getopt 警告）和求职闲聊，这里只保留和代码/结论相关的部分：

| 笔记原文                                                                                 | 问题                          | 更正                                                                                                                            |
| ---------------------------------------------------------------------------------------- | ----------------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| "连接数 = connection p three -t"；"connection.number = total_connections / thread_count" | 转写错误 + 公式反了           | 总连接数 = `-t` × `-c`，每线程连接数就是 `-c`；`-n` 是总请求数                                                                  |
| `tcpserver_addr.sin_addr = inet_addr(ip)`                                                | 类型不兼容                    | `sin_addr.s_addr = inet_addr(ip)`，更推荐 `inet_pton(AF_INET, ip, &addr.sin_addr)`                                              |
| `send(fd, buf, len)` 少参数                                                              | 编译报错                      | `send(fd, buf, len, 0)`；`recv` 同理四个参数                                                                                    |
| getopt 第二参数 `const char **` 警告                                                     | main 签名写错                 | `int main(int argc, char *argv[])`；`getopt`/`optarg` 需要 `<unistd.h>`                                                         |
| "杠 n 等于是 NOR"                                                                        | 语音转写                      | `-n` 是请求总数                                                                                                                 |
| TEST_MESSAGE "共 63 字节（含结束符）" 与"接收长度应为 64 字节"                           | 前后矛盾                      | 正文 64 字节（26 大写 + 10 数字 + 26 小写 + `\r\n`），`strlen = 64`，接收缓冲至少 65                                            |
| `time_used = end.tv_sec - begin.tv_sec`，`printf("%d")`                                  | 只精确到秒，短测试得 0        | 用 `tv_sec * 1000 + tv_usec / 1000` 算毫秒，用 `double` 打印                                                                    |
| `QPS = (request_count × 1000) / time_used`                                               | 1M × 1000 用 `int` 有溢出风险 | 用 `double` 或 `long long` 计算                                                                                                 |
| 多线程共享 `p_context->filed++`                                                          | 非原子自增丢更新              | 每线程本地 `ok` / `fail`，`pthread_join` 后汇总                                                                                 |
| "io_uring QPS 约 112,000 vs epoll 100,000" 与小结"12 万 vs 11.2 万，快 10%~15%"          | 同一篇两个口径                | 本文同环境实测 64B：64.8k vs 53.3k（约 +20%）；数字随机器与参数变化，要看同一次成对测试                                         |
| "100 万次连接 9s vs 7.4s" 与"100 万次请求"混用                                           | 连接与请求混为一谈            | 短连接模式下每个请求包含一次建连；本文 20 万次短请求 13.5s（uring）/ 9.8s（epoll），量级不同是环境差异                          |
| "包大小超过 1500 字节（MTU）会分包"                                                      | 概念混淆                      | TCP 按 MSS 分段（以太网 IPv4 通常 1460 字节），是传输层行为；应用层 `recv` 可能只读到一部分，要循环收到指定长度。UDP 才叫"分包" |
| "使用 epoll_create / epoll_wait 监听事件"                                                | 这是服务端代码                | 压测客户端不需要 epoll，每线程阻塞 `connect`/`send`/`recv` 即可                                                                 |
| "断连能力通常在协议栈层面测试，不在应用层测试"                                           | 绝对化                        | 应用层可以用 short 模式测"建连 + 收发 + 断开"总耗时，只是结果受 `TIME_WAIT` 等内核参数影响                                      |
| "UDP 并发：模拟三次握手，每客户端独立端口，2 万端口 × 1 千连接 = 2 千万并发"             | 理想化推算                    | 端口复用是思路之一，但单机并发还受 fd 上限、内存、CPU 限制，不能只按端口数相乘                                                  |
| "测试包固定 64 字节" 与 "TEST_MESSAGE 长度 128 字节"                                     | 前后矛盾                      | 用 `-b` 显式指定包长，本文默认 64B，也测了 128/256/512B                                                                         |
| `gcc ... -luring -static`                                                                | 不必要                        | 动态链接 `-luring` 即可；静态链接要同时处理 `liburing.a` 的依赖                                                                 |

笔记末尾关于 TCP/UDP 对比、长度前缀/分隔符解决粘包、面试复盘的内容属于通用八股，这里不展开；只记一句和压测相关的：**固定长度请求用"循环收满 N 字节"就够了，变长协议才需要长度头或分隔符**。

## 小结

| 主题           | 结论                                                                                                       |
| -------------- | ---------------------------------------------------------------------------------------------------------- |
| 压测工具       | `-s -p -t -c -n -b -m`；总连接 = t×c，总请求 = n 均分给线程；long 复用连接，short 每请求建连               |
| 线程安全       | 每线程本地 ok/fail，join 后汇总；不共享计数器就没有丢更新的问题                                            |
| 长连接 echo    | 5120 连接、64~512B：io_uring 62k~66k QPS，epoll 52k~55k，io_uring 快约 15%~25%                             |
| 短连接 echo    | 16 线程 20 万次：epoll 20.3k QPS，io_uring 14.8k；每连接 5 轮提交/完成往返是主因                           |
| 建连           | 1 万连接 + 1 次回显：io_uring 515ms，epoll 585ms                                                           |
| 为什么不是几倍 | 每连接在途请求只有 1 个、包小、同机 4 核客户端抢 CPU；io_uring 少一次陷入，收益就是两成左右                |
| 何时拉开差距   | 高队列深度（存储 2 倍）、批量提交、registered buffer/fixed file、SQPOLL/IOPOLL、multishot、每线程独立 ring |
| 选型           | 小请求一问一答 / 短连接 / 老内核：epoll 更简单；存储、代理、批量、高在途：io_uring 值得上                  |

到这里 io_uring 的两篇就写完了：第一篇拆队列和接口，第二篇用同一把尺子量 epoll 和 io_uring。它不是一个"全面替代 epoll"的东西，而是把"就绪通知"推进到了"异步完成"——**epoll 告诉你什么时候可以读写，io_uring 直接帮你把读写做完再告诉你**。选不选它，看的是队列深度和批量，而不是新不新。

---

代码地址：<https://github.com/foolwei-code/netWorking-Tutorial/tree/main/io_uring>
