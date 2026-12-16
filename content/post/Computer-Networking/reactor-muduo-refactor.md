+++
date = '2026-12-15T20:31:00+08:00'
draft = false
title = 'Reactor 模式（四）：muduo 风格重构与三种模型对比'
summary = 'main_sub-reactor.c 能跑，但 worker 和队列靠全局数组下标对齐，状态散在各处。muduo 风格的 main_sub-reactor-muduo.c 把 epoll_fd、eventfd、线程 id、锁和 pending 队列全部收进一个 sub_reactor_t，并让主线程只做「入队 + 按门铃」。再用对比表收束三种 Reactor 模型，并整理一份设计层面的踩坑清单'
weight = 7
+++

## 基础版哪里别扭

上一篇的 `main_sub-reactor.c` 跑起来没问题，但读代码时总觉得「状态没归位」：

- `g_workers[4]` 和 `g_task_queues[4]` 是两个平行的全局数组，全靠下标 `i` 对齐；`worker_thread` 拿到 `worker` 指针，还要用 `worker->id` 去找 `g_task_queues[worker->id]`。
- 队列的 `push` / `pop` 是独立函数，锁在函数里；worker 想「一次取完」还得自己写循环。
- `connection_t` 里还留着 `is_listening` 和 `accept_cb`，对 worker 连接来说永远是 0 / NULL——是给主线程的连接用的，却让每个 worker 连接也背着一个永远用不到的回调字段。
- 主线程和 worker 用同一套 `read_callback`，靠 `is_listening` 分支区分。

一句话：**一个 Sub Reactor 的概念被拆成了好几个全局变量。**

## muduo 风格：把散落的部件收进 sub_reactor_t

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215202627490.png)

[`Reactor/main_sub-reactor-muduo.c`](https://github.com/foolwei-code/netWorking-Tutorial/blob/main/netWorking-Programming/Reactor/main_sub-reactor-muduo.c) 定义了一个自包含的结构体：

```c
struct sub_reactor {
  int id;
  int epoll_fd;
  int wakeup_fd;                     /* eventfd，主线程投递新 fd 时唤醒 */
  pthread_t tid;
  pthread_mutex_t mutex;             /* 保护 pending_fds 队列 */
  int pending_fds[TASK_QUEUE_SIZE];  /* 环形队列 */
  int pending_head, pending_tail, pending_count;
};
```

一个 `sub_reactor_t` 就是一个 Sub Reactor 的全部状态：自己的 epoll、自己的门铃、自己的线程、自己的锁和队列。`g_sub_reactors[SUB_REACTOR_COUNT]` 就是线程池。

### 和基础版的四处不同

| 对比项 | `main_sub-reactor.c` | `main_sub-reactor-muduo.c` |
| --- | --- | --- |
| 状态组织 | `g_workers[]` + `g_task_queues[]` 两个全局数组按下标对齐 | `sub_reactor_t` 一个结构体自包含 |
| 任务队列 | 独立 `task_queue_t` 数组，push / pop 各自加锁 | 内嵌在 `sub_reactor_t` 里的 `pending_fds[]`，锁也在对象里 |
| 出队与注册 | worker 先循环 `pop`，每次 pop 加一次锁 | 循环内「加锁取一个 → 解锁 → 建连接 / 注册 epoll → 再加锁」 |
| 分发方式 | 共用 `read_callback` + `is_listening` 判断 | 主线程 `main_read_cb`、worker `read_callback` 各管各的，连接不再需要 `is_listening` |
| wakeup 标识 | 栈上 `connection_t notify_conn`，`fd = -1` | 堆上 `connection_new(-1, r)`，同样 `fd = -1`，每个 reactor 一次、不释放 |

其中第三点值得展开。`sub_reactor_handle_pending` 是这样做的（省略了 `connection_new` / `epoll_add` 的细节）：

```c
pthread_mutex_lock(&r->mutex);
while (r->pending_count > 0) {
  int new_fd = r->pending_fds[r->pending_head];
  r->pending_head = (r->pending_head + 1) % TASK_QUEUE_SIZE;
  r->pending_count--;
  pthread_mutex_unlock(&r->mutex);   /* 拿完就放锁，别让主线程等 */

  /* connection_new + epoll_add，不持锁 */
  ...

  pthread_mutex_lock(&r->mutex);
}
pthread_mutex_unlock(&r->mutex);
```

**取一个、放锁、干活、再拿锁。** `connection_new` 是 `calloc`，`epoll_add` 是系统调用，这些都不需要主线程陪着等；主线程在这期间可以继续往队列里塞新连接。锁的临界区只剩「读一个下标、改两个整数」。

还有一个小细节：基础版的 `notify_conn` 放在 worker 线程的栈上，只要线程不死就有效；muduo 版改用 `connection_new(-1, r)` 在堆上分配一个 `connection_t`，同样设 `fd = -1` 作为 wakeup 哨兵，和普通连接走完全一样的 `data.ptr` 路径，事件循环里只用一句 `if (conn->fd == -1)` 分流。这个对象每个 reactor 只分配一次、故意不释放。

主 Reactor 这边也变干净了：没有 `is_listening`，没有 `accept_cb`，监听连接的回调直接就是 `main_read_cb`：

```c
g_listen_conn = connection_new(server_fd, NULL);
g_listen_conn->read_cb = main_read_cb;
epoll_add(main_epoll_fd, server_fd, EPOLLIN, g_listen_conn);
```

**「哪个线程的 epoll 上注册的，就调哪个回调」**——分发不再靠标志位判断，而是由注册时绑定的回调决定。

## 核心代码

完整代码在仓库的 `Reactor/main_sub-reactor-muduo.c`，这里看三个关键函数。

**① 主 Reactor 投递新连接**：加锁入队、解锁、按门铃：

```c
static void sub_reactor_dispatch(int client_fd) {
  int idx = g_next_sub++ % SUB_REACTOR_COUNT;
  sub_reactor_t *r = &g_sub_reactors[idx];

  pthread_mutex_lock(&r->mutex);
  if (r->pending_count >= TASK_QUEUE_SIZE) {
    pthread_mutex_unlock(&r->mutex);
    fprintf(stderr, "sub %d queue full, drop fd=%d\n", r->id, client_fd);
    close(client_fd);
    return;
  }
  r->pending_fds[r->pending_tail] = client_fd;
  r->pending_tail = (r->pending_tail + 1) % TASK_QUEUE_SIZE;
  r->pending_count++;
  pthread_mutex_unlock(&r->mutex);

  /* 先入队，再唤醒 sub reactor */
  uint64_t one = 1;
  ssize_t n = write(r->wakeup_fd, &one, sizeof(one));
  (void)n;
}
```

**② 主线程的读回调 `main_read_cb`**：只负责 `accept` 和投递，拿到 `client_fd` 后不再碰它：

```c
static void main_read_cb(int fd, connection_t *conn) {
  (void)conn;
  while (1) {
    int client_fd = accept(fd, (struct sockaddr *)&client_addr, &client_len);
    if (client_fd == -1) {
      if (errno == EAGAIN || errno == EWOULDBLOCK) break;
      if (errno == EINTR) continue;
      perror("accept");
      break;
    }
    set_nonblocking(client_fd);
    sub_reactor_dispatch(client_fd);
  }
}
```

**③ sub reactor 线程的事件循环**：`fd == -1` 是门铃，普通连接按事件调 `read_cb` / `write_cb`：

```c
connection_t *conn = (connection_t *)events[i].data.ptr;
if (!conn) continue;
uint32_t ev = events[i].events;

if (conn->fd == -1) {           /* wakeup 事件：处理 pending 新连接 */
  sub_reactor_handle_pending(r);
  continue;
}

if (ev & EPOLLIN) {
  conn->read_cb(conn->fd, conn);
} else if (ev & EPOLLOUT) {
  conn->write_cb(conn->fd, conn);
} else if (ev & (EPOLLERR | EPOLLHUP)) {
  connection_free(conn);
}
```

## 跑起来看看：strace 下的完整生命周期

编译运行：

```bash
gcc -Wall -Wextra -Werror -O2 -pthread -o main_sub-reactor-muduo main_sub-reactor-muduo.c
./main_sub-reactor-muduo
```

运行日志和基础版几乎一样，只是前缀从 `[worker i]` 变成了 `[sub i]`：

```text
[sub 0] started, tid=128079850632896
[sub 3] started, tid=128079749969600
[sub 1] started, tid=128079842240192
Main-Sub Reactor server listening on 8080, 4 sub reactors
[sub 2] started, tid=128079833847488
[main] accepted fd=13 from 127.0.0.1:55164
[sub 0] adopted fd=13
[sub 0] recv fd=13: hello reactor 0
[sub 0] sent fd=13: hello reactor 0
[sub 0] client closed fd=13
[main] accepted fd=13 from 127.0.0.1:55170
[sub 1] adopted fd=13
[sub 1] recv fd=13: hello reactor 1
[sub 1] sent fd=13: hello reactor 1
[sub 1] client closed fd=13
...
```

更硬的证据来自 `strace -f`。抓一个客户端连上来发 `hi` 再关闭，只看 `sub 0` 那个线程（tid 3462066，它自己的 epoll fd 是 3、wakeup eventfd 是 4）：

```text
epoll_wait(3, [{events=EPOLLIN, data=...}], 64, -1) = 1   ← 门铃响了
read(4, "\1\0\0\0\0\0\0\0", 8)  = 8                      ← drain eventfd
read(4, 0x..., 8)               = -1 EAGAIN              ← 再读没有了
epoll_ctl(3, EPOLL_CTL_ADD, 13, {events=EPOLLIN}) = 0    ← 接管新连接
epoll_wait(3, [{events=EPOLLIN, ...}], 64, -1) = 1       ← 客户端发来 "hi"
read(13, "hi", 1024)            = 2                      ← 读
epoll_ctl(3, EPOLL_CTL_MOD, 13, {events=EPOLLOUT}) = 0   ← 切到可写
epoll_wait(3, [{events=EPOLLOUT, ...}], 64, -1) = 1
write(13, "hi", 2)              = 2                      ← 回显
epoll_ctl(3, EPOLL_CTL_MOD, 13, {events=EPOLLIN}) = 0    ← 切回可读
epoll_wait(3, [{events=EPOLLIN, ...}], 64, -1) = 1
read(13, "", 1024)              = 0                      ← 对端关闭
epoll_ctl(3, EPOLL_CTL_DEL, 13, NULL) = 0                ← 摘掉
close(13)                       = 0                      ← 关闭
```

主线程那边则是 `accept(11, ...) = 13` 之后一行 `write(4, "\1\0\0\0\0\0\0\0", 8) = 8`——往 `sub 0` 的 eventfd 写 1，然后回去继续 `epoll_wait(12, ...)` 等监听 socket。**一个连接从接入到关闭的全部系统调用都在同一个线程里完成**，没有任何跨线程的 `read` / `write` / `close`，这就是「连接归属」带来的确定性。

## 基础版和 muduo 风格版怎么选

| 维度 | `main_sub-reactor.c` | `main_sub-reactor-muduo.c` |
| --- | --- | --- |
| 代码行数 | 400 | 377 |
| 性能 | 基本相同：都是每连接归属一个线程，锁只在投递连接时用 | 相同 |
| 结构清晰度 | 状态分散在多个全局变量 | 一个对象 = 一个 Sub Reactor 的全部状态 |
| 锁粒度 | 每次 push / pop 各自加锁 | 出队后立刻放锁，建连接和注册 epoll 不持锁 |
| 扩展性 | 加功能要同时改 worker 和队列两处 | 加定时器、加线程数、改队列策略都在 `sub_reactor_t` 内 |
| 风格 | 直白，适合第一次读懂主从结构 | 接近 muduo 的 `EventLoop` + `EventLoopThreadPool` |

实话实说：**两者的吞吐没有本质差别**，muduo 风格版的价值在可维护性和为后续演进留的口子。muduo 里 `EventLoop` 对应这里的「一个线程 + 一个 epoll + 一个 wakeup eventfd」，`EventLoopThreadPool` 对应 `g_sub_reactors[]`，`runInLoop` 对应「把任务放进 pending 队列再 `write(wakeup_fd)`」。看懂了这份代码，再去看 muduo 的源码就不会迷路。

## 三种 Reactor 模型对比

| 维度 | ① 单线程单 Reactor | ② 单 Reactor 多线程 | ③ 多 Reactor 多线程（主从） |
| --- | --- | --- | --- |
| 线程与 epoll | 1 线程、1 epoll | 1 个 Reactor 线程（1 epoll）+ 业务线程池 | Main Reactor + N 个 Sub Reactor，各自 1 epoll |
| 谁做 IO | 唯一线程 | Reactor 线程 | 各 Sub Reactor 线程 |
| 谁做业务 | 唯一线程 | 业务线程池（算完投递回来） | 各 Sub Reactor 线程（也可以再挂业务池） |
| 锁与唤醒 | 无 | 任务队列 / 结果队列用互斥锁 + 条件变量；结果投递用 eventfd 唤醒 Reactor | 只有投递新连接时锁队列；IO 无锁；eventfd 唤醒 Sub Reactor |
| 优点 | 最简单、无锁、调试容易 | IO 简单，业务计算并行 | IO 并行、扩展性好，连接归属清晰 |
| 缺点 | 一个慢操作卡死全部连接；只能用 1 个核 | IO 仍是单线程；数据要拷贝两次、投递回 Reactor | 结构复杂，要处理好连接归属和跨线程唤醒 |
| 适用场景 | 内存操作、命令很快（如 Redis） | 业务计算重、IO 压力不大 | 高并发网络服务（如 muduo） |
| 仓库对应 | `single_thread-single_reactor.c` | `single_reactor-multi_thread.c` | `main_sub-reactor.c`、`main_sub-reactor-muduo.c` |

## 踩坑清单（设计层面）

1. **投递顺序：先入队，再 `write(eventfd)`。** 反过来会丢唤醒——worker / Reactor 清掉计数后发现队列空，又睡回去，新任务没人接。
2. **eventfd 读干净。** `EFD_NONBLOCK` 下循环 `read` 到 `EAGAIN`；计数器是累加的，`write(eventfd, 1)` 写 8 字节，不会因为连续敲门而丢通知。
3. **一个连接只归一个线程。** 跨线程 `close` / `read` / `write` 同一个 fd，轻则数据错乱，重则 fd 号复用后写到别的连接上。
4. **主线程 `accept` 后不再碰这个 fd。** 它只入队和敲门；注册 epoll、读、写、关都在 Sub Reactor 线程里。
5. **队列满要显式拒绝并关掉 fd。** `task_queue_push` / `sub_reactor_dispatch` 队列满时 `close(client_fd)`，不能静默丢弃，否则 fd 泄漏、客户端一直等。
6. **主从模型只让 Main Reactor 调 `accept`。** 如果多个线程都去 `accept` 同一个监听 fd，就变成「惊群」，还得处理锁和负载均衡，没必要。
7. **模型 ② 要处理「任务在飞时连接出错」。** 摘掉 `EPOLLIN` 后 `EPOLLERR` / `EPOLLHUP` 仍然会上报，此时不能立刻 `free` 连接——用 `in_flight` 标记任务在飞，用 `close_pending` 延迟到结果回来再释放，否则就是 use-after-free。
8. **模型 ② 要限制同一连接的并发任务数。** 一个连接同时只允许一个任务在飞（`epoll_mod(fd, 0)`），否则同一连接的两个结果可能乱序写回，任务队列也会被单个连接撑满。
9. **没有优雅退出。** 这四份程序都是 `while (1)` 死循环，Ctrl-C 直接杀进程；工程里需要一个 `quit` 机制（比如再注册一个 eventfd 或信号处理，让循环自己退出并回收线程）。
10. **`printf` 只适合演示。** `%.*s` 不会越界，但二进制数据会被截断显示；而且多线程下 `stdout` 顺序不可靠，调试时看 `[reactor]` / `[main]` / `[worker i]` / `[sub i]` 前缀区分来源。
11. **测试要覆盖极端情况。** 小包、大包、慢读者、并发、RST 各跑一遍，比只测「hello world」靠谱得多。这四份实现都用同一套回归脚本验证过：小包、200KB 大包、12 个并发连接、20 次 RST 全部通过。

## 小结

- **Reactor** 把「就绪之后干什么」拆成「事件循环 + 连接对象 + 回调」，`data.ptr` 指向 `connection_t`，事件来了就知道该调谁。
- **单线程单 Reactor** 简单无锁，但一个阻塞操作就能卡死整个循环，而且只能用上一个核。
- **单 Reactor 多线程** 把业务计算丢给线程池，worker 只算不碰 socket，结果靠结果队列 + eventfd 投递回 Reactor 线程；`in_flight` 做背压，`close_pending` 处理在飞任务与连接释放的竞争。
- **主从 Reactor** 把 accept 和 IO 拆开，每个 Sub Reactor 有自己的 epoll 和连接集合；连接归属清晰，IO 路径无锁，跨线程只需要在投递新连接时加锁和按门铃。
- **eventfd** 是「让 `epoll_wait` 能被内存队列叫醒」的标准答案；记住「先入队，再敲门」和「一次读干净」。

到这里，Reactor 的三种形态、四份实现（`single_thread-single_reactor.c`、`single_reactor-multi_thread.c`、`main_sub-reactor.c`、`main_sub-reactor-muduo.c`）和它们之间的取舍就齐了。下一篇按专栏计划进入 HTTP 服务器——把回显逻辑换成 HTTP 请求解析和响应生成，看看一个能用的 HTTP 服务器还需要补什么。

---

代码地址：<https://github.com/foolwei-code/netWorking-Tutorial/tree/main/netWorking-Programming/Reactor>
