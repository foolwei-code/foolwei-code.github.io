+++
date = '2026-12-13T14:54:45+08:00'
draft = false
title = 'TCP Server 的最小实现：socket、bind、listen、accept'
summary = '用四个系统调用搭起一个能跑的服务端，讲清地址结构体、端口复用、字节流与阻塞的每一个细节'
weight = 1
+++

## 两端在做什么

TCP 通信是标准的客户端/服务器（C/S）模型：服务器先"占好位置"等着，客户端主动发起连接，握手成功后双方通过套接字（socket）读写数据。

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261213233311828.png" alt="" width="468" data-align="center" />

注意上图左右两边的不对称：服务器要 **四步**，客户端只要 **两步**。

| 阶段 | 服务器         | 客户端         | 做了什么                           |
| ---- | -------------- | -------------- | ---------------------------------- |
| 1    | `socket`       | `socket`       | 创建一个套接字，拿到文件描述符     |
| 2    | `bind`         | `connect`      | 服务器绑定地址；客户端发起三次握手 |
| 3    | `listen`       | —              | 服务器转为被动，准备接受连接       |
| 4    | `accept`       | —              | 从队列里取出一个已建立的连接       |
| 5    | `read`/`write` | `read`/`write` | 双方收发数据                       |

这里有个最容易混淆的点：**`accept` 返回的是一个全新的文件描述符**，专门用于和这个客户端通信；最初 `socket` 创建的那个监听套接字留在原地，继续等待下一个客户端。所以一个服务器进程里，`listen_fd` 只有 1 个，`conn_fd` 有 N 个。

## 服务器端

### 完整代码

```c
#include <arpa/inet.h>
#include <stdio.h>
#include <string.h>
#include <strings.h>
#include <sys/socket.h>
#include <unistd.h>

#define BUFFER_SIZE 1024
#define SERVER_PORT 8080

int main(int argc, char *argv[]) {
  // 1. socket：创建监听套接字（相当于买了一部电话）
  int listen_fd = socket(AF_INET, SOCK_STREAM, 0);
  if (listen_fd < 0) {
    perror("socket error");
    return -1;
  }

  // 2. 填充地址结构体（相当于决定装哪个号码）
  struct sockaddr_in server_addr;
  bzero(&server_addr, sizeof(server_addr));         // 顺带清掉 sin_zero
  server_addr.sin_family = AF_INET;                 // 地址族：IPv4
  server_addr.sin_addr.s_addr = htonl(INADDR_ANY);  // 监听本机所有网卡
  server_addr.sin_port = htons(SERVER_PORT);        // 端口：主机序 → 网络序

  // 端口复用：服务器重启时旧连接可能还在 TIME_WAIT 占着端口，
  // 不设置这个选项，bind 会直接失败（Address already in use）
  int opt = 1;
  if (setsockopt(listen_fd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt)) < 0) {
    perror("setsockopt error");
    close(listen_fd);
    return -1;
  }

  // 3. bind：把地址绑定到套接字（把号码装到电话上）
  if (bind(listen_fd, (struct sockaddr *)&server_addr, sizeof(server_addr)) < 0) {
    perror("bind error");
    close(listen_fd);
    return -1;
  }

  // 4. listen：主动套接字 → 被动套接字，开始排队等连接
  if (listen(listen_fd, 5) < 0) {
    perror("listen error");
    close(listen_fd);
    return -1;
  }

  // 5. accept：阻塞在这里，直到有客户端连上来
  struct sockaddr_in client_addr;
  socklen_t client_len = sizeof(client_addr);
  int conn_fd = accept(listen_fd, (struct sockaddr *)&client_addr, &client_len);
  if (conn_fd < 0) {
    perror("accept error");
    close(listen_fd);
    return -1;
  }
  printf("client connected: %s:%d\n", inet_ntoa(client_addr.sin_addr),
         ntohs(client_addr.sin_port));

  // 6. 收发数据：read 返回 0 表示对端已关闭
  while (1) {
    char buffer[BUFFER_SIZE];
    bzero(buffer, sizeof(buffer));
    int n = read(conn_fd, buffer, sizeof(buffer) - 1);  // 留 1 字节给 '\0'
    if (n < 0) {
      perror("read error");
      break;
    } else if (n == 0) {
      printf("client closed\n");
      break;
    } else {
      printf("received: %s", buffer);
      write(conn_fd, buffer, n);  // 回显：用 n，不能用 strlen
    }
  }

  close(conn_fd);
  close(listen_fd);
  return 0;
}
```

### 四个调用分别干了什么

**`socket(AF_INET, SOCK_STREAM, 0)`**

三个参数分别是协议族、套接字类型、具体协议。`AF_INET` 是 IPv4，`SOCK_STREAM` 是面向连接的字节流（也就是 TCP），第三个参数填 0 表示让内核自己选。返回值是一个文件描述符——从这里开始，socket 就能像文件一样被 `read`/`write`/`close`。

此时这个 socket **还什么都不是**：没有地址、没有端口，就像一个还没装号码的电话。

**`struct sockaddr_in`**

`bind` 需要地址，而 IPv4 地址用这个结构体描述：

| 字段              | 这里填的值          | 含义                                             |
| ----------------- | ------------------- | ------------------------------------------------ |
| `sin_family`      | `AF_INET`           | 地址族，必须和 `socket` 的第一个参数一致         |
| `sin_port`        | `htons(8080)`       | 端口，必须是网络字节序                           |
| `sin_addr.s_addr` | `htonl(INADDR_ANY)` | IP 地址，`INADDR_ANY` 即 `0.0.0.0`，表示所有网卡 |
| `sin_zero[8]`     | 全 0                | 填充字段，为了和 `sockaddr` 长度对齐             |

为什么要 `htons`/`htonl`？因为 x86 是**小端**（低位字节放低地址），而网络传输规定用**大端**（网络字节序）。8080 = `0x1F90`，小端存成 `90 1F`，直接发出去对端会读成 `0x901F` = 36895。所以端口和 IP 都必须先转成网络序。

这也解释了为什么 `bzero` 不能省：`sin_zero` 这 8 个字节如果不置 0，里面就是栈上的随机值。

**`setsockopt(..., SO_REUSEADDR, ...)`**

不是必须的，但没有它开发体验极差。TCP 连接关闭后，主动关闭的一方会进入 `TIME_WAIT` 状态并停留 2MSL（Linux 上约 60 秒）。这期间端口仍被视为"占用"，你重启服务器就会撞上 `bind: Address already in use`。加上这个选项，内核允许复用处于 `TIME_WAIT` 的端口。

**`bind(listen_fd, ...)`**

把上面那个地址结构体绑定到 socket 上，电话装好了号码。常见的失败原因只有两个：端口已被别的进程占用，或者绑定了 1024 以下的特权端口但没有 root 权限。

**`listen(listen_fd, 5)`**

这一步才把 socket 从"主动"变成"被动"。在此之前它是准备去连别人的，在此之后它开始接受别人的连接。

第二个参数 `backlog` 是**已完成三次握手、等待 `accept` 取走的连接队列**长度。填 5 意味着最多排 5 个，第 6 个客户端可能被拒绝或超时。生产环境一般填 `SOMAXCONN`（Linux 上是 4096）。

**`accept(listen_fd, &client_addr, &client_len)`**

从队列头取出一个连接。**如果没有连接，它就阻塞在那里不动**——这就是这个版本最大的限制（后面会讲）。

`client_addr` 是**出参**，内核会把对端地址填进去；`client_len` 既是入参也是出参（传入缓冲区大小，返回实际写入大小），所以它必须是个变量，不能直接传 `sizeof(...)`。

## 客户端

```c
#include <arpa/inet.h>
#include <stdio.h>
#include <string.h>
#include <strings.h>
#include <sys/socket.h>
#include <unistd.h>

#define BUFFER_SIZE 1024
#define SERVER_PORT 8080
#define SERVER_IP "127.0.0.1"

int main(int argc, char *argv[]) {
  int conn_fd = socket(AF_INET, SOCK_STREAM, 0);
  if (conn_fd < 0) {
    perror("socket error");
    return -1;
  }

  struct sockaddr_in server_addr;
  bzero(&server_addr, sizeof(server_addr));
  server_addr.sin_family = AF_INET;
  server_addr.sin_port = htons(SERVER_PORT);
  // inet_pton：把字符串 "127.0.0.1" 转成网络字节序的二进制地址
  if (inet_pton(AF_INET, SERVER_IP, &server_addr.sin_addr) <= 0) {
    perror("inet_pton error");
    close(conn_fd);
    return -1;
  }

  // connect：发起三次握手，返回 0 时连接已建立
  if (connect(conn_fd, (struct sockaddr *)&server_addr, sizeof(server_addr)) < 0) {
    perror("connect error");
    close(conn_fd);
    return -1;
  }

  const char *msg = "Hello, server!\n";
  write(conn_fd, msg, strlen(msg));  // 用 strlen，不要手写长度

  char buffer[BUFFER_SIZE];
  bzero(buffer, sizeof(buffer));
  int n = read(conn_fd, buffer, sizeof(buffer) - 1);
  if (n < 0) {
    perror("read error");
    close(conn_fd);
    return -1;
  } else if (n == 0) {
    printf("server closed connection\n");
  } else {
    printf("received: %s", buffer);
  }

  close(conn_fd);
  return 0;
}
```

客户端没有 `bind` 也没有 `listen`：内核会在 `connect` 时自动分配一个临时端口（ephemeral port）。`connect` 返回 0 时，三次握手已经完成，双方可以直接读写。

两个地址转换函数方向正好相反，别记混：

| 函数        | 方向            | 用在哪端            |
| ----------- | --------------- | ------------------- |
| `inet_pton` | 字符串 → 二进制 | 客户端填 `sin_addr` |
| `inet_ntoa` | 二进制 → 字符串 | 服务器打印对端 IP   |

## 编译与验证

```bash
gcc server.c -o server && ./server
```

另开一个终端，用 `nc` 当客户端最省事：

```bash
nc 127.0.0.1 8080
```

随便敲几个字符回车，服务器会打印出来并原样回显给你。想确认端口确实在监听：

```bash
ss -tlnp | grep 8080
```

也可以直接跑配套的 `client` 程序，它会连上、发一句 `Hello, server!`、打印回显后关闭。

## 三个容易搞错的地方

### 1. 两个 fd 的分工

```
listen_fd ── 只负责 accept，永远不读数据
    │
    ├── conn_fd_1 ── 和客户端 1 通信
    ├── conn_fd_2 ── 和客户端 2 通信
    └── ...
```

对 `listen_fd` 调 `read` 是没有意义的（会失败）。它唯一的用途就是 `accept`。这个区分在下一篇写多路复用时非常关键——`select`/`epoll` 里必须把 `listen_fd` 和 `conn_fd` 分开处理。

### 2. `read` 的三种返回值

| 返回值 | 含义                 | 该怎么做                             |
| ------ | -------------------- | ------------------------------------ |
| `> 0`  | 读到了 n 个字节      | 处理数据，但别假设这就是一条完整消息 |
| `0`    | 对端关闭（收到 FIN） | 关闭本端 fd，从监听集合里移除        |
| `-1`   | 出错，看 `errno`     | `EINTR` 重试，其他情况关闭连接       |

新手最常犯的错是只判断 `> 0`，把 `0` 和 `-1` 都当成"没数据"，结果对端断开后程序空转，CPU 直接拉满。

### 3. TCP 是字节流，不是消息流

代码里 `printf("received: %s", buffer)` 看着没问题，因为演示用的是一问一答的短消息。但严格来说这是不安全的：

- `read` 返回 1024 字节时，`buffer` 里没有 `'\0'`，`%s` 会越界读——所以上面用了 `sizeof(buffer) - 1` 留出一个字节；
- 更重要的是，**TCP 没有消息边界**。客户端 `send` 两次，服务器可能一次 `read` 就全收到了（粘包）；客户端 `send` 一次 5000 字节，服务器可能分三次才读完（半包）。

真实协议必须自己定界：要么长度前缀（先读 4 字节长度，再读 body），要么分隔符（如 HTTP 的 `\r\n\r\n`），要么定长。

## 这个版本的天花板

这段代码能跑，但离"服务器"还差得远：

- **只能服务一个客户端。** `accept` 在循环外，接完一个就一直卡在 `read` 上，第二个客户端连都连不进来；
- **客户端一断开，服务器就退出。** 因为它 `break` 出了循环，直接 `return 0`；
- **阻塞是致命的。** 一个连上来却一直不发数据的客户端，会让整个进程永远停在 `read` 上。

想让多个客户端同时在线，有三条路：

| 方案        | 做法                                   | 优点                           | 缺点                                      |
| ----------- | -------------------------------------- | ------------------------------ | ----------------------------------------- |
| 多进程      | 每来一个连接 `fork` 一个子进程         | 隔离性最好，一个崩了不影响别人 | 进程太重，切换开销大，几千个就撑不住      |
| 多线程      | 每来一个连接 `pthread_create` 一个线程 | 比进程轻，共享内存方便         | 默认 8MB 栈，一万个连接就是 80GB 虚拟内存 |
| IO 多路复用 | 一个线程 + `select`/`poll`/`epoll`     | 一个线程管上万连接             | 编程模型复杂，业务代码要写成状态机        |

前两种是"堆资源"，连接数一上去就撞墙，这就是经典的 C10K 问题。第三种是"换思路"——不再让线程去等连接，而是让内核告诉"哪些连接就绪了"。

下一篇就从这个 `accept` 的阻塞点出发，讲清楚 `select`、`poll`、`epoll` 三种 IO 多路复用是怎么把"一人等一个连接"变成"一人等一万个连接"的。

---

代码地址：<https://github.com/foolwei-code/netWorking-Tutorial/tree/main/netWorking-Programming>
