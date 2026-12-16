+++
date = '2026-12-15T20:29:00+08:00'
draft = false
title = 'Reactor 模式（二）：单 Reactor 多线程'
summary = '单线程 Reactor 只有一个核，一个慢操作就卡住所有连接。把「读数据」和「处理数据」拆开：Reactor 线程独占 epoll 和所有 socket，业务线程池只算不碰 IO，结果通过 reply 队列 + eventfd 投递回来。中间绕不开的零件是 eventfd——epoll_wait 等不了内存队列，得有人按门铃；再配上 in_flight 背压和 close_pending 延迟释放，这个模型才算写对'
weight = 5
+++

## 单线程 Reactor 的天花板

上一篇的 `single_thread-single_reactor.c` 跑得挺好，但它有两个绕不过去的限制：

1. **只能用上一个核。** 一个事件循环线程，4 核机器上另外 3 个核闲着。
2. **一个慢操作卡住所有连接。** 哪怕只有一个回调里做了 100ms 的计算，其他所有连接都得等这 100ms。

解决思路有两条，对应两种模型：

- **单 Reactor 多线程**：Reactor 线程还是那一个，负责全部 IO；把「处理数据」丢给业务线程池。IO 仍然串行，但计算并行了。
- **主从 Reactor（多 Reactor 多线程）**：连 IO 也拆开。Main Reactor 只 `accept`，新连接按轮询分给 N 个 Sub Reactor，每个 Sub Reactor 有自己的线程和 epoll，负责一批连接的读写。

这一篇先把 ② 真正实现出来，下一篇再讲 ③。

## 模型 ②：一个 Reactor 线程 + N 个业务线程

结构是「1 个 Reactor 线程 + N 个业务线程」：

- **Reactor 线程**：持有唯一的 epoll，负责 `accept`、`read`、`write`，以及事件分发。
- **业务线程池**：只做计算（解码、查库、算结果……），**不碰任何 socket，也不碰 epoll**。
- 算完的结果通过线程安全的任务队列投递回 Reactor 线程，由 Reactor 线程填进 `write_buffer`、打开 `EPOLLOUT`、写回客户端。

为什么 worker 不能直接 `write` 那个 socket？因为一个连接的读写状态（`write_offset`、当前注册的是 `EPOLLIN` 还是 `EPOLLOUT`、连接有没有被关闭）都归 Reactor 线程管。如果 worker 线程也去 `write`、去 `epoll_mod`，就要和 Reactor 线程竞争同一个连接对象；更糟的是 Reactor 线程刚把连接 `close` 掉，fd 号立刻被新连接复用，worker 的 `write` 就写到了别人身上。所以规矩是：**一个连接只归一个线程，别的线程想回数据，只能把结果投递回来。**

这份实现里把「业务逻辑」简化成**把回显内容转成大写**——不是为了好玩，而是为了让日志和客户端输出都能一眼看出「数据确实经过了 worker」，又不需要引入真实的耗时计算。完整代码在 [`Reactor/single_reactor-multi_thread.c`](https://github.com/foolwei-code/netWorking-Tutorial/blob/main/netWorking-Programming/Reactor/single_reactor-multi_thread.c)。

## 跨线程唤醒：eventfd 来按门铃

跨线程投递有一个绕不开的问题：**Reactor 线程正阻塞在 `epoll_wait` 上，worker 线程往内存队列里塞了结果，怎么把它叫醒？** 内存队列不是 fd，`epoll_wait` 不会因为队列非空就返回。

答案是用 `eventfd` 当门铃：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215202614756.png)

`eventfd(0, EFD_NONBLOCK)` 返回一个 fd，内核里对应一个 64 位无符号计数器：

- `write(fd, &one, 8)`：计数器加 1（`one = 1`）；
- `read(fd, &val, 8)`：读走当前计数并**清零**，fd 变为不可读；
- 计数器大于 0 时 fd 可读，所以能被 `epoll` 监听。

它比 pipe 省事：只需要一个 fd，不用管读端写端；而且**计数是累加的**——worker 连续投递 3 个结果、写了 3 次，Reactor 一次 `read` 就能全部清零，不会丢唤醒。

有两个顺序问题必须说清：

1. **先入队，再 `write(eventfd)`。** 如果反过来先敲门再入队，可能 Reactor 被叫醒、清掉计数、发现队列是空的又回去睡，然后 worker 才把结果入队——这个结果就要等到下一次有人按门铃才会被处理。
2. **Reactor 侧先 `read` 清空计数，再把结果队列一次取完。** 之后 worker 再入队的结果只有两种结局：要么被这轮循环取走，要么 worker 的 `write` 让计数器重新可读，下一轮 `epoll_wait` 立刻返回。两种都不会丢。

还有一个容易忽略的区别：这份实现里两个方向用了**两种不同的唤醒方式**。

| 方向 | 队列 | 生产者 / 消费者 | 怎么阻塞等待 |
| --- | --- | --- | --- |
| Reactor → worker | `task_queue` | Reactor 推任务，worker 取任务 | worker 用 `mutex + condvar`，没任务就睡在条件变量上 |
| worker → Reactor | `reply_queue` | worker 推结果，Reactor 取结果 | Reactor 阻塞在 `epoll_wait` 上，只能用 `eventfd` 叫醒 |

业务线程本来就没有在等 fd，所以条件变量就够了；Reactor 等的是 epoll，才必须用 eventfd。

## 数据结构：任务、结果和连接状态

Reactor 和 worker 之间不共享 `connection_t` 内部的缓冲区，而是**拷贝数据**。任务和结果各自是一个独立的结构体：

```c
/* 业务任务：Reactor -> worker，conn 只作为不透明的回传凭据，worker 不解引用 */
typedef struct task {
  connection_t *conn;
  int fd;               /* 仅用于日志 */
  char data[BUFFER_SIZE];
  int len;
} task_t;

/* 处理结果：worker -> Reactor */
typedef struct reply {
  connection_t *conn;
  int fd;
  char data[BUFFER_SIZE];
  int len;
} reply_t;
```

为什么不在任务里直接放 `conn->read_buffer` 的指针？因为那是 Reactor 线程的连接对象，worker 读它的同时，Reactor 可能已经把这个缓冲区复用给下一次 `read` 了。**拷贝一份数据，等于把所有权交接出去**；worker 只认 `data` 和 `len`，算完再把结果拷进 `reply` 交回来。

两个队列的阻塞策略也不一样：

- `task_queue`：Reactor 推任务**不能阻塞**（它一停整个事件循环就停了），队列满就返回失败、由调用方关掉连接；worker 取任务时队列空就睡在条件变量上。
- `reply_queue`：worker 推结果**可以阻塞**（满队列说明 Reactor 还没取走），满了就等 `not_full` 条件变量，绝不丢结果；Reactor 取结果时非阻塞，一次取空。

连接对象上则多了两个状态位：

```c
int in_flight;      /* 是否有一个任务正在业务线程里处理 */
int close_pending;  /* 处理期间连接出错，等结果回来再释放 */
```

## 一次请求的完整路径

把上面这些零件串起来，一个请求的路径是：

1. **接入**：Reactor 的 `accept_callback` 接受连接，注册 `EPOLLIN`。
2. **读并派发**：`read_callback` 读到 n 字节 → 拷贝成 `task_t` → `task_queue_push` → `in_flight = 1` → `epoll_mod(fd, 0, conn)` **摘掉 EPOLLIN**。
3. **worker 计算**：某个 worker 从条件变量上醒来，取到任务，把数据转成大写，把结果推进 `reply_queue`，再 `write(g_reply_eventfd, 1)` 按门铃。
4. **Reactor 收结果**：`epoll_wait` 被 eventfd 唤醒 → `handle_replies` 读干净 eventfd → 把 `reply_queue` 一次取空 → 对每个结果检查连接状态，把数据拷进 `write_buffer`，`epoll_mod(fd, EPOLLOUT)`。
5. **写回**：`write_callback` 从 `write_offset` 续写；写完切回 `EPOLLIN`，等待下一个请求。
6. **关闭**：对端关闭，`read` 返回 0 → `connection_free`。

第 2 步的 `epoll_mod(fd, 0)` 很关键：**同一个连接同一时刻只允许一个任务在飞**。这既是天然的背压（客户端发得再快，数据也先在核缓冲区里排队，不会把任务队列撑爆），也避免了「同一连接的两个任务乱序返回」的问题。LT 模式下，等结果写完、重新注册 `EPOLLIN`，内核会立刻通知还没读完的数据。

### 一个必须处理的边界：任务在飞时连接出错

如果 worker 正在算，客户端突然 RST 了怎么办？这时 epoll 会上报 `EPOLLERR | EPOLLHUP`，但 **`conn` 不能立刻释放**——worker 的任务里还攥着这个指针，释放了就是 use-after-free。

代码里的处理是「延迟释放」：

- 事件循环看到 `EPOLLERR | EPOLLHUP` 时，如果 `conn->in_flight` 为真，就 `EPOLL_CTL_DEL` 把 fd 摘掉，置 `close_pending = 1`，**不 free**。
- 等 worker 的结果回来，`handle_replies` 发现 `close_pending`，丢弃结果、调用 `connection_free` 真正释放。

还有一个容易踩的细节：虽然第 2 步把关注事件设成了 0，但 **`EPOLLERR` 和 `EPOLLHUP` 是 epoll 永远会上报的**，不受 `events` 掩码控制——所以「摘掉 EPOLLIN」不等于「连接完全静默」，错误路径仍然能收到通知。

## 核心代码

**① `read_callback` 的派发部分**：读完就把数据打包交给线程池，并摘掉 EPOLLIN：

```c
task_t task;
memset(&task, 0, sizeof(task));
task.conn = conn;
task.fd = fd;
memcpy(task.data, conn->read_buffer, (size_t)n);
task.len = (int)n;
if (task_queue_push(&g_task_queue, &task) != 0) {
  fprintf(stderr, "[reactor] task queue full, close fd=%d\n", fd);
  connection_free(conn);
  return;
}

/* 一个连接同一时刻只允许一个任务在飞：处理期间摘掉 EPOLLIN，形成天然背压 */
conn->in_flight = 1;
epoll_mod(fd, 0, conn);
```

**② `worker_thread`**：只算，不碰 socket；先入结果队列，再按门铃：

```c
while (1) {
  task_t task;
  task_queue_pop(&g_task_queue, &task);  // 没任务就睡在条件变量上

  reply_t reply;
  memset(&reply, 0, sizeof(reply));
  reply.conn = task.conn;
  reply.fd = task.fd;
  reply.len = task.len;
  for (int i = 0; i < task.len; i++) {
    reply.data[i] = (char)toupper((unsigned char)task.data[i]);  // 业务逻辑
  }

  reply_queue_push(&g_reply_queue, &reply);  // 先入队
  uint64_t one = 1;
  ssize_t n = write(g_reply_eventfd, &one, sizeof(one));  // 再按门铃
  (void)n;
}
```

**③ `handle_replies`**：Reactor 线程收到门铃后，清计数、取空结果队列、处理延迟释放：

```c
static void handle_replies(void) {
  uint64_t val;
  while (read(g_reply_eventfd, &val, sizeof(val)) > 0) {
    /* drain eventfd，把计数器清零 */
  }

  reply_t reply;
  while (reply_queue_pop(&g_reply_queue, &reply) == 0) {
    connection_t *conn = reply.conn;
    conn->in_flight = 0;

    if (conn->close_pending) {
      printf("[reactor] fd=%d closed while processing, drop reply\n", reply.fd);
      connection_free(conn);
      continue;
    }

    memcpy(conn->write_buffer, reply.data, (size_t)reply.len);
    conn->write_buffer_len = reply.len;
    conn->write_offset = 0;
    epoll_mod(conn->fd, EPOLLOUT, conn);
  }
}
```

**④ 事件循环**：用 `fd == -1` 的哨兵连接识别 eventfd 门铃，并在错误分支里区分「能否立刻释放」：

```c
if (conn->fd == -1) {  // 门铃：worker 有结果回来了
  handle_replies();
  continue;
}

if (ev & EPOLLIN) {
  conn->read_cb(conn->fd, conn);
} else if (ev & EPOLLOUT) {
  conn->write_cb(conn->fd, conn);
} else if (ev & (EPOLLERR | EPOLLHUP)) {
  if (conn->in_flight) {
    /* 任务还在 worker 手里，不能现在 free：摘掉 fd，等结果回来再释放 */
    epoll_ctl(g_epoll_fd, EPOLL_CTL_DEL, conn->fd, NULL);
    conn->close_pending = 1;
  } else {
    connection_free(conn);
  }
}
```

`main` 里创建 eventfd、启动 4 个 worker，再把这个 eventfd 注册到 epoll 上，`data.ptr` 指向 `connection_new(-1)` 造出来的哨兵连接：

```c
g_reply_eventfd = eventfd(0, EFD_NONBLOCK);
connection_t *notify_conn = connection_new(-1);  // fd = -1 作为门铃哨兵
epoll_add(g_reply_eventfd, EPOLLIN, notify_conn);
```

## 跑起来看看

编译运行（`-pthread` 不能少）：

```bash
gcc -Wall -Wextra -Werror -O2 -pthread -o single_reactor-multi_thread single_reactor-multi_thread.c
./single_reactor-multi_thread
```

用 Python 连发 6 次 `hello reactor i`，服务端日志：

```text
[worker 0] started, tid=125513750279872
[worker 1] started, tid=125513741887168
[worker 2] started, tid=125513733494464
[worker 3] started, tid=125513725101760
Single-Reactor multi-thread server listening on 8080, 4 workers
[reactor] accepted fd=6 from 127.0.0.1:49252
[reactor] recv fd=6: hello reactor 0
[worker 0] computed fd=6: hello reactor 0
[reactor] got reply fd=6: HELLO REACTOR 0
[reactor] sent fd=6: HELLO REACTOR 0
[reactor] client closed fd=6
[reactor] accepted fd=6 from 127.0.0.1:49258
[reactor] recv fd=6: hello reactor 1
[worker 1] computed fd=6: hello reactor 1
[reactor] got reply fd=6: HELLO REACTOR 1
[reactor] sent fd=6: HELLO REACTOR 1
[reactor] client closed fd=6
...
```

几个观察：

- **`recv` / `got reply` / `sent` / `client closed` 全部带 `[reactor]` 前缀**：socket 的读写和连接释放只发生在 Reactor 线程；worker 只有 `[worker i] computed` 一条日志，打印的是任务里的 `fd` 和数据副本。
- **worker 编号按 0 → 1 → 2 → 3 → 0 → 1 轮转，但不是固定绑定**：4 个 worker 睡在同一个条件变量上，谁先被唤醒谁拿任务，连接不会固定归属某个 worker。
- **回显变成了大写**：客户端发 `hello reactor 0`，收到 `HELLO REACTOR 0`，说明数据确实走完了「Reactor 读 → worker 算 → Reactor 写」整条链路。
- **fd 一直是 6**：epoll 占 3、eventfd 占 4、监听 fd 是 5，所以第一个客户端连接是 6；关闭后 fd 号被立刻复用，下一个连接还是 6。
- 进程里确实有 5 个线程（主线程 + 4 个 worker），`ps -T -p <pid>` 能看到 5 个 SPID。

用 `strace -f` 抓一个客户端发 `hi` 再关闭的完整过程，只看 Reactor 线程（tid 3462017）：

```text
3462017 epoll_wait(3, [{events=EPOLLIN, data={u64=...}}], 64, -1) = 1
3462017 epoll_ctl(3, EPOLL_CTL_ADD, 6, {events=EPOLLIN, ...}) = 0   ← 接入新连接
3462017 read(6, "hi", 1024)             = 2
3462017 epoll_ctl(3, EPOLL_CTL_MOD, 6, {events=0, ...}) = 0         ← 派发任务，摘掉 EPOLLIN
3462017 epoll_wait(3, [{events=EPOLLIN, data={u64=eventfd}}], ...) = 1  ← 门铃响
3462017 epoll_ctl(3, EPOLL_CTL_MOD, 6, {events=EPOLLOUT, ...}) = 0
3462017 write(6, "HI", 2)               = 2
3462017 epoll_ctl(3, EPOLL_CTL_MOD, 6, {events=EPOLLIN, ...}) = 0
3462017 read(6, "", 1024)               = 0
3462017 close(6)                        = 0
```

`read`、`write`、`close` 全在同一个 tid 上；另外 4 个 worker 线程在这条 trace 里只出现 `futex` / 条件变量的等待与唤醒，没有任何一条 socket 相关的系统调用。

回归测试覆盖了小包、200KB 大包、12 个并发连接（每个 20 次往返）和 20 次 RST 强制关闭，全部通过。RST 测试时日志里能看到这一行：

```text
[reactor] fd=6 closed while processing, drop reply
```

说明 `close_pending` 的延迟释放路径确实被走到了。

## 这个模型的边界

- **优点**：IO 逻辑依然简单——只有一个 epoll、所有 socket 操作都在一个线程里，不需要考虑多线程读写连接；业务计算可以吃满多个核，Reactor 线程不会被慢计算卡住。
- **代价**：IO 仍然是单线程的；每个请求的数据要在 Reactor 和 worker 之间拷贝两次、过两道队列。如果瓶颈在 IO 本身（连接数很多、收发非常频繁），加再多业务线程也没用。
- **适合**：业务计算重、IO 压力不大的场景，比如协议解析、加解密、规则计算这类「读进来算一算再回去」的服务。如果业务里有阻塞的磁盘 IO 或慢查询，线程池大小要按阻塞比例单独评估。

## 小结

- **模型 ②（单 Reactor 多线程）**：一个 Reactor 线程管全部 IO，worker 只算不碰 socket，结果靠 `reply_queue` + `eventfd` 投递回 Reactor 线程。
- **eventfd 是跨线程唤醒的标准零件**：计数器累加不丢唤醒，使用时记住「先入队，再敲门」和「一次读干净」。
- **两个容易漏掉的状态**：`in_flight` 让同一连接同时只有一个任务在飞，顺带形成背压；`close_pending` 处理「任务在飞时连接出错」，避免 use-after-free 和 fd 复用误写。

下一篇：IO 本身成为瓶颈时，怎么把 `accept` 和读写也拆到多个线程——主从 Reactor 多线程。

---

代码地址：<https://github.com/foolwei-code/netWorking-Tutorial/tree/main/netWorking-Programming/Reactor>
