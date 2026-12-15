+++
date = '2026-12-15T20:28:00+08:00'
draft = false
title = 'Reactor 模式（一）：事件循环与单线程单 Reactor'
summary = 'epoll 解决了「谁就绪」，Reactor 解决「就绪之后怎么办」。把 fd、读写缓冲区和三个回调打包成 connection_t，用一个 while(1) 循环接住 epoll_wait 的每个事件，就得到了单线程单 Reactor 服务器；沿着「一个连接从接入到关闭」的完整路径，看清回调分发的套路和单线程模型的边界'
weight = 4
+++

## 从「通知来了之后」说起

上一篇把 epoll 的 LT 和 ET 掰开揉碎讲完了，但回头看那份代码，`main` 里是这样的：

```c
while (1) {
  int n = epoll_wait(epfd, events, MAX_EVENTS, -1);
  for (int i = 0; i < n; i++) {
    if (events[i].data.fd == listen_fd) {
      /* accept 新连接 */
    } else {
      /* read → 回显 → write → close */
    }
  }
}
```

只有一两个连接时这样写没问题。可真实的服务器里，每个连接都有自己的读缓冲区、写缓冲区、已经写出去多少字节、当前关心 `EPOLLIN` 还是 `EPOLLOUT`、出错时怎么释放……这些状态如果全部摊在 `main` 里，用几个全局数组按下标去对，代码很快就会变成一锅粥。

**Reactor（反应堆）就是把「通知来了之后干什么」从 `main` 里拆出来，变成「一个事件循环 + 一组回调」。** 这一篇先讲清它的四个零件和一个核心数据结构，然后实现最简单的单线程单 Reactor；后面两篇再把它扩展成多线程。

## Reactor 是什么

Reactor 是一种事件驱动的并发网络编程模式：**由一个事件循环统一监听所有 I/O 事件，事件就绪后分发（dispatch）给对应的回调函数处理**。程序不是主动去问「哪个 fd 有数据」（那是轮询），而是被动等内核通知——事件来了才反应，所以叫 Reactor。

拆开看是四件套：

| 组件 | 职责 | 在我们代码里的对应物 |
| --- | --- | --- |
| **Reactor（事件循环）** | 调用 `epoll_wait` 阻塞等待事件，拿到就绪列表后逐个分发 | `main` 里的 `while (1)` |
| **Demultiplexer（多路分发器）** | 底层就是 `epoll` / `poll` / `select`，把多个 fd 的事件复用到一次等待调用上 | `epoll` 实例（`g_epoll_fd`） |
| **Handler（事件处理器）** | 每个 fd 绑定的回调，负责具体 I/O 和业务逻辑 | `read_callback` / `write_callback` |
| **Acceptor（连接接收器）** | 专门处理监听 socket 上的连接建立 | `accept_callback` |

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215202618008.png)

注意图中的箭头方向：不是「循环去调用回调」，而是「事件循环把就绪事件分发给回调」。谁来分发、分给谁，靠的就是下面这个结构体。

## 一个结构体扛下所有：connection_t

`epoll_event` 里的 `data` 是一个联合体，可以存 fd、存 u32，也可以存一个 `void *ptr`。**epoll 不关心这个指针指向什么，它只负责原样还给你**。既然每个连接都有自己的一堆状态，那就把这些状态打包成一个结构体，让 `data.ptr` 指向它：

| 字段 | 作用 |
| --- | --- |
| `int fd` | 这个连接对应的 socket fd |
| `int is_listening` | 是否是监听套接字（用来区分「该 accept」还是「该 read」） |
| `char read_buffer[1024]` | 读缓冲区 |
| `char write_buffer[1024]` | 写缓冲区（回显数据先放这里） |
| `int read_buffer_len` / `write_buffer_len` | 缓冲区里的有效字节数 |
| `int write_offset` | 已经写出去多少字节（处理「一次 write 没写完」） |
| `handler_t read_cb / write_cb / accept_cb` | 三个回调函数指针 |

回调签名统一成：

```c
typedef void (*handler_t)(int fd, connection_t *conn);
```

于是「分发」这件事变得非常朴素：

- **按对象分发**：`read_callback` 一看 `is_listening` 是 1，就把活转给 `accept_callback`；否则按普通连接读数据。
- **按事件分发**：事件循环拿到 `events[i].events`，是 `EPOLLIN` 就调 `conn->read_cb`，是 `EPOLLOUT` 就调 `conn->write_cb`。

这两层分发就是 Reactor 的全部魔法——没有反射、没有虚函数表，只是函数指针和 `data.ptr`。

### 一个连接在 EPOLLIN 和 EPOLLOUT 之间来回切

回显服务器里，一个连接大部分时间只关心「有没有数据可读」。读到数据后，把要回显的内容塞进 `write_buffer`，然后把关注的事件改成 `EPOLLOUT`；写完再改回 `EPOLLIN`：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215202611626.png)

为什么不同时注册 `EPOLLIN | EPOLLOUT`？因为发送缓冲区通常是空的，`EPOLLOUT` 几乎一直就绪，LT 下事件循环会疯狂空转；而且同一时刻只关心一种事件，「现在该读还是该写」一目了然。**代价是每次读写切换都要多一次 `epoll_ctl(MOD)` 系统调用**——这是为了简单和正确付的过路费，对回显这种一问一答的服务器完全值得。

## 单线程单 Reactor 的完整流程

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215202624416.png)

把图里的五步翻译成代码路径：

1. **启动**：创建监听 socket，设为非阻塞，`epoll_add(server_fd, EPOLLIN, server_conn)`，其中 `server_conn->is_listening = 1`。
2. **新连接**：`epoll_wait` 返回监听 fd 可读 → `read_callback` 发现 `is_listening` → 调 `accept_callback` → **循环 `accept` 直到 `EAGAIN`**，每个新 fd 设非阻塞、建 `connection_t`、注册 `EPOLLIN`。
3. **可读**：`read_callback` 读到数据 → 拷进 `write_buffer` → `epoll_mod(EPOLLOUT)`。
4. **可写**：`write_callback` 从 `write_offset` 处继续写 → 全部写完 → `epoll_mod(EPOLLIN)`。
5. **对端关闭**：`read` 返回 0 → `connection_free`：`EPOLL_CTL_DEL` + `close` + `free`。

全程只有一个线程、一个 epoll fd，没有任何锁。

## 完整代码

这是修正后的 `Reactor1.c`。相对最初版本改了这些地方（第三篇有统一清单，这里先挑和本篇直接相关的说）：连接对象改用 `calloc` 清零；监听 fd 和客户端 fd 都设为非阻塞、`accept` 循环到 `EAGAIN`；`write_callback` 用 `write_offset` 处理部分写；`read`/`write`/`epoll_wait` 遇到 `EINTR` 不再误关连接或退出；事件分发用 `else if`，避免 `read_cb` 释放连接后继续访问。

```c
/*
 * 单线程单 Reactor 模型
 * 一个线程、一个 epoll 负责全部事件：accept、read、write 都在这里完成
 */
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/epoll.h>
#include <sys/socket.h>
#include <unistd.h>

#define SERVER_PORT 8080
#define BUFFER_SIZE 1024
#define MAX_EVENTS 10

typedef struct connection connection_t;
typedef void (*handler_t)(int, connection_t *);

struct connection {
  int fd;
  int is_listening;  // 是否是监听套接字
  char read_buffer[BUFFER_SIZE];
  char write_buffer[BUFFER_SIZE];
  int read_buffer_len;
  int write_buffer_len;
  int write_offset;  // 已经写出去多少字节（处理部分写）
  handler_t read_cb;
  handler_t write_cb;
  handler_t accept_cb;
};

static int g_epoll_fd = -1;

static void read_callback(int fd, connection_t *conn);
static void write_callback(int fd, connection_t *conn);
static void accept_callback(int fd, connection_t *conn);

static void set_nonblocking(int fd) {
  int flags = fcntl(fd, F_GETFL, 0);
  if (flags == -1) return;
  fcntl(fd, F_SETFL, flags | O_NONBLOCK);
}

static int epoll_add(int fd, uint32_t events, void *ptr) {
  struct epoll_event ev;
  bzero(&ev, sizeof(ev));
  ev.events = events;
  ev.data.ptr = ptr;
  return epoll_ctl(g_epoll_fd, EPOLL_CTL_ADD, fd, &ev);
}

static int epoll_mod(int fd, uint32_t events, void *ptr) {
  struct epoll_event ev;
  bzero(&ev, sizeof(ev));
  ev.events = events;
  ev.data.ptr = ptr;
  return epoll_ctl(g_epoll_fd, EPOLL_CTL_MOD, fd, &ev);
}

static connection_t *connection_new(int fd) {
  connection_t *conn = (connection_t *)calloc(1, sizeof(connection_t));
  if (!conn) return NULL;
  conn->fd = fd;
  conn->read_cb = read_callback;
  conn->write_cb = write_callback;
  conn->accept_cb = accept_callback;
  return conn;
}

static void connection_free(connection_t *conn) {
  if (!conn) return;
  if (conn->fd >= 0) {
    epoll_ctl(g_epoll_fd, EPOLL_CTL_DEL, conn->fd, NULL);
    close(conn->fd);
    conn->fd = -1;
  }
  free(conn);
}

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

    connection_t *client_conn = connection_new(client_fd);
    if (!client_conn) {
      close(client_fd);
      continue;
    }
    if (epoll_add(client_fd, EPOLLIN, client_conn) == -1) {
      perror("epoll_add");
      connection_free(client_conn);
      continue;
    }
    printf("Accepted fd=%d from %s:%d\n", client_fd,
           inet_ntoa(client_addr.sin_addr), ntohs(client_addr.sin_port));
  }
}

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
    printf("Client closed connection\n");
    connection_free(conn);
    return;
  }

  conn->read_buffer_len = (int)n;
  printf("Received: %.*s\n", (int)n, conn->read_buffer);

  // 把回显数据放进写缓冲区，再把关心的事件从 EPOLLIN 切到 EPOLLOUT
  memcpy(conn->write_buffer, conn->read_buffer, (size_t)n);
  conn->write_buffer_len = (int)n;
  conn->write_offset = 0;
  epoll_mod(fd, EPOLLOUT, conn);
}

static void write_callback(int fd, connection_t *conn) {
  // 从上次写到的位置继续写：write 可能只写出去一部分
  ssize_t n = write(fd, conn->write_buffer + conn->write_offset,
                    conn->write_buffer_len - conn->write_offset);
  if (n < 0) {
    if (errno == EAGAIN || errno == EWOULDBLOCK) return;  // 发送缓冲区满，等下次 EPOLLOUT
    if (errno == EINTR) return;                           // 被信号打断，重试
    perror("write");
    connection_free(conn);
    return;
  }
  conn->write_offset += (int)n;
  if (conn->write_offset < conn->write_buffer_len) {
    return;  // 还没写完，继续等 EPOLLOUT
  }

  printf("Sent: %.*s\n", conn->write_buffer_len, conn->write_buffer);
  conn->write_buffer_len = 0;
  conn->write_offset = 0;
  epoll_mod(fd, EPOLLIN, conn);  // 写完了，切回只关心可读
}

int main(void) {
  g_epoll_fd = epoll_create1(0);
  if (g_epoll_fd == -1) {
    perror("epoll_create1");
    return -1;
  }
  int server_fd = socket(AF_INET, SOCK_STREAM, 0);
  if (server_fd == -1) {
    perror("socket");
    return -1;
  }

  struct sockaddr_in server_addr;
  bzero(&server_addr, sizeof(server_addr));
  server_addr.sin_family = AF_INET;
  server_addr.sin_addr.s_addr = htonl(INADDR_ANY);
  server_addr.sin_port = htons(SERVER_PORT);

  int opt = 1;
  if (setsockopt(server_fd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt)) == -1) {
    perror("setsockopt");
    return -1;
  }
  if (bind(server_fd, (struct sockaddr *)&server_addr, sizeof(server_addr)) == -1) {
    perror("bind");
    return -1;
  }
  if (listen(server_fd, SOMAXCONN) == -1) {
    perror("listen");
    return -1;
  }
  set_nonblocking(server_fd);  // accept 要循环到 EAGAIN，监听 fd 必须非阻塞

  connection_t *server_conn = connection_new(server_fd);
  if (!server_conn) {
    perror("connection_new");
    return -1;
  }
  server_conn->is_listening = 1;
  if (epoll_add(server_fd, EPOLLIN, server_conn) == -1) {
    perror("epoll_add");
    return -1;
  }

  printf("Single-thread single-Reactor server listening on %d\n", SERVER_PORT);

  struct epoll_event events[MAX_EVENTS];
  while (1) {
    int n = epoll_wait(g_epoll_fd, events, MAX_EVENTS, -1);
    if (n < 0) {
      if (errno == EINTR) continue;  // 被信号打断，继续等
      perror("epoll_wait");
      break;
    }
    for (int i = 0; i < n; i++) {
      connection_t *conn = (connection_t *)events[i].data.ptr;
      uint32_t ev = events[i].events;
      // 一个连接同一时刻只关心 EPOLLIN 或 EPOLLOUT 之一，用 else if 避免
      // read_cb 释放 conn 之后再去碰 write_cb
      if (ev & EPOLLIN) {
        conn->read_cb(conn->fd, conn);
      } else if (ev & EPOLLOUT) {
        conn->write_cb(conn->fd, conn);
      } else if (ev & (EPOLLERR | EPOLLHUP)) {
        connection_free(conn);
      }
    }
  }

  close(server_fd);
  close(g_epoll_fd);
  return 0;
}
```

编译（仓库里用 CMake，也可以直接 gcc）：

```bash
gcc -Wall -Wextra -Werror -O2 -o Reactor1 Reactor1.c
./Reactor1
```

## 跑起来看看

用 Python 连发 6 次 `hello reactor i`，服务端日志：

```text
Single-thread single-Reactor server listening on 8080
Accepted fd=5 from 127.0.0.1:54614
Received: hello reactor 0
Sent: hello reactor 0
Client closed connection
Accepted fd=5 from 127.0.0.1:54618
Received: hello reactor 1
...
```

有两处细节值得说：

- **为什么 fd 一直是 5？** 客户端每次 `close` 后，服务端读到 EOF 也 `close(5)`，fd 5 被释放；下一个连接进来，内核按「最小可用 fd」原则又把 5 分给它。不是连接没关，恰恰说明关了。
- **`printf` 为什么用 `%.*s` 而不是 `%s`？** `read_buffer` 里只有 `read` 读到的字节，没有 `'\0'`；`%s` 会越界往后读，`%.*s` 用长度截断才安全。

另外也用大包（200KB）和「连上但先不读」的慢客户端测过：`write` 一次写不完时，`write_offset` 记录进度，下一次 `EPOLLOUT` 从断点继续，不会丢数据。

## 三种 Reactor 模型

单线程单 Reactor 是最简单的形态，但它只有一个核，任何一个慢操作都会卡住所有连接。工程里通常把它演进成另外两种形态：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215202621285.png)

| 模型 | 谁在跑 epoll | 谁在干活 | 优点 | 缺点 |
| --- | --- | --- | --- | --- |
| ① 单线程单 Reactor | 唯一线程 | 同一个线程 | 简单、无锁 | 一个慢操作卡死全部连接；只能用一个核 |
| ② 单 Reactor 多线程 | 唯一的 Reactor 线程 | Reactor 线程读/写 + 线程池算业务 | IO 简单，业务并行 | IO 仍单线程；结果要投递回 Reactor 线程 |
| ③ 多 Reactor 多线程（主从） | Main Reactor + N 个 Sub Reactor | 每个 Sub 线程管自己的连接 | IO 并行、扩展性好 | 结构复杂，要理清连接归属 |

仓库里 `Reactor1.c` 是 ①；`Reactor2.c` 和 `Reactor3.c` 是 ③ 的两种写法；② 没有单独的文件，下一篇会讲清它的结构，以及为什么 Reactor2 其实不是 ②。

## 单线程 Reactor 最怕的事：在事件循环里阻塞

单线程模型的一切都建立在「事件循环转得够快」上。**只要有一个回调阻塞，整个循环就停了：新连接接不进来，已有连接的数据也没人读。** 常见的坑：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215202607977.png)

| 阻塞调用 | 会发生什么 | 正确做法 |
| --- | --- | --- |
| `sleep` / 同步等待 | 线程睡死，没人再调 `epoll_wait` | 定时器 / 异步回调 |
| 磁盘 IO / 慢查询 | 读文件、查库几百毫秒 | 交给业务线程池 |
| DNS / 同步 `connect` | 解析域名可能卡几秒 | 异步解析 / 独立线程 |
| 大计算 / 长任务 | CPU 占满，事件在队列里排队 | 拆小步或丢给 worker |
| 对端不读的 `write` | 发送缓冲区满，阻塞写卡死循环 | 非阻塞 + 写缓冲 + `EPOLLOUT` |

最后一条尤其隐蔽：如果 socket 是阻塞的，对端一直不读，服务端的发送缓冲区满了之后 `write` 就会**睡在那里**。LT/ET 那篇用 strace 实测过，一个慢读者能让整个循环卡住 1.6 秒。本文代码里客户端 fd 是 `set_nonblocking` 的，`write` 遇到 `EAGAIN` 就返回、等下一次 `EPOLLOUT`，所以不会卡——**非阻塞不是为了 ET，在单线程 Reactor 里它本身就是必需品**。

判断标准就一句话：**这段代码会不会让当前线程停下来等？会 → 不要放进事件循环。**

## 小结

- **Reactor = 事件循环 + Demultiplexer + 回调 + Acceptor**。`connection_t` 把 fd、缓冲区和三个回调绑在一起，`data.ptr` 指向它，事件来了就知道该调谁。
- **单线程单 Reactor** 用一个线程和一个 epoll 跑通全部流程，结构清晰、完全无锁，适合学习，也适合 Redis 那种「纯内存、命令都很快」的场景。
- **它的边界是阻塞**：任何会「等」的操作都不能放进事件循环，这也是下一篇要引入多线程的原因。

下一篇：单线程只有一个核，怎么把「读数据」和「处理数据」拆开？以及主从 Reactor 是怎么把 accept 和读写分到不同线程的。

---

代码地址：<https://github.com/foolwei-code/netWorking-Tutorial/tree/main/netWorking-Programming>
