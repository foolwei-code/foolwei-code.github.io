+++
date = '2026-12-13T15:15:22+08:00'
draft = false
title = 'IO 多路复用：select、poll 与 epoll'
summary = '从 select 的位图、poll 的数组到 epoll 的红黑树，讲清三种 IO 多路复用机制的原理、代码与取舍'
weight = 2
+++

## 问题的起点：一个线程只能等一个连接

上一篇的 TCP Server 是"阻塞式"的：`accept` 之后卡在 `read` 上，直到这个客户端发来数据才继续往下走。这意味着**一个连接就要独占一个线程**。

连接数一多，问题就来了：

- 线程本身要占栈空间（默认 8 MB 虚拟内存），几千个连接就是几十 GB；
- 线程切换要进内核，上下文切换的开销随连接数线性增长；
- 绝大多数线程其实都在 `read` 上**睡觉**，白白占着资源。

这就是经典的 C10K 问题：单机如何同时处理一万个连接。

出路只有一条：**不要让线程去等某个特定的连接，而是让内核告诉"哪些连接已经就绪了"。** 一个线程拿着一份"就绪名单"挨个处理，就能撑起成千上万个连接。这就是 IO 多路复用（IO Multiplexing）——把多个 IO 事件"复用"到同一个线程上。

Linux 下有三种实现：`select`、`poll`、`epoll`。它们解决的是同一个问题，但内核里的数据结构完全不同，这直接决定了性能上限。

## select：位图 + 轮询

### 原理

`select` 的集合本质是一个 `fd_set`，也就是一个 `long` 类型的位图数组：**每一位对应一个文件描述符，置 1 表示关心这个 fd，置 0 表示不关心。**

```
bit:  0  1  2  3  4  5 ...  1023
     [0][1][1][0][1][0] ...  [0]
      ↑  ↑  ↑     ↑
      |  |  |     └─ fd 4 关心
      |  |  └─ fd 2 关心
      |  └─ fd 1 关心
      └─ fd 0 不关心
```

因为位图大小在编译期就定死了（`FD_SETSIZE`，通常是 1024），所以 `select` 能监听的 fd 数量上限就是 1024。

一次 `select` 调用的完整流程是：

1. 用户态把位图**整体拷贝**到内核态；
2. 内核**轮询**这 1024 个位，看谁的缓冲区有数据；
3. 把修改后的位图**再拷贝回**用户态；
4. 用户态再遍历一遍位图，用 `FD_ISSET` 找出就绪的 fd，逐个处理。

关键点：**内核只负责告诉你"谁就绪了"，不告诉你是第几个**，所以用户态必须自己再扫一遍。这两次全量拷贝加两次全量扫描，就是 `select` 的原罪。

### 完整代码

```c
#include <arpa/inet.h>
#include <stdio.h>
#include <string.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <unistd.h>

#define SERVER_PORT 8080
#define BUFFER_SIZE 1024

int main(int argc, char *argv[]) {
  int listen_fd = socket(AF_INET, SOCK_STREAM, 0);
  if (listen_fd < 0) {
    perror("socket error");
    return -1;
  }

  struct sockaddr_in server_addr;
  memset(&server_addr, 0, sizeof(server_addr));
  server_addr.sin_family = AF_INET;
  server_addr.sin_port = htons(SERVER_PORT);
  server_addr.sin_addr.s_addr = htonl(INADDR_ANY);

  // 端口复用：避免服务器重启时 TIME_WAIT 状态的端口导致 bind 失败
  int opt = 1;
  setsockopt(listen_fd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));

  // 注意顺序：必须先 bind 再 listen，反过来 listen 会失败
  if (bind(listen_fd, (struct sockaddr *)&server_addr, sizeof(server_addr)) < 0) {
    perror("bind error");
    return -1;
  }
  if (listen(listen_fd, 5) < 0) {
    perror("listen error");
    return -1;
  }

  // read_fds 是"我长期关心的集合"，必须一直保留；
  // 而 select 会就地修改传入的集合，所以每轮都要拿它的副本去调用。
  fd_set read_fds;
  FD_ZERO(&read_fds);            // 必须清零：fd_set 是栈上的未初始化内存
  FD_SET(listen_fd, &read_fds);  // 把监听 fd 对应的位置 1
  int max_fd = listen_fd;

  while (1) {
    fd_set temp_fds = read_fds;

    // 第一个参数是"最大 fd + 1"：内核只扫描 [0, nfds) 这一段
    int ret = select(max_fd + 1, &temp_fds, NULL, NULL, NULL);
    if (ret < 0) {
      perror("select error");
      return -1;
    } else if (ret == 0) {
      continue;  // 超时（这里是永久阻塞，实际走不到）
    }

    // 1) 监听套接字就绪 —— 有新连接进来
    if (FD_ISSET(listen_fd, &temp_fds)) {
      struct sockaddr_in client_addr;
      socklen_t client_len = sizeof(client_addr);
      int client_fd =
          accept(listen_fd, (struct sockaddr *)&client_addr, &client_len);
      if (client_fd < 0) {
        perror("accept error");
      } else {
        printf("client connected: %s:%d\n", inet_ntoa(client_addr.sin_addr),
               ntohs(client_addr.sin_port));
        FD_SET(client_fd, &read_fds);  // 新连接加入关心集合
        if (client_fd > max_fd) max_fd = client_fd;
      }
    }

    // 2) 其余 fd 就绪 —— 有数据可读，或对端已关闭
    for (int i = listen_fd + 1; i <= max_fd; i++) {
      if (!FD_ISSET(i, &temp_fds)) continue;

      char buffer[BUFFER_SIZE];
      memset(buffer, 0, sizeof(buffer));
      int n = read(i, buffer, sizeof(buffer) - 1);  // 留 1 字节给 '\0'
      if (n < 0) {
        perror("read error");
        close(i);
        FD_CLR(i, &read_fds);
      } else if (n == 0) {
        printf("client disconnected\n");
        close(i);
        FD_CLR(i, &read_fds);
      } else {
        printf("received data: %s\n", buffer);
      }
    }
  }

  close(listen_fd);
  return 0;
}
```

### 几个容易踩的细节

- **`FD_ZERO` 不能省。** `fd_set` 是栈上的局部变量，不清零就是随机值，会把一堆无关的 fd 也塞进集合里。
- **必须用副本 `temp_fds`。** `select` 返回后，传入的集合已经被内核改写成"就绪集合"了。如果直接传 `read_fds`，下一轮你就丢失了"原本关心谁"的信息。
- **`max_fd` 要自己维护。** 它是为了减少内核扫描范围。注意客户端断开后 `max_fd` 不会自动收缩，这是个小瑕疵，连接数波动大时可以遍历一次重算。
- **`read` 返回 0 表示对端关闭**，返回负数表示出错，这两种情况都要 `close` 并从集合里 `FD_CLR` 掉，否则会陷入"永远就绪"的死循环。

### 优缺点

**优点**

- 简单易用，接口只有 `FD_SET` / `FD_CLR` / `FD_ISSET` 几个宏；
- 跨平台好，POSIX 标准，Windows 上也有对应的 `select`。

**缺点**

- 数量硬上限 1024（`FD_SETSIZE` 改大要重新编译内核，不现实）；
- 每次调用都要**全量拷贝**用户态 ↔ 内核态，连接越多拷贝越贵；
- 内核**轮询**扫描，就绪的 fd 只有几个也要扫 1024 次，时间复杂度 O(n)；
- 只支持水平触发，不支持边缘触发。

## poll：用数组替掉位图

### 原理

`poll` 换了个容器：不再用位图，而是传一个 `struct pollfd` 数组。

```c
struct pollfd {
  int   fd;       // 要监听的文件描述符，传 -1 表示这一项内核忽略
  short events;   // 【输入】我关心什么事件，如 POLLIN
  short revents;  // 【输出】内核回填实际发生了什么事件
};
```

换成数组之后，位图那个 1024 的硬限制就没了——数组能开多大就能监听多少（实际上限变成系统的 `ulimit -n`）。而且 `fd` 和 `events` 拆成了独立的字段，不再需要"位下标就是 fd 号"这种绑死的关系，传 `-1` 就能优雅地跳过无效项，比 `select` 里反复 `FD_CLR` 舒服。

但要注意：**`poll` 并没有解决本质问题**。它依然是"把整个数组拷进内核 → 内核轮询 → 拷回来 → 用户态再扫一遍"这套流程，只是把位图换成了数组，把 O(n/64) 的位操作换成了 O(n) 的结构体比较。连接数上万时，性能反而比 `select` 更差一点（要拷的数据变大了）。

### 完整代码

```c
#include <arpa/inet.h>
#include <stdio.h>
#include <string.h>
#include <strings.h>
#include <sys/poll.h>
#include <sys/socket.h>
#include <unistd.h>

#define SERVER_PORT 8080
#define BUFFER_SIZE 1024

int main(int argc, char *argv[]) {
  int listen_fd = socket(AF_INET, SOCK_STREAM, 0);
  if (listen_fd < 0) {
    perror("socket error");
    return -1;
  }

  struct sockaddr_in server_addr;
  bzero(&server_addr, sizeof(server_addr));
  server_addr.sin_family = AF_INET;
  server_addr.sin_addr.s_addr = htonl(INADDR_ANY);
  server_addr.sin_port = htons(SERVER_PORT);

  int opt = 1;
  if (setsockopt(listen_fd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt)) < 0) {
    perror("setsockopt error");
    close(listen_fd);
    return -1;
  }
  if (bind(listen_fd, (struct sockaddr *)&server_addr, sizeof(server_addr)) < 0) {
    perror("bind error");
    close(listen_fd);
    return -1;
  }
  if (listen(listen_fd, 5) < 0) {
    perror("listen error");
    close(listen_fd);
    return -1;
  }

  // fds[0] 固定放监听 fd，后面依次追加客户端连接
  struct pollfd fds[1024];
  fds[0].fd = listen_fd;
  fds[0].events = POLLIN;
  int count = 1;  // 当前数组里有效元素的个数

  while (1) {
    int ret = poll(fds, count, -1);  // -1 表示永久阻塞，直到有事件
    if (ret < 0) {
      perror("poll error");
      return -1;
    } else if (ret == 0) {
      continue;
    }

    for (int i = 0; i < count; i++) {
      if (!(fds[i].revents & POLLIN)) continue;  // revents 由内核每轮重填

      if (i == 0) {
        // 监听 fd 就绪：接受新连接
        struct sockaddr_in client_addr;
        socklen_t client_addr_len = sizeof(client_addr);
        int conn_fd = accept(listen_fd, (struct sockaddr *)&client_addr,
                             &client_addr_len);
        if (conn_fd < 0) {
          perror("accept error");
          continue;  // 单个 accept 失败不该让整个服务器退出
        }
        printf("new client connected: %s:%d\n", inet_ntoa(client_addr.sin_addr),
               ntohs(client_addr.sin_port));
        fds[count].fd = conn_fd;
        fds[count].events = POLLIN;
        count++;
      } else {
        char buffer[BUFFER_SIZE];
        memset(buffer, 0, sizeof(buffer));
        int len = read(fds[i].fd, buffer, sizeof(buffer) - 1);
        if (len < 0) {
          perror("read error");
          close(fds[i].fd);
          fds[i].fd = -1;  // 置 -1：内核会忽略这一项，数组不用搬移
        } else if (len == 0) {
          close(fds[i].fd);
          fds[i].fd = -1;
        } else {
          printf("received data: %s\n", buffer);
          write(fds[i].fd, buffer, len);  // 回显
        }
      }
    }
  }

  close(listen_fd);
  return 0;
}
```

这里有个 `poll` 特有的小技巧：连接断开时**不要从数组里删除元素**（那要搬移内存，O(n)），而是把 `fd` 置为 `-1`。`poll` 遇到负的 fd 会直接跳过，`revents` 也保持 0，逻辑上等价于删除了。

### 优缺点

**优点**

- 突破了 1024 的限制，能监听任意数量的 fd（受 `ulimit -n` 约束）；
- 用数组 + `events`/`revents` 分离，语义比位图清晰，不用记位运算；
- 处理无效 fd 很优雅（置 -1 即可）。

**缺点**

- 和 `select` 一样要**全量拷贝**用户态 ↔ 内核态，且要拷的字节数更多；
- 和 `select` 一样要**遍历整个数组**找就绪项，O(n)；
- 同样只支持水平触发；
- 跨平台性不如 `select`（`poll` 是 POSIX 标准，Windows 没有原生支持）。

## epoll：红黑树 + 就绪链表

`epoll` 是 Linux 2.6 引入的，思路完全变了：**不再每次调用都把整个集合搬进内核，而是把"关心的集合"长期存在内核里，用事件回调来驱动。**

### 三个系统调用

`epoll` 把 `select`/`poll` 的"一次调用干三件事"拆成了三个接口：

| 接口                                           | 作用                                   | 调用频率        |
| ---------------------------------------------- | -------------------------------------- | --------------- |
| `epoll_create1(0)`                             | 在内核创建一个 epoll 实例，返回它的 fd | 一次            |
| `epoll_ctl(epfd, ADD/MOD/DEL, fd, &ev)`        | 增删改要监听的 fd                      | 每次连接/断开时 |
| `epoll_wait(epfd, events, maxevents, timeout)` | 等就绪事件，只返回就绪的那几个         | 循环里          |

关键在第一列和第二列的对比：**`select`/`poll` 每次 `wait` 都要把整个集合重新传一遍，`epoll` 只在 `ctl` 时传单个 fd。** 这就是"减少内核与用户空间大量数据拷贝和内存分配"的由来。

### 内核里发生了什么

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261213234054246.png)

上图就是 `epoll` 的三大件：

1. **红黑树**：`epoll_create1` 时内核建一棵空树，`epoll_ctl` 把待检测的 socket 挂上去。红黑树增删查都是 O(logn)，而且**这棵树常驻内核**，不用每次重建。
2. **就绪链表**：socket 上注册了回调函数，网卡收到数据触发中断后，回调把这个 socket 挂到就绪链表里。这是"事件驱动"的核心——**谁就绪了谁自己进来，不需要有人去轮询**。
3. **`epoll_wait` 返回**：内核只需把就绪链表里的项**复制**给用户态，返回的 `nfds` 就是就绪个数。用户态直接遍历前 `nfds` 个元素即可，**完全不需要扫描全量集合**。

所以复杂度是这样的：

- 注册/注销一个 fd：O(logn)（红黑树）；
- 等待事件：O(1) 拿到就绪链表头；
- 处理事件：O(k)，k 是本次就绪的个数，与总连接数 n **无关**。

这就是 `epoll` 能扛 C10K 的根本原因：**总连接数从 100 涨到 10000，只要活跃连接还是那几十个，`epoll_wait` 的开销几乎不变。** 而 `select`/`poll` 是 O(n)，连接越多越慢。

### 完整代码

```c
#include <arpa/inet.h>
#include <stdio.h>
#include <strings.h>
#include <sys/epoll.h>
#include <sys/socket.h>
#include <unistd.h>

#define SERVER_PORT 8080
#define BUFFER_SIZE 1024
#define MAX_EVENTS 1024

int main(int argc, char *argv[]) {
  int listen_fd = socket(AF_INET, SOCK_STREAM, 0);
  if (listen_fd < 0) {
    perror("socket error");
    return -1;
  }

  struct sockaddr_in server_addr;
  bzero(&server_addr, sizeof(server_addr));
  server_addr.sin_family = AF_INET;
  server_addr.sin_addr.s_addr = htonl(INADDR_ANY);
  server_addr.sin_port = htons(SERVER_PORT);

  int opt = 1;
  if (setsockopt(listen_fd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt)) < 0) {
    close(listen_fd);
    perror("setsockopt error");
    return -1;
  }
  if (bind(listen_fd, (struct sockaddr *)&server_addr, sizeof(server_addr)) < 0) {
    close(listen_fd);
    perror("bind error");
    return -1;
  }
  if (listen(listen_fd, 5) < 0) {
    close(listen_fd);
    perror("listen error");
    return -1;
  }

  // 1. 创建 epoll 实例（内核里那棵红黑树的句柄）
  int epoll_fd = epoll_create1(0);
  if (epoll_fd < 0) {
    close(listen_fd);
    perror("epoll_create1 error");
    return -1;
  }

  // 2. 把监听 fd 挂到红黑树上
  struct epoll_event ev, events[MAX_EVENTS];
  ev.events = EPOLLIN;
  ev.data.fd = listen_fd;
  if (epoll_ctl(epoll_fd, EPOLL_CTL_ADD, listen_fd, &ev) < 0) {
    close(listen_fd);
    close(epoll_fd);
    perror("epoll_ctl error");
    return -1;
  }

  while (1) {
    // 3. 只等就绪的：nfds 就是本次就绪的事件个数，不用扫全量
    int nfds = epoll_wait(epoll_fd, events, MAX_EVENTS, -1);
    if (nfds < 0) {
      perror("epoll_wait error");
      break;
    }

    for (int i = 0; i < nfds; i++) {
      // 监听 fd 就绪：有新连接
      if (events[i].data.fd == listen_fd) {
        struct sockaddr_in client_addr;
        socklen_t client_len = sizeof(client_addr);
        int conn_fd =
            accept(listen_fd, (struct sockaddr *)&client_addr, &client_len);
        if (conn_fd < 0) {
          perror("accept error");
          continue;
        }
        printf("New connection from %s:%d\n", inet_ntoa(client_addr.sin_addr),
               ntohs(client_addr.sin_port));

        ev.events = EPOLLIN;   // 新连接默认用水平触发
        ev.data.fd = conn_fd;
        if (epoll_ctl(epoll_fd, EPOLL_CTL_ADD, conn_fd, &ev) < 0) {
          perror("epoll_ctl error");
          close(conn_fd);
        }
        continue;
      }

      // 普通连接就绪：读数据
      if (events[i].events & EPOLLIN) {
        char buffer[BUFFER_SIZE];
        bzero(buffer, BUFFER_SIZE);
        int n = read(events[i].data.fd, buffer, BUFFER_SIZE);
        if (n < 0) {
          perror("read error");
          close(events[i].data.fd);
        } else if (n == 0) {
          printf("Client disconnected\n");
          epoll_ctl(epoll_fd, EPOLL_CTL_DEL, events[i].data.fd, NULL);
          close(events[i].data.fd);
        } else {
          printf("Received data: %s\n", buffer);
          write(events[i].data.fd, buffer, n);  // 回显
        }
      }
    }
  }

  close(listen_fd);
  close(epoll_fd);
  return 0;
}
```

对比一下三份代码的 `while` 循环，`epoll` 的差异一目了然：`select` 要维护 `max_fd` 并从 0 扫到 `max_fd`，`poll` 要扫完 `count` 个元素，而 `epoll` 是 `for (i = 0; i < nfds; i++)`——**循环次数等于就绪个数，而不是连接总数。**

### 一个流传很广的错误说法

网上不少文章说：`epoll_wait` 返回时，就绪事件是用**共享内存**的方式给用户态的，用户态和内核态指向同一个就绪链表，所以完全没有拷贝开销。

**这是错的。** 翻一下 `epoll_wait` 的内核实现就能看到，它里面调的是 `__put_user`，这个函数干的事就是把数据从内核空间拷到用户空间：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261213234120250.png)

```c
if (revents) {
    /* 将当前的事件和用户传入的数据都 copy 给用户空间，
     * 就是 epoll_wait() 后应用程序能读到的那一堆数据 */
    if (__put_user(revents, &uevent->events) ||
        __put_user(epi->event.data, &uevent->data)) {
        ...
    }
    ...
}
```

`epoll` 真正省掉的不是"拷贝"本身，而是**拷贝的量**：`select`/`poll` 拷的是全量集合（n 个），`epoll` 拷的只是就绪项（k 个）。在"连接很多、活跃很少"的场景下，k ≪ n，这笔开销才变得可以忽略。

### 水平触发与边缘触发

`epoll` 独有的能力是两种触发模式，这是 `select`/`poll` 没有的：

| 模式                          | 行为                                           | 风险                                                    |
| ----------------------------- | ---------------------------------------------- | ------------------------------------------------------- |
| **LT**（水平触发，默认）      | 只要缓冲区还有数据，每次 `epoll_wait` 都会通知 | 不读完就一直通知，但**不会丢事件**                      |
| **ET**（边缘触发，`EPOLLET`） | 只在"状态变化"时通知一次，数据没读完也不再提醒 | 性能更高，但**必须一次读到 `EAGAIN`**，否则数据永远卡住 |

用 ET 有个硬性前提：**fd 必须设为非阻塞**，然后循环 `read` 直到返回 `-1` 且 `errno == EAGAIN`。因为 ET 只给你一次机会，你不能在读一半时被阻塞住。

```c
// ET 模式的正确读法：一直读到 EAGAIN 为止
ev.events = EPOLLIN | EPOLLET;
ev.data.fd = conn_fd;
epoll_ctl(epoll_fd, EPOLL_CTL_ADD, conn_fd, &ev);

// ... 事件到来时
while (1) {
  int n = read(fd, buffer, sizeof(buffer));
  if (n > 0) { /* 处理数据，继续读 */ }
  else if (n == 0) { /* 对端关闭 */ break; }
  else {
    if (errno == EAGAIN || errno == EWOULDBLOCK) break;  // 读干净了
    if (errno == EINTR) continue;                        // 被信号打断，重试
    /* 真正的错误 */ break;
  }
}
```

实际项目里，除非你非常清楚自己在做什么，**默认用 LT 就够了**。Nginx 用 ET，是因为它对每个连接的状态机有完全的控制；写业务代码时 ET 很容易踩坑。

## 三者对比

| 维度              | `select`             | `poll`                   | `epoll`                  |
| ----------------- | -------------------- | ------------------------ | ------------------------ |
| 数据结构          | 位图 `fd_set`        | `pollfd` 数组            | 红黑树 + 就绪链表        |
| fd 上限           | 1024（`FD_SETSIZE`） | 无硬上限，受 `ulimit -n` | 无硬上限，受 `ulimit -n` |
| 用户态/内核态拷贝 | 每次全量拷贝         | 每次全量拷贝             | 仅 `ctl` 时拷单个 fd     |
| 查找就绪 fd       | 轮询全量，O(n)       | 轮询全量，O(n)           | 直接取就绪链表，O(k)     |
| 注册/注销         | 无（每轮重传）       | 无（每轮重传）           | O(logn)                  |
| 触发模式          | 仅 LT                | 仅 LT                    | LT / ET                  |
| 跨平台            | 好（POSIX、Windows） | POSIX，Windows 不支持    | Linux 专有               |
| 适用场景          | 连接数少、要求可移植 | 连接数中等               | 海量连接、少量活跃       |

## 怎么选

- **连接数 < 几百，或者要跨平台**：`select` 就够了，代码最简单，可移植性最好。
- **连接数上千、不想被 1024 卡住、但活跃比例高**：`poll` 是平滑升级，改动最小。
- **连接数上万、活跃比例低（典型的长连接服务）**：`epoll`，没有别的选择。`select`/`poll` 的 O(n) 在这里是致命的。

顺带纠正一个常见误解：**`epoll` 一定比 `select` 快**——不一定。如果只有几十个连接且几乎全部活跃，`select` 的位图操作（一次处理 64 个 fd）反而比 `epoll` 的红黑树 + 回调更轻。`epoll` 的优势是**随连接数增长而衰减得慢**，不是绝对速度。

## 小结

三种机制其实是同一条演进路线上的三个台阶，每一步都在干掉上一个的瓶颈：

- `select` 用**位图**表达"关心谁"，被 1024 卡死，还要全量拷贝 + 全量轮询；
- `poll` 用**数组**替掉位图，解开了数量枷锁，但拷贝和轮询一个没少；
- `epoll` 换了个思路，把集合**常驻内核**（红黑树），用**回调**把就绪的 fd 主动送进链表，`wait` 时只取链表——从"我去问"变成了"你来报"。

理解了这一层，再看后面 Reactor 架构就顺理成章了：`epoll_wait` 返回的 `nfds` 就是一个天然的事件循环，配上"读事件 → 解码 → 处理 → 回写"的分发逻辑，就是 Reactor 的雏形。下一篇会基于这套 `epoll` 接口手写一个 Reactor。

---

代码地址：<https://github.com/foolwei-code/netWorking-Tutorial/tree/main/netWorking-Programming>
