+++
date = '2026-12-15T20:30:00+08:00'
draft = false
title = 'Reactor 模式（三）：muduo 风格重构与三种模型对比'
summary = 'Reactor2 能跑，但 worker 和队列靠全局数组下标对齐，状态散在各处。Reactor3 把 epoll_fd、eventfd、线程 id、锁和 pending 队列全部收进一个 sub_reactor_t，并让主线程只做「入队 + 按门铃」。再用对比表收束三种 Reactor 模型，把三份代码修过的问题整理成一份踩坑清单'
weight = 6
+++

## Reactor2 哪里别扭

Reactor2 跑起来没问题，但读代码时总觉得「状态没归位」：

- `g_workers[4]` 和 `g_task_queues[4]` 是两个平行的全局数组，全靠下标 `i` 对齐；`worker_thread` 拿到 `worker` 指针，还要 `worker->id` 去找 `g_task_queues[worker->id]`。
- 队列的 `push`/`pop` 是独立函数，锁在函数里；worker 想「一次取完」还得自己写循环。
- `connection_t` 里还留着 `is_listening` 和 `accept_cb`，对 worker 连接来说永远是 0 / NULL——是给主线程的连接用的，却让每个 worker 连接也背着一个永远用不到的回调字段。
- 主线程和 worker 用同一套 `read_callback`，靠 `is_listening` 分支区分；模型 ② 如果也加进来，这个分支会更乱。

一句话：**一个 Sub Reactor 的概念被拆成了好几个全局变量。**

## Reactor3：把散落的部件收进 sub_reactor_t

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215202627490.png)

`Reactor3.c` 定义了一个自包含的结构体：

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

### 和 Reactor2 的四处不同

| 对比项 | Reactor2 | Reactor3 |
| --- | --- | --- |
| 状态组织 | `g_workers[]` + `g_task_queues[]` 两个全局数组按下标对齐 | `sub_reactor_t` 一个结构体自包含 |
| 任务队列 | 独立 `task_queue_t` 数组，push/pop 各自加锁 | 内嵌在 `sub_reactor_t` 里的 `pending_fds[]`，锁也在对象里 |
| 出队与注册 | worker 先循环 `pop`，每次 pop 加一次锁 | 循环内「加锁取一个 → 解锁 → 建连接 / 注册 epoll → 再加锁」 |
| 分发方式 | 共用 `read_callback` + `is_listening` 判断 | 主线程 `main_read_cb`、worker `read_callback` 各管各的，连接不再需要 `is_listening` |
| wakeup 标识 | 栈上 `connection_t notify_conn`，`fd = -1` | 堆上 `connection_new(-1, r)`，同样 `fd = -1`，每个 reactor 一次、不释放 |

其中第三点值得展开。Reactor3 的 `sub_reactor_handle_pending` 是这样做的（省略了 `connection_new` / `epoll_add` 的细节）：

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

还有一个小细节：Reactor2 的 `notify_conn` 放在 worker 线程的栈上，只要线程不死就有效；Reactor3 改用 `connection_new(-1, r)` 在堆上分配一个 `connection_t`，同样设 `fd = -1` 作为 wakeup 哨兵，和普通连接走完全一样的 `data.ptr` 路径，事件循环里只用一句 `if (conn->fd == -1)` 分流。这个对象每个 reactor 只分配一次、故意不释放。

主 Reactor 这边也变干净了：没有 `is_listening`，没有 `accept_cb`，监听连接的回调直接就是 `main_read_cb`：

```c
g_listen_conn = connection_new(server_fd, NULL);
g_listen_conn->read_cb = main_read_cb;
epoll_add(main_epoll_fd, server_fd, EPOLLIN, g_listen_conn);
```

**「哪个线程的 epoll 上注册的，就调哪个回调」**——分发不再靠标志位判断，而是由注册时绑定的回调决定。

## 完整代码

修正后的 `Reactor3.c`。修正点：`connection_new` 失败时的空指针检查、`EINTR`、`write_offset`、`else if` + `EPOLLERR|EPOLLHUP`、`epoll_add` 返回值检查等。

```c
/*
 * 主从 Reactor 多线程模型（Reactor2 的重构版，muduo 风格简化版）
 *  - Main Reactor : 主线程，仅 accept，将 client_fd 投递给某个 sub reactor
 *  - Sub Reactors : SUB_REACTOR_COUNT 个线程，各自 epoll，处理已连接 socket 的 IO
 *  - 每个 sub reactor 自带任务队列 + eventfd，主线程只负责入队和按门铃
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
#define SUB_REACTOR_COUNT 4
#define MAX_EVENTS 64
#define TASK_QUEUE_SIZE 256

typedef struct connection connection_t;
typedef void (*handler_t)(int, connection_t *);

struct sub_reactor;
typedef struct sub_reactor sub_reactor_t;

/* ---------- 连接对象 ---------- */
struct connection {
  int fd;
  char read_buffer[BUFFER_SIZE];
  char write_buffer[BUFFER_SIZE];
  int read_buffer_len;
  int write_buffer_len;
  int write_offset; /* 已经写出去多少字节（处理部分写） */
  handler_t read_cb;
  handler_t write_cb;
  sub_reactor_t *owner; /* 归属的 sub reactor */
};

/* ---------- 子 Reactor ---------- */
struct sub_reactor {
  int id;
  int epoll_fd;
  int wakeup_fd; /* eventfd，主线程投递新 fd 时唤醒 */
  pthread_t tid;
  pthread_mutex_t mutex; /* 保护 pending_fds 队列 */
  int pending_fds[TASK_QUEUE_SIZE];
  int pending_head, pending_tail, pending_count;
};

static sub_reactor_t g_sub_reactors[SUB_REACTOR_COUNT];
static int g_next_sub = 0;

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

/* ---------- 连接生命周期 ---------- */
static connection_t *connection_new(int fd, sub_reactor_t *owner) {
  connection_t *conn = (connection_t *)calloc(1, sizeof(connection_t));
  if (!conn) return NULL;
  conn->fd = fd;
  conn->owner = owner;
  return conn;
}

static void connection_free(connection_t *conn) {
  if (!conn) return;
  if (conn->fd >= 0) {
    if (conn->owner) epoll_ctl(conn->owner->epoll_fd, EPOLL_CTL_DEL, conn->fd, NULL);
    close(conn->fd);
    conn->fd = -1;
  }
  free(conn);
}

/* ---------- 连接回调 ---------- */
static void read_callback(int fd, connection_t *conn) {
  ssize_t n = read(fd, conn->read_buffer, BUFFER_SIZE);
  if (n < 0) {
    if (errno == EAGAIN || errno == EWOULDBLOCK) return;
    if (errno == EINTR) return;
    perror("read");
    connection_free(conn);
    return;
  }
  if (n == 0) {
    printf("[sub %d] client closed fd=%d\n", conn->owner->id, fd);
    connection_free(conn);
    return;
  }
  conn->read_buffer_len = (int)n;
  printf("[sub %d] recv fd=%d: %.*s\n", conn->owner->id, fd, (int)n,
         conn->read_buffer);

  memcpy(conn->write_buffer, conn->read_buffer, (size_t)n);
  conn->write_buffer_len = (int)n;
  conn->write_offset = 0;
  epoll_mod(conn->owner->epoll_fd, fd, EPOLLOUT, conn);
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
  if (conn->write_offset < conn->write_buffer_len) return; /* 还没写完 */

  printf("[sub %d] sent fd=%d: %.*s\n", conn->owner->id, fd,
         conn->write_buffer_len, conn->write_buffer);
  conn->write_buffer_len = 0;
  conn->write_offset = 0;
  epoll_mod(conn->owner->epoll_fd, fd, EPOLLIN, conn);
}

/* ---------- sub reactor：处理主线程投递的新连接 ---------- */
static void sub_reactor_handle_pending(sub_reactor_t *r) {
  uint64_t val;
  while (read(r->wakeup_fd, &val, sizeof(val)) > 0) {
    /* drain eventfd，把计数器清零 */
  }

  pthread_mutex_lock(&r->mutex);
  while (r->pending_count > 0) {
    int new_fd = r->pending_fds[r->pending_head];
    r->pending_head = (r->pending_head + 1) % TASK_QUEUE_SIZE;
    r->pending_count--;
    pthread_mutex_unlock(&r->mutex); /* 拿完就放锁，别让主线程等 */

    connection_t *c = connection_new(new_fd, r);
    if (!c) {
      close(new_fd);
    } else {
      c->read_cb = read_callback;
      c->write_cb = write_callback;
      if (epoll_add(r->epoll_fd, new_fd, EPOLLIN, c) == -1) {
        perror("epoll_add");
        connection_free(c);
      } else {
        printf("[sub %d] adopted fd=%d\n", r->id, new_fd);
      }
    }

    pthread_mutex_lock(&r->mutex);
  }
  pthread_mutex_unlock(&r->mutex);
}

/* ---------- sub reactor 线程入口 ---------- */
static void *sub_reactor_thread(void *arg) {
  sub_reactor_t *r = (sub_reactor_t *)arg;
  printf("[sub %d] started, tid=%lu\n", r->id, (unsigned long)pthread_self());

  /* wakeup_fd 注册到本 reactor 的 epoll 中
   * 用一个特殊 connection_t 指针标识（fd = -1 表示 wakeup） */
  connection_t *wakeup_conn = connection_new(-1, r);
  epoll_add(r->epoll_fd, r->wakeup_fd, EPOLLIN, wakeup_conn);

  struct epoll_event events[MAX_EVENTS];
  while (1) {
    int n = epoll_wait(r->epoll_fd, events, MAX_EVENTS, -1);
    if (n < 0) {
      if (errno == EINTR) continue;
      perror("epoll_wait");
      break;
    }
    for (int i = 0; i < n; i++) {
      connection_t *conn = (connection_t *)events[i].data.ptr;
      if (!conn) continue;
      uint32_t ev = events[i].events;

      /* wakeup 事件：处理 pending 新连接 */
      if (conn->fd == -1) {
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
    }
  }
  return NULL;
}

/* ---------- 主 Reactor 投递新连接 ---------- */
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

  /* 唤醒 sub reactor */
  uint64_t one = 1;
  ssize_t n = write(r->wakeup_fd, &one, sizeof(one));
  (void)n;
}

/* ---------- 主 Reactor：accept ---------- */
static connection_t *g_listen_conn;

static void main_read_cb(int fd, connection_t *conn) {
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

    printf("[main] accepted fd=%d from %s:%d\n", client_fd,
           inet_ntoa(client_addr.sin_addr), ntohs(client_addr.sin_port));

    sub_reactor_dispatch(client_fd);
  }
}

/* ---------- 初始化 ---------- */
static int start_sub_reactors(void) {
  for (int i = 0; i < SUB_REACTOR_COUNT; i++) {
    sub_reactor_t *r = &g_sub_reactors[i];
    r->id = i;
    r->epoll_fd = epoll_create1(0);
    if (r->epoll_fd == -1) {
      perror("epoll_create1");
      return -1;
    }
    r->wakeup_fd = eventfd(0, EFD_NONBLOCK);
    if (r->wakeup_fd == -1) {
      perror("eventfd");
      return -1;
    }
    r->pending_head = r->pending_tail = r->pending_count = 0;
    pthread_mutex_init(&r->mutex, NULL);

    if (pthread_create(&r->tid, NULL, sub_reactor_thread, r) != 0) {
      perror("pthread_create");
      return -1;
    }
  }
  return 0;
}

int main(void) {
  /* 1. 启动 sub reactor 线程池 */
  if (start_sub_reactors() != 0) return -1;

  /* 2. 创建监听 socket（非阻塞） */
  int server_fd = socket(AF_INET, SOCK_STREAM, 0);
  if (server_fd == -1) {
    perror("socket");
    return -1;
  }

  int opt = 1;
  setsockopt(server_fd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));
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

  /* 3. 主 Reactor epoll */
  int main_epoll_fd = epoll_create1(0);
  if (main_epoll_fd == -1) {
    perror("epoll_create1");
    return -1;
  }

  g_listen_conn = connection_new(server_fd, NULL);
  if (!g_listen_conn) {
    perror("connection_new");
    return -1;
  }
  g_listen_conn->read_cb = main_read_cb;
  if (epoll_add(main_epoll_fd, server_fd, EPOLLIN, g_listen_conn) == -1) {
    perror("epoll_add");
    return -1;
  }

  printf("Main-Sub Reactor server listening on %d, %d sub reactors\n",
         SERVER_PORT, SUB_REACTOR_COUNT);

  /* 4. 主循环：只处理监听 fd */
  struct epoll_event events[MAX_EVENTS];
  while (1) {
    int n = epoll_wait(main_epoll_fd, events, MAX_EVENTS, -1);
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

  close(main_epoll_fd);
  close(server_fd);
  return 0;
}
```

## 跑起来看看：strace 下的完整生命周期

运行日志和 Reactor2 几乎一样，只是前缀从 `[worker i]` 变成了 `[sub i]`：

```text
[sub 0] started, tid=130881584887488
[sub 2] started, tid=130881431795392
[sub 3] started, tid=130881568102080
Main-Sub Reactor server listening on 8080, 4 sub reactors
[sub 1] started, tid=130881576494784
[main] accepted fd=13 from 127.0.0.1:54714
[sub 0] adopted fd=13
[sub 0] recv fd=13: hello reactor 0
[sub 0] sent fd=13: hello reactor 0
[sub 0] client closed fd=13
[main] accepted fd=13 from 127.0.0.1:54720
[sub 1] adopted fd=13
...
```

更硬的证据来自 `strace -f`。抓一个客户端连上来发 `hi` 再关闭，只看 `sub 0` 那个线程（tid 3382163）：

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

主线程那边则是一行 `write(4, "\1\0\0\0\0\0\0\0", 8) = 8`——往 `sub 0` 的 eventfd 写 1，然后回去继续 `epoll_wait` 等监听 socket。**一个连接从接入到关闭的全部系统调用都在同一个线程里完成**，没有任何跨线程的 `read`/`write`/`close`，这就是「连接归属」带来的确定性。

## Reactor2 和 Reactor3 怎么选

| 维度 | Reactor2 | Reactor3 |
| --- | --- | --- |
| 代码行数 | 391 | 363 |
| 性能 | 基本相同：都是每连接归属一个线程，锁只在投递连接时用 | 相同 |
| 结构清晰度 | 状态分散在多个全局变量 | 一个对象 = 一个 Sub Reactor 的全部状态 |
| 锁粒度 | 每次 push/pop 各自加锁 | 出队后立刻放锁，建连接和注册 epoll 不持锁 |
| 扩展性 | 加功能要同时改 worker 和队列两处 | 加定时器、加线程数、改队列策略都在 `sub_reactor_t` 内 |
| 风格 | 直白，适合第一次读懂主从结构 | 接近 muduo 的 `EventLoop` + `EventLoopThreadPool` |

实话实说：**两者的吞吐没有本质差别**，Reactor3 的价值在可维护性和为后续演进留的口子。muduo 里 `EventLoop` 对应这里的「一个线程 + 一个 epoll + 一个 wakeup eventfd」，`EventLoopThreadPool` 对应 `g_sub_reactors[]`，`runInLoop` 对应「把任务放进 pending 队列再 `write(wakeup_fd)`」。看懂了 Reactor3，再去看 muduo 的源码就不会迷路。

## 三种 Reactor 模型对比

| 维度 | ① 单线程单 Reactor | ② 单 Reactor 多线程 | ③ 多 Reactor 多线程（主从） |
| --- | --- | --- | --- |
| 线程与 epoll | 1 线程、1 epoll | 1 个 Reactor 线程（1 epoll）+ 业务线程池 | Main Reactor + N 个 Sub Reactor，各自 1 epoll |
| 谁做 IO | 唯一线程 | Reactor 线程 | 各 Sub Reactor 线程 |
| 谁做业务 | 唯一线程 | 业务线程池（算完投递回来） | 各 Sub Reactor 线程（也可以再挂业务池） |
| 锁 | 无 | 队列需要锁 / 条件变量 | 只有投递新连接时锁队列；IO 无锁 |
| 优点 | 最简单、无锁、调试容易 | IO 简单，业务计算并行 | IO 并行、扩展性好，连接归属清晰 |
| 缺点 | 一个慢操作卡死全部连接；只能用 1 个核 | IO 仍是单线程；结果要投递回 Reactor | 结构复杂，要处理好连接归属和跨线程唤醒 |
| 适用场景 | 内存操作、命令很快（如 Redis） | 业务计算重、IO 压力不大 | 高并发网络服务（如 muduo） |
| 仓库对应 | `Reactor1.c` | 无单独文件（结构见第二篇） | `Reactor2.c`、`Reactor3.c` |

## 修正清单：三份代码改了什么

把三份代码和原始版本对比，修过的问题汇总如下：

| # | 问题 | 原代码 | 后果 | 修正 | 涉及文件 |
| --- | --- | --- | --- | --- | --- |
| 1 | 连接对象未清零 | `malloc` 后只初始化部分字段，`write_offset` 字段不存在 | 未初始化字段是随机值，第一次写可能越界 | 改用 `calloc`，新增 `write_offset` | Reactor1 |
| 2 | `write` 不处理部分写 | 一次 `write` 写不完也把 `write_buffer_len` 清零、切回 `EPOLLIN` | 大包被截断，剩下的数据丢失 | 用 `write_offset` 续写，写完才切回 | 全部 |
| 3 | `read`/`write` 不区分 `EINTR` | `n < 0` 一律 `perror` + 释放连接 | 被信号打断就误关正常连接 | `EINTR` 时直接返回，等下次事件 | 全部 |
| 4 | 监听 fd 阻塞、`accept` 只调一次 | 新连接突发时可能漏接，或空队列时卡住循环 | 连接挂起 / 整个循环阻塞 | 监听 fd 非阻塞 + 循环 `accept` 到 `EAGAIN` | Reactor1 |
| 5 | 客户端 fd 未设非阻塞 | 阻塞 socket 上 `write` 可能卡住 | 慢读者拖死事件循环 | `set_nonblocking(client_fd)` | Reactor1 |
| 6 | 事件循环两个独立 `if` | `EPOLLIN` 的 `read_cb` 释放连接后，接着又执行 `EPOLLOUT` 的 `write_cb` | use-after-free | 改为 `else if`，并处理 `EPOLLERR \| EPOLLHUP` | 全部 |
| 7 | `epoll_add` 返回值不检查 | 注册失败也继续运行 | 连接永远收不到事件、泄漏 | 检查返回值并释放连接 | 全部 |
| 8 | `connection_new` 失败未判空 | Reactor3 直接 `c->read_cb = ...` | 内存不足时空指针崩溃 | 判空并 `close(new_fd)` | Reactor3 |
| 9 | `epoll_wait` 遇到 `EINTR` 直接 `break` | Reactor1 原版 | 一个信号把服务器主循环干退出了 | `EINTR` 时 `continue` | Reactor1 |
| 10 | 模型注释写错 | Reactor2 注释写「单 Reactor 多线程」，实际每 worker 独立 epoll | 读者把主从模型当成单 Reactor 多线程 | 改为主从 Reactor，启动日志同步 | Reactor2 |
| 11 | 类型与告警 | `int n = read/write(...)`，`main(int argc, char *argv[])` 未用参数 | `-Wall -Wextra` 告警，大包长度可能截断 | `ssize_t n`、`int main(void)`、`%.*s` 显式长度 | 全部 |

修正后三个文件用 `gcc -Wall -Wextra -Werror -O2 -pthread` 编译零告警；回归测试覆盖小包、200KB 大包、256KB 慢读者、12 个并发连接和客户端 RST，三份程序全部通过。

## 踩坑清单（设计层面）

1. **投递顺序：先入队，再 `write(eventfd)`。** 反过来会丢唤醒——worker 清掉计数后发现队列空，又睡回去，新连接没人接管。
2. **eventfd 读干净。** `EFD_NONBLOCK` 下循环 `read` 到 `EAGAIN`；计数器是累加的，`write(eventfd, 1)` 写 8 字节，不会因为连续敲门而丢通知。
3. **一个连接只归一个线程。** 跨线程 `close`/`read`/`write` 同一个 fd，轻则数据错乱，重则 fd 号复用后写到别的连接上。
4. **主线程 `accept` 后不再碰这个 fd。** 它只入队和敲门；注册 epoll、读、写、关都在 Sub Reactor 线程里。
5. **队列满要显式拒绝并关掉 fd。** `task_queue_push` / `sub_reactor_dispatch` 队列满时 `close(client_fd)`，不能静默丢弃，否则 fd 泄漏、客户端一直等。
6. **主从模型只让 Main Reactor 调 `accept`。** 如果多个线程都去 `accept` 同一个监听 fd，就变成「惊群」，还得处理锁和负载均衡，没必要。
7. **没有优雅退出。** 这三份代码都是 `while (1)` 死循环，Ctrl-C 直接杀进程；工程里需要一个 `quit` 机制（比如再注册一个 eventfd 或信号处理，让循环自己退出并回收线程）。
8. **`printf` 只适合演示。** `%.*s` 不会越界，但二进制数据会被截断显示；而且多线程下 `stdout` 顺序不可靠，调试时看 `[main]`/`[worker i]`/`[sub i]` 前缀区分来源。
9. **测试要覆盖极端情况。** 小包、大包、慢读者、并发、RST 各跑一遍，比只测「hello world」靠谱得多。

## 小结

- **Reactor** 把「就绪之后干什么」拆成「事件循环 + 连接对象 + 回调」，`data.ptr` 指向 `connection_t`，事件来了就知道该调谁。
- **单线程单 Reactor** 简单无锁，但一个阻塞操作就能卡死整个循环，而且只能用上一个核。
- **单 Reactor 多线程** 把业务计算丢给线程池，worker 只算不碰 socket，结果靠任务队列 + eventfd 投递回 Reactor 线程。
- **主从 Reactor** 把 accept 和 IO 拆开，每个 Sub Reactor 有自己的 epoll 和连接集合；连接归属清晰，IO 路径无锁，跨线程只需要在投递新连接时加锁和按门铃。
- **eventfd** 是「让 epoll_wait 能被内存队列叫醒」的标准答案；记住「先入队，再敲门」和「一次读干净」。

到这里，Reactor 的三种形态、三份代码和它们之间的取舍就齐了。下一篇按专栏计划进入 HTTP 服务器——把回显逻辑换成 HTTP 请求解析和响应生成，看看一个能用的 HTTP 服务器还需要补什么。

---

代码地址：<https://github.com/foolwei-code/netWorking-Tutorial/tree/main/netWorking-Programming>
