+++
date = '2026-12-15T20:29:00+08:00'
draft = false
title = 'Reactor 模式（二）：单 Reactor 多线程与主从 Reactor'
summary = '单线程 Reactor 只有一个核，一个慢操作就卡住所有连接。把「读数据」和「处理数据」拆到不同线程，就有了单 Reactor 多线程；把 accept 和读写也拆开、每个线程各自持有 epoll，就有了主从 Reactor。中间绕不开的零件是 eventfd：epoll_wait 等不了内存队列，得有人按门铃'
weight = 5
+++

## 单线程 Reactor 的天花板

上一篇的 Reactor1 跑得挺好，但它有两个绕不过去的限制：

1. **只能用上一个核。** 一个事件循环线程，4 核机器上另外 3 个核闲着。
2. **一个慢操作卡住所有连接。** 哪怕只有一个回调里做了 100ms 的计算，其他所有连接都得等这 100ms。

解决思路有两条，对应两种模型：

- **单 Reactor 多线程**：Reactor 线程还是那一个，负责全部 IO；把「处理数据」丢给业务线程池。IO 仍然串行，但计算并行了。
- **主从 Reactor（多 Reactor 多线程）**：连 IO 也拆开。Main Reactor 只 `accept`，新连接按轮询分给 N 个 Sub Reactor，每个 Sub Reactor 有自己的线程和 epoll，负责一批连接的读写。

先看 ②，再看 ③。

## 模型 ②：单 Reactor 多线程

结构是「1 个 Reactor 线程 + N 个业务线程」：

- **Reactor 线程**：持有唯一的 epoll，负责 `accept`、`read`、`write`，以及事件分发。
- **业务线程池**：只做计算（解码、查库、算结果……），**不碰任何 socket，也不碰 epoll**。
- 算完的结果通过线程安全的任务队列投递回 Reactor 线程，由 Reactor 线程填进 `write_buffer`、打开 `EPOLLOUT`、写回客户端。

为什么 worker 不能直接 `write` 那个 socket？因为一个连接的读写状态（`write_offset`、当前注册的是 `EPOLLIN` 还是 `EPOLLOUT`、连接有没有被关闭）都归 Reactor 线程管。如果 worker 线程也去 `write`、去 `epoll_mod`，就要和 Reactor 线程竞争同一个连接对象；更糟的是 Reactor 线程刚把连接 `close` 掉，fd 号立刻被新连接复用，worker 的 `write` 就写到了别人身上。所以规矩是：**一个连接只归一个线程，别的线程想回数据，只能把结果投递回来。**

结构示意（仓库没有单独实现 ②，这里用伪代码说清它的样子）：

```c
/* 模型②：单 Reactor 多线程 —— 只有 Reactor 线程碰 epoll 和 socket */
Reactor 线程:
  while (1) {
    n = epoll_wait(epoll_fd, events, ...);
    for (每个就绪事件 ev) {
      if (ev 是 eventfd 可读) {            // worker 算完了
        drain(eventfd);
        while (pop(reply_queue, &reply)) { // 取出结果
          fill write_buffer; epoll_mod(fd, EPOLLOUT);
        }
      } else if (ev & EPOLLIN)  { read(fd) → 打包成 task → push(compute_queue); }
        else if (ev & EPOLLOUT) { write(fd) → 写完切回 EPOLLIN; }
    }
  }

业务线程 (×N):
  while (1) {
    task = pop(compute_queue);   // 没任务就睡在条件变量/信号量上
    result = do_business(task);  // 只算，不碰 socket
    push(reply_queue, result);
    write(reactor_eventfd, 1);   // 叫醒 Reactor 线程
  }
```

注意 Reactor 线程也会 `epoll_wait` 等一个 `eventfd`——和接下来要讲的主从模型是同一个零件。

## epoll_wait 等不了内存队列：eventfd 来按门铃

跨线程投递有一个绕不开的问题：**Reactor 线程 / worker 线程正阻塞在 `epoll_wait` 上，另一个线程往内存队列里塞了东西，怎么把它叫醒？** 内存队列不是 fd，`epoll_wait` 不会因为队列非空就返回。

答案是用 `eventfd` 当门铃：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215202614756.png)

`eventfd(0, EFD_NONBLOCK)` 返回一个 fd，内核里对应一个 64 位无符号计数器：

- `write(fd, &one, 8)`：计数器加 1（`one = 1`）；
- `read(fd, &val, 8)`：读走当前计数并**清零**，fd 变为不可读；
- 计数器大于 0 时 fd 可读，所以能被 `epoll` 监听。

它比 pipe 省事：只需要一个 fd，不用管读端写端；而且**计数是累加的**——主线程连续投递 3 个连接、写了 3 次，worker 一次 `read` 就能全部清零，不会丢唤醒。

有两个顺序问题必须说清：

1. **先入队，再 `write(eventfd)`。** 如果反过来先敲门再入队，可能 worker 被叫醒、清掉计数、发现队列是空的又回去睡，然后主线程才把 fd 入队——这个连接就永远没人接了。
2. **worker 侧先 `read` 清空计数，再把队列一次取完。** 之后主线程再入队的连接只有两种结局：要么被这轮循环取走，要么主线程的 `write` 让计数器重新可读，下一轮 `epoll_wait` 立刻返回。两种都不会丢。

## 主从 Reactor：把 accept 也拆出去

模型 ② 里 IO 还是单线程的。如果瓶颈在 IO 本身（大量连接、频繁收发），就把 IO 也分给多个线程：

- **Main Reactor**：主线程，只监听监听 socket，负责 `accept`。拿到 `client_fd` 后按 round-robin 选一个 Sub Reactor，把 fd 投递给它。
- **Sub Reactors**：N 个线程，各自有独立的 epoll 和任务队列，接管分给自己的连接，处理读写和业务。

每个连接从被接管那一刻起就只属于一个 Sub Reactor：它的 `EPOLLIN`/`EPOLLOUT` 切换、读写、关闭，全在这个线程里完成。**所以 IO 路径上完全不需要锁**；唯一要加锁的地方是「主线程把新 fd 放进 Sub Reactor 的队列」这个低频动作。

### 一个需要纠正的注释：Reactor2 其实是主从模型

仓库里 `Reactor2.c` 原来的文件头写的是「单 Reactor 多线程模型」，但看代码：每个 worker 线程都 `epoll_create1(0)` 创建了自己的 epoll，并在 `worker_thread` 里 `epoll_wait(worker->epoll_fd, ...)`；监听 socket 只注册在主线程的 `g_epoll_fd` 上。**这已经是「主从 Reactor / 多 Reactor 多线程」了**，不是模型 ②。模型 ② 的关键特征是「只有一个 epoll，worker 只算不碰 IO」。

我把注释和启动日志都改成了「主从 Reactor 多线程模型」，这样三份代码和三种模型的对应关系才不混乱：

| 文件 | 原注释 | 实际结构 | 修正后 |
| --- | --- | --- | --- |
| `Reactor1.c` | 单线程单 Reactor | 单线程单 Reactor | 不变 |
| `Reactor2.c` | 单 Reactor 多线程 | 主从 Reactor（每 worker 独立 epoll） | 改为主从 Reactor 多线程 |
| `Reactor3.c` | 主从 Reactor（muduo 风格） | 主从 Reactor 的重构版 | 不变 |

## Reactor2 的关键设计

看完整代码前，先抓住三个点：

1. **`worker_t`**：`id`、私有的 `epoll_fd`、线程 `tid`、用来被唤醒的 `notify_fd`（eventfd）。
2. **`task_queue_t g_task_queues[4]`**：每个 worker 一个环形队列，`pthread_mutex_t` 保护 `push`/`pop`。主线程 `g_next_worker++ % WORKER_COUNT` 轮询选 worker。
3. **wakeup 事件怎么识别**：worker 线程在栈上放一个 `connection_t notify_conn`，把它的 `fd` 设为 `-1`，作为 `data.ptr` 注册到自己的 epoll 上。事件循环里 `if (conn->fd == -1)` 就知道「门铃响了」，去 drain eventfd、取队列、接管新连接。

主线程 `accept_callback` 的核心只有几行：

```c
int idx = g_next_worker++ % WORKER_COUNT;
task_queue_push(&g_task_queues[idx], client_fd);
uint64_t one = 1;
write(g_workers[idx].notify_fd, &one, sizeof(one));
```

**先入队，再敲门**——就是前面说的顺序。

## 完整代码

修正后的 `Reactor2.c`。修正点：注释与日志里的模型名；`read`/`write` 处理 `EINTR`；`write_offset` 处理部分写；事件分发 `else if` + `EPOLLERR|EPOLLHUP` 释放；`epoll_add` 返回值检查；`main(void)` 等（完整清单见第三篇）。

```c
/*
 * 主从 Reactor 多线程模型（多 Reactor 多线程）
 *  - Main Reactor  : 主线程，只负责 accept 新连接
 *  - Sub Reactors  : WORKER_COUNT 个 worker 线程，各自拥有独立 epoll，
 *                    处理已连接 socket 的读写
 *  - 主线程通过「任务队列 + eventfd」把新连接投递给某个 worker
 */
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/epoll.h>
#include <sys/eventfd.h>
#include <sys/socket.h>
#include <unistd.h>

#define SERVER_PORT 8080
#define BUFFER_SIZE 1024
#define WORKER_COUNT 4
#define QUEUE_SIZE 1024
#define MAX_EVENTS 64

typedef struct connection connection_t;
typedef void (*handler_t)(int fd, connection_t *conn);

struct worker;
typedef struct worker worker_t;

/* ---------- 连接对象 ---------- */
struct connection {
  int fd;
  int is_listening;  /* 是否是监听套接字 */
  char read_buffer[BUFFER_SIZE];
  char write_buffer[BUFFER_SIZE];
  int read_buffer_len;
  int write_buffer_len;
  int write_offset;  /* 已经写出去多少字节（处理部分写） */
  handler_t read_cb;
  handler_t write_cb;
  handler_t accept_cb;
  worker_t *owner; /* 归属的 worker，主 Reactor 上的连接为 NULL */
};

/* ---------- Worker ---------- */
struct worker {
  int id;
  int epoll_fd;  /* 该 worker 私有的 epoll */
  pthread_t tid;
  int notify_fd; /* eventfd，主线程投递新 fd 后唤醒 worker */
};

/* ---------- 任务队列：存放待 worker 接管的新连接 fd ---------- */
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

static int g_epoll_fd = -1; /* 主 Reactor 的 epoll */

/* ---------- 任务队列实现 ---------- */
static void task_queue_init(task_queue_t *q) {
  q->head = q->tail = q->count = 0;
  pthread_mutex_init(&q->lock, NULL);
}

static int task_queue_push(task_queue_t *q, int fd) {
  pthread_mutex_lock(&q->lock);
  if (q->count >= QUEUE_SIZE) {
    pthread_mutex_unlock(&q->lock);
    return -1;
  }
  q->fd[q->tail] = fd;
  q->tail = (q->tail + 1) % QUEUE_SIZE;
  q->count++;
  pthread_mutex_unlock(&q->lock);
  return 0;
}

static int task_queue_pop(task_queue_t *q, int *fd) {
  pthread_mutex_lock(&q->lock);
  if (q->count == 0) {
    pthread_mutex_unlock(&q->lock);
    return -1;
  }
  *fd = q->fd[q->head];
  q->head = (q->head + 1) % QUEUE_SIZE;
  q->count--;
  pthread_mutex_unlock(&q->lock);
  return 0;
}

/* ---------- epoll 辅助 ---------- */
static int epoll_add(int epoll_fd, int fd, uint32_t events, void *ptr) {
  struct epoll_event ev;
  bzero(&ev, sizeof(ev));
  ev.events = events;
  ev.data.ptr = ptr;
  return epoll_ctl(epoll_fd, EPOLL_CTL_ADD, fd, &ev);
}

static int epoll_mod(int epoll_fd, int fd, uint32_t events, void *ptr) {
  struct epoll_event ev;
  bzero(&ev, sizeof(ev));
  ev.events = events;
  ev.data.ptr = ptr;
  return epoll_ctl(epoll_fd, EPOLL_CTL_MOD, fd, &ev);
}

static void set_nonblocking(int fd) {
  int flags = fcntl(fd, F_GETFL, 0);
  if (flags == -1) return;
  fcntl(fd, F_SETFL, flags | O_NONBLOCK);
}

/* 该连接注册在哪个 epoll 上：worker 连接用 worker 自己的 epoll，否则用主 epoll */
static int conn_epoll_fd(connection_t *conn) {
  return conn->owner ? conn->owner->epoll_fd : g_epoll_fd;
}

/* ---------- 连接生命周期 ---------- */
static connection_t *connection_new(int fd) {
  connection_t *conn = (connection_t *)calloc(1, sizeof(connection_t));
  if (!conn) return NULL;
  conn->fd = fd;
  return conn;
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

/* ---------- 连接回调 ---------- */
static void read_callback(int fd, connection_t *conn) {
  if (conn->is_listening) {
    conn->accept_cb(fd, conn);
    return;
  }

  ssize_t n = read(fd, conn->read_buffer, BUFFER_SIZE);
  if (n < 0) {
    if (errno == EAGAIN || errno == EWOULDBLOCK) return;
    if (errno == EINTR) return;
    perror("read");
    connection_free(conn);
    return;
  }
  if (n == 0) {
    printf("[worker %d] client closed fd=%d\n", conn->owner->id, fd);
    connection_free(conn);
    return;
  }

  conn->read_buffer_len = (int)n;
  printf("[worker %d] recv fd=%d: %.*s\n", conn->owner->id, fd, (int)n,
         conn->read_buffer);

  /* echo 回去：填好写缓冲区，把关心的事件切到 EPOLLOUT */
  memcpy(conn->write_buffer, conn->read_buffer, (size_t)n);
  conn->write_buffer_len = (int)n;
  conn->write_offset = 0;
  epoll_mod(conn_epoll_fd(conn), fd, EPOLLOUT, conn);
}

static void write_callback(int fd, connection_t *conn) {
  ssize_t n = write(fd, conn->write_buffer + conn->write_offset,
                    conn->write_buffer_len - conn->write_offset);
  if (n < 0) {
    if (errno == EAGAIN || errno == EWOULDBLOCK) return;
    if (errno == EINTR) return;
    perror("write");
    connection_free(conn);
    return;
  }
  conn->write_offset += (int)n;
  if (conn->write_offset < conn->write_buffer_len) return;  /* 还没写完 */

  printf("[worker %d] sent fd=%d: %.*s\n", conn->owner->id, fd,
         conn->write_buffer_len, conn->write_buffer);
  conn->write_buffer_len = 0;
  conn->write_offset = 0;
  epoll_mod(conn_epoll_fd(conn), fd, EPOLLIN, conn);
}

/* 主 Reactor：accept 后 round-robin 投递给某个 worker */
static void accept_callback(int fd, connection_t *conn) {
  (void)conn;
  while (1) {
    struct sockaddr_in client_addr;
    socklen_t client_len = sizeof(client_addr);
    int client_fd = accept(fd, (struct sockaddr *)&client_addr, &client_len);
    if (client_fd == -1) {
      if (errno == EAGAIN || errno == EWOULDBLOCK) break;
      if (errno == EINTR) continue;
      perror("accept");
      break;
    }
    set_nonblocking(client_fd);

    int idx = g_next_worker++ % WORKER_COUNT;
    if (task_queue_push(&g_task_queues[idx], client_fd) != 0) {
      fprintf(stderr, "worker %d queue full, drop fd=%d\n", idx, client_fd);
      close(client_fd);
      continue;
    }

    /* 唤醒对应 worker，让它接管这个新连接 */
    uint64_t one = 1;
    ssize_t n = write(g_workers[idx].notify_fd, &one, sizeof(one));
    (void)n;

    printf("[main] accepted fd=%d from %s:%d -> worker %d\n", client_fd,
           inet_ntoa(client_addr.sin_addr), ntohs(client_addr.sin_port), idx);
  }
}

/* ---------- Worker 线程 ---------- */
static void *worker_thread(void *arg) {
  worker_t *worker = (worker_t *)arg;
  printf("[worker %d] started, tid=%lu\n", worker->id,
         (unsigned long)pthread_self());

  /* 用栈上对象标识 wakeup 事件（fd = -1），注册到自己的 epoll */
  connection_t notify_conn;
  memset(&notify_conn, 0, sizeof(notify_conn));
  notify_conn.fd = -1;
  notify_conn.owner = worker;
  epoll_add(worker->epoll_fd, worker->notify_fd, EPOLLIN, &notify_conn);

  struct epoll_event events[MAX_EVENTS];
  while (1) {
    int n = epoll_wait(worker->epoll_fd, events, MAX_EVENTS, -1);
    if (n < 0) {
      if (errno == EINTR) continue;
      perror("epoll_wait");
      break;
    }

    for (int i = 0; i < n; i++) {
      connection_t *conn = (connection_t *)events[i].data.ptr;
      if (!conn) continue;
      uint32_t ev = events[i].events;

      /* wakeup 事件：drain eventfd 并接管队列中的新连接 */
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

      if (ev & EPOLLIN) {
        conn->read_cb(conn->fd, conn);
      } else if (ev & EPOLLOUT) {
        conn->write_cb(conn->fd, conn);
      } else if (ev & (EPOLLERR | EPOLLHUP)) {
        connection_free(conn);
      }
    }
  }
  return NULL;
}

int main(void) {
  /* 1. 初始化 worker 线程池 */
  for (int i = 0; i < WORKER_COUNT; i++) {
    worker_t *w = &g_workers[i];
    w->id = i;
    w->epoll_fd = epoll_create1(0);
    if (w->epoll_fd == -1) {
      perror("epoll_create1");
      return -1;
    }
    w->notify_fd = eventfd(0, EFD_NONBLOCK);
    if (w->notify_fd == -1) {
      perror("eventfd");
      return -1;
    }
    task_queue_init(&g_task_queues[i]);
    if (pthread_create(&w->tid, NULL, worker_thread, w) != 0) {
      perror("pthread_create");
      return -1;
    }
  }

  /* 2. 主 Reactor 的 epoll */
  g_epoll_fd = epoll_create1(0);
  if (g_epoll_fd == -1) {
    perror("epoll_create1");
    return -1;
  }

  /* 3. 创建监听 socket（非阻塞） */
  int server_fd = socket(AF_INET, SOCK_STREAM, 0);
  if (server_fd == -1) {
    perror("socket");
    return -1;
  }

  int opt = 1;
  if (setsockopt(server_fd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt)) == -1) {
    perror("setsockopt");
    return -1;
  }
  set_nonblocking(server_fd);

  struct sockaddr_in server_addr;
  bzero(&server_addr, sizeof(server_addr));
  server_addr.sin_family = AF_INET;
  server_addr.sin_addr.s_addr = htonl(INADDR_ANY);
  server_addr.sin_port = htons(SERVER_PORT);

  if (bind(server_fd, (struct sockaddr *)&server_addr, sizeof(server_addr)) == -1) {
    perror("bind");
    return -1;
  }
  if (listen(server_fd, SOMAXCONN) == -1) {
    perror("listen");
    return -1;
  }

  /* 4. 注册监听 socket */
  connection_t *server_conn = connection_new(server_fd);
  if (!server_conn) {
    perror("connection_new");
    return -1;
  }
  server_conn->is_listening = 1;
  server_conn->read_cb = read_callback;
  server_conn->accept_cb = accept_callback;
  epoll_add(g_epoll_fd, server_fd, EPOLLIN, server_conn);

  printf("Main-Sub Reactor server listening on %d, %d workers\n", SERVER_PORT,
         WORKER_COUNT);

  /* 5. 主循环：只处理监听 fd */
  struct epoll_event events[MAX_EVENTS];
  while (1) {
    int n = epoll_wait(g_epoll_fd, events, MAX_EVENTS, -1);
    if (n < 0) {
      if (errno == EINTR) continue;
      perror("epoll_wait");
      break;
    }
    for (int i = 0; i < n; i++) {
      connection_t *conn = (connection_t *)events[i].data.ptr;
      if (events[i].events & EPOLLIN) conn->read_cb(conn->fd, conn);
    }
  }

  close(server_fd);
  close(g_epoll_fd);
  return 0;
}
```

## 跑起来看看

连发 6 个连接，服务端日志（用 `stdbuf -oL` 让 stdout 行缓冲，重定向到文件也能实时看到）：

```text
[worker 0] started, tid=130670825305792
[worker 2] started, tid=130670688990912
[worker 1] started, tid=130670816913088
[worker 3] started, tid=130670808520384
Main-Sub Reactor server listening on 8080, 4 workers
[main] accepted fd=13 from 127.0.0.1:54662 -> worker 0
[worker 0] adopted fd=13
[worker 0] recv fd=13: hello reactor 0
[worker 0] sent fd=13: hello reactor 0
[worker 0] client closed fd=13
[main] accepted fd=13 from 127.0.0.1:54664 -> worker 1
[worker 1] adopted fd=13
...
[main] accepted fd=13 from 127.0.0.1:54684 -> worker 0
[main] accepted fd=13 from 127.0.0.1:54700 -> worker 1
```

几个观察：

- **连接按 0 → 1 → 2 → 3 → 0 → 1 轮询分配**，和 `g_next_worker++ % 4` 对得上。
- **`adopted` 是 worker 线程打印的**：`[main] accepted` 之后，主线程只负责入队和敲门，真正的 `epoll_add` 发生在 worker 线程里。
- **fd 一直是 13**：和 Reactor1 一样，连接关闭后 fd 号被立刻复用。这也解释了为什么不能让两个线程同时持有一个连接的读写权——fd 号复用之后，你以为在写旧连接，其实写到了新连接上。
- 进程里确实有 5 个线程（主线程 + 4 个 worker），`ps -T -p <pid>` 能看到 5 个 SPID。

`Reactor2` 的「每个 worker 一个全局队列数组下标对齐」的写法能用，但读起来有点别扭：`g_workers[i]` 和 `g_task_queues[i]` 靠下标关联，`worker_thread` 里还要用 `worker->id` 反查队列。这就是下一篇 `Reactor3` 要重构的地方。

## 小结

- **模型 ②（单 Reactor 多线程）**：一个 Reactor 线程管全部 IO，worker 只算不碰 socket，结果靠任务队列 + eventfd 投递回 Reactor 线程。适合业务计算重、IO 压力不大的场景。
- **模型 ③（主从 Reactor）**：Main Reactor 只 accept，Sub Reactor 各自持有 epoll 和连接；连接只归一个线程，IO 路径无锁，锁只出现在投递新连接时。
- **eventfd 是跨线程唤醒的标准零件**：计数器累加不丢唤醒，使用时记住「先入队，再敲门」。
- 仓库的 `Reactor2.c` 原注释写错了模型，已改正为主从 Reactor。

下一篇看 `Reactor3.c`：把散落的队列、锁、eventfd 收进一个 `sub_reactor_t`，再对比三种模型的取舍，并整理三份代码的修正清单。

---

代码地址：<https://github.com/foolwei-code/netWorking-Tutorial/tree/main/netWorking-Programming>
