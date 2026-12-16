+++
date = '2026-12-15T20:30:00+08:00'
draft = false
title = 'Reactor 模式（三）：主从 Reactor 多线程'
summary = '单 Reactor 多线程把计算并行了，但 IO 仍然是一个线程。把 accept 和读写也拆开：Main Reactor 只负责接入，按轮询把新连接交给 N 个各自持有 epoll 的 Sub Reactor，连接从被接管起就只归一个线程。跨线程只需要「任务队列 + eventfd」这一套，锁只出现在投递新连接的一瞬间'
weight = 6
+++

## 模型 ② 留下的问题

上一篇的 `single_reactor-multi_thread.c` 把业务计算分给了线程池，但 IO 还是那个唯一的 Reactor 线程在干：所有连接的 `accept`、`read`、`write`、`epoll_ctl` 都挤在一个线程里。业务计算再快，IO 线程忙不过来时吞吐也上不去。

这一篇的 **模型 ③（多 Reactor 多线程，也叫主从 Reactor）** 把 IO 也拆开：

- **Main Reactor**：主线程，只监听监听 socket，负责 `accept`。拿到 `client_fd` 后按 round-robin 选一个 Sub Reactor，把 fd 投递给它。
- **Sub Reactors**：N 个线程，各自有独立的 epoll 和任务队列，接管分给自己的连接，处理读写和业务。

## 主从结构：连接归属是核心

- **Main Reactor** 只碰监听 fd：`accept` 出新连接，设非阻塞，入队，然后 `write(eventfd)` 按门铃。
- **Sub Reactor** 从自己的队列里取出新 fd，创建 `connection_t`，注册到**自己的 epoll** 上。从这一刻起，这个连接只属于这个线程：它的 `EPOLLIN` / `EPOLLOUT` 切换、读写、关闭，全在这个线程里完成。

所以 **IO 路径上完全不需要锁**；唯一要加锁的地方是「主线程把新 fd 放进 Sub Reactor 的队列」这个低频动作。**一个连接只归一个线程**，就不会出现两个线程同时读写同一个 fd、或者连接关闭后 fd 号被复用导致写错对象的问题。

还有两个「不要」：

- **主线程 `accept` 后不再碰这个 fd。** 它只负责入队和敲门；注册 epoll、读、写、关都在 Sub Reactor 线程里。
- **只让 Main Reactor 调 `accept`。** 多个线程都去 `accept` 同一个监听 fd 会变成「惊群」，还要处理锁和负载均衡，没必要。

## eventfd：跨线程唤醒的标准零件

主从模型跨线程投递的是「新连接 fd」，同样绕不开那个问题：**worker 线程正阻塞在自己的 `epoll_wait` 上，主线程往队列里塞了 fd，怎么把它叫醒？** 内存队列不是 fd，叫不醒 `epoll_wait`。

答案还是 `eventfd`：`eventfd(0, EFD_NONBLOCK)` 返回一个对应 64 位计数器的 fd，`write` 加 1、`read` 清零，计数器大于 0 时可读、能被 epoll 监听。它比 pipe 省事，而且计数累加——主线程连续投递 3 个连接、写了 3 次，worker 一次 `read` 就能全部清零，不会丢唤醒。详细原理和「计数累加」的好处见上一篇，这里只强调两个顺序：

1. **先入队，再 `write(eventfd)`。** 反过来可能 worker 被叫醒、清掉计数、发现队列是空的又回去睡，然后主线程才把 fd 入队——这个连接就永远没人接了。
2. **worker 侧先 `read` 清空计数，再把队列一次取完。** 之后主线程再入队的连接只有两种结局：要么被这轮循环取走，要么主线程的 `write` 让计数器重新可读，下一轮 `epoll_wait` 立刻返回。两种都不会丢。

这份实现里，每个 worker 用栈上的一个 `connection_t notify_conn` 来标识 wakeup 事件：把它的 `fd` 设为 `-1`，`owner` 设为 `worker`，作为 `data.ptr` 注册到自己的 epoll 上。事件循环里 `if (conn->fd == -1)` 就知道「门铃响了」。

## `main_sub-reactor.c` 的关键设计

完整代码在 [`Reactor/main_sub-reactor.c`](https://github.com/foolwei-code/netWorking-Tutorial/blob/main/netWorking-Programming/Reactor/main_sub-reactor.c)。看完整代码前，先抓住三个点：

**① `worker_t` 和任务队列**：每个 worker 有自己的 `epoll_fd` 和 `notify_fd`；每个 worker 配一个环形队列，用互斥锁保护 `push` / `pop`：

```c
struct worker {
  int id;
  int epoll_fd;      /* 该 worker 私有的 epoll */
  pthread_t tid;
  int notify_fd;     /* eventfd，主线程投递新 fd 后唤醒 worker */
};

typedef struct task_queue {
  int fd[QUEUE_SIZE];
  int head;
  int tail;
  int count;
  pthread_mutex_t lock;
} task_queue_t;

static worker_t g_workers[WORKER_COUNT];
static task_queue_t g_task_queues[WORKER_COUNT];
static int g_next_worker = 0; /* round-robin 选择下一个 worker */
```

**② 连接归属**：`connection_t` 里有一个 `owner` 指针，主 Reactor 上的监听连接为 `NULL`，worker 接管的连接指向对应 worker。连接注册在哪个 epoll、关闭时从哪个 epoll 摘除，都由它决定：

```c
struct connection {
  ...
  worker_t *owner;  /* 归属的 worker，主 Reactor 上的连接为 NULL */
};

static int conn_epoll_fd(connection_t *conn) {
  return conn->owner ? conn->owner->epoll_fd : g_epoll_fd;
}

static void connection_free(connection_t *conn) {
  if (!conn) return;
  if (conn->fd >= 0) {
    epoll_ctl(conn_epoll_fd(conn), EPOLL_CTL_DEL, conn->fd, NULL);
    close(conn->fd);
    conn->fd = -1;
  }
  free(conn);
}
```

**③ 主线程的 `accept_callback`**：`accept` 循环到 `EAGAIN`，然后轮询选 worker、入队、敲门：

```c
int idx = g_next_worker++ % WORKER_COUNT;
if (task_queue_push(&g_task_queues[idx], client_fd) != 0) {
  fprintf(stderr, "worker %d queue full, drop fd=%d\n", idx, client_fd);
  close(client_fd);
  continue;
}

/* 先入队，再敲门：唤醒对应 worker，让它接管这个新连接 */
uint64_t one = 1;
ssize_t n = write(g_workers[idx].notify_fd, &one, sizeof(one));
(void)n;

printf("[main] accepted fd=%d from %s:%d -> worker %d\n", client_fd,
       inet_ntoa(client_addr.sin_addr), ntohs(client_addr.sin_port), idx);
```

**④ worker 线程的门铃分支**：读干净 eventfd，把队列一次取完，逐个建连接、注册 epoll、设置回调：

```c
if (conn->fd == -1) {
  uint64_t val;
  while (read(worker->notify_fd, &val, sizeof(val)) > 0) {
    /* drain */
  }

  int new_fd;
  while (task_queue_pop(&g_task_queues[worker->id], &new_fd) == 0) {
    connection_t *c = connection_new(new_fd);
    if (!c) {
      close(new_fd);
      continue;
    }
    c->owner = worker;
    c->read_cb = read_callback;
    c->write_cb = write_callback;
    c->accept_cb = NULL;
    if (epoll_add(worker->epoll_fd, new_fd, EPOLLIN, c) == -1) {
      perror("epoll_add");
      connection_free(c);
      continue;
    }
    printf("[worker %d] adopted fd=%d\n", worker->id, new_fd);
  }
  continue;
}
```

这里的 `read_callback` 被主线程和 worker 共用，靠 `is_listening` 分支区分：监听连接转给 `accept_callback`，普通连接按回显处理。这样写能跑，但 `connection_t` 里每个 worker 连接都背着永远用不到的 `is_listening` 和 `accept_cb`，主线程和 worker 的队列也靠两个全局数组下标对齐——这些别扭的地方，下一篇会收进一个 `sub_reactor_t` 里重构掉。

## 跑起来看看

编译运行：

```bash
gcc -Wall -Wextra -Werror -O2 -pthread -o main_sub-reactor main_sub-reactor.c
./main_sub-reactor
```

连发 6 个连接，服务端日志（用 `stdbuf -oL` 让 stdout 行缓冲，重定向到文件也能实时看到）：

```text
[worker 0] started, tid=136221139400384
[worker 2] started, tid=136220986308288
[worker 1] started, tid=136221131007680
[worker 3] started, tid=136221122614976
Main-Sub Reactor server listening on 8080, 4 workers
[main] accepted fd=13 from 127.0.0.1:52744 -> worker 0
[worker 0] adopted fd=13
[worker 0] recv fd=13: hello reactor 0
[worker 0] sent fd=13: hello reactor 0
[worker 0] client closed fd=13
[main] accepted fd=13 from 127.0.0.1:52760 -> worker 1
[worker 1] adopted fd=13
[worker 1] recv fd=13: hello reactor 1
[worker 1] sent fd=13: hello reactor 1
[worker 1] client closed fd=13
[main] accepted fd=13 from 127.0.0.1:52772 -> worker 2
[worker 2] adopted fd=13
...
```

几个观察：

- **连接按 0 → 1 → 2 → 3 → 0 → 1 轮询分配**，和 `g_next_worker++ % 4` 对得上。
- **`adopted` 是 worker 线程打印的**：`[main] accepted` 之后，主线程只负责入队和敲门，真正的 `epoll_add` 发生在 worker 线程里。
- **fd 一直是 13**：4 个 worker 先创建，各自的 epoll 和 eventfd 占了 3~10；随后主 epoll 是 11、监听 fd 是 12，所以第一个客户端连接正好是 13。连接关闭后 fd 号被立刻复用，下一个连接还是 13——这也解释了为什么不能让两个线程同时持有一个连接的读写权：fd 号复用之后，你以为在写旧连接，其实写到了新连接上。
- 进程里确实有 5 个线程（主线程 + 4 个 worker），`ps -T -p <pid>` 能看到 5 个 SPID。

回归测试同样覆盖了小包、200KB 大包、12 个并发连接（每个 20 次往返）和 20 次 RST 强制关闭，全部通过。RST 时某个 worker 会打印 `write: Connection reset by peer` 并关闭那个连接，其他连接和主循环不受影响。

## 小结

- **模型 ③（主从 Reactor）**：Main Reactor 只 accept，Sub Reactor 各自持有 epoll 和连接；连接只归一个线程，IO 路径无锁，锁只出现在投递新连接时。
- **eventfd 是跨线程唤醒的标准零件**：计数器累加不丢唤醒，使用时记住「先入队，再敲门」和「一次读干净」。
- 基础版把状态摊在 `g_workers[]` / `g_task_queues[]` 两个全局数组里，靠下标对齐，读起来别扭；下一篇用 muduo 风格的 `sub_reactor_t` 把它收拢，再把三种 Reactor 模型放在一起对比。

---

代码地址：<https://github.com/foolwei-code/netWorking-Tutorial/tree/main/netWorking-Programming/Reactor>
