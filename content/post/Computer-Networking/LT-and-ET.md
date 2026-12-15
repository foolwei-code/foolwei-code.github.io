+++
date = '2026-12-15T19:27:17+08:00'
draft = false
title = 'epoll 的 LT 与 ET：水平触发和边缘触发'
summary = '同一份数据、同一个 epoll_wait，为什么 LT 反复通知而 ET 只通知一次？从内核的就绪链表讲清两种触发语义，再用 strace 实测 ET 的两条铁律：fd 非阻塞、一次通知循环读到 EAGAIN'
weight = 3
+++

## 从一个「只读到一半」的现象说起

上一篇的 epoll 服务器默认工作在 LT（水平触发）模式。这次我们做个实验：把服务端每次 `read` 的长度改成 4 字节（`BUFFER_SIZE 5`，`read` 时留 1 字节给 `'\0'`），客户端一次发来 14 个字节的 `Hello, server!`。

LT 模式下，服务端把 14 个字节分 4 次读完，屏幕上整整齐齐打印出 4 行：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215200126351.png)

把注册事件从 `EPOLLIN` 换成 `EPOLLIN | EPOLLET`（边缘触发，ET），同样的客户端、同样的数据，服务端却只打印了一行 `Hell` 就再也没动静了：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215200129485.png)

剩下的 `o, server!` 去哪了？是 ET 把数据弄丢了吗？——**没有丢，它们还躺在内核的接收缓冲区里**，只是 `epoll_wait` 不再返回这个 fd 了。

这两张图就是这篇文章要回答的问题。先把结论放在最前面，它也是全文的地图：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215200057388.png)

一句话主线：**LT 和 ET 的区别不在「快慢」，而在「内核什么时候通知你」**。LT 是状态语义——只要缓冲区里还有数据，每次 `epoll_wait` 都会返回它；ET 是变化语义——只在「从没数据到有数据」的跳变时通知一次。ET 那张截图只读到一半，不是 ET 的错，是代码在 ET 下只 `read` 了一次。

## 两份代码只差一个标志位

实验代码在 `epoll_trigger_mode` 目录下，两份服务端几乎一模一样，注册事件时只差一个标志位：

```c
// LT_mode.c：不设 EPOLLET，默认就是水平触发
event.events = EPOLLIN;

// ET_mode.c：加一个 EPOLLET，变成边缘触发
event.events = EPOLLIN | EPOLLET;
```

`BUFFER_SIZE 5` 配合 `read(fd, buf, BUFFER_SIZE - 1)`，每次只读 4 字节——这是为了放大差异故意设的，真实服务里缓冲区通常是 4KB 起步。

两份代码真正的差别有三处，也是理解 LT/ET 的三把钥匙：

| 差异点    | LT_mode.c              | ET_mode.c                                    |
| --------- | ---------------------- | -------------------------------------------- |
| 注册事件  | `EPOLLIN`              | `EPOLLIN \| EPOLLET`                         |
| 怎么读    | 每次通知只 `read` 一次 | 一次通知里循环 `read` 到 `EAGAIN`            |
| fd 阻塞性 | 阻塞 fd 也没问题       | 必须非阻塞（`O_NONBLOCK` 或 `MSG_DONTWAIT`） |

后两处不是「风格选择」，而是被第一处逼出来的。下面先看内核为什么会有这两种通知方式。

## 内核到底什么时候通知你

`epoll` 实例在内核里有两件核心家具：

- **红黑树**：保存你通过 `epoll_ctl(ADD)` 注册进来的所有 fd；
- **就绪链表**（`rdllist`）：保存「当前已经就绪、等着被 `epoll_wait` 取走」的 fd。

一次完整的事件流转是这样的：

1. 网卡收到数据 → 协议栈把数据放进 socket 的接收队列 → 唤醒这个 socket 等待队列上的回调 `ep_poll_callback`；
2. 回调把这个 fd 对应的节点挂进**就绪链表**，并叫醒正在 `epoll_wait` 上睡觉的进程；
3. `epoll_wait` 把就绪链表里的事件拷给用户态，返回就绪个数 `nfds`。

关键分岔在**第 3 步之后**：

- **LT**：上报之后，只要事件里没有 `EPOLLET`，内核会把这个节点**重新放回就绪链表**；下一次 `epoll_wait` 会再次对它调用 `ep_item_poll` 检查当前状态——缓冲区还有数据，就再上报一次。你读一次只拿走 4 字节，还剩 10 字节，那就再通知你一次，直到你读完为止。
- **ET**：上报之后**不放回**。只有下一次 `ep_poll_callback` 被触发（新数据到达、对端关闭等状态变化）时，这个 fd 才会重新进就绪链表；缓冲区里就算还剩数据，也没有人再去检查它。

换句话说：**LT 是「每次都重新查状态」，ET 是「只在状态变化时被回调叫醒」**。打个比方，LT 像前台一遍遍喊「还有快递没取」，你不取完它就一直喊；ET 像门铃只按一次，你得自己下楼把这一批快递全拿完，剩下的不会有人再按铃。（类比到此为止，后面一律用「就绪链表 / 通知」说话。）

把同一份 14 字节数据放进这两种模式里，节奏一目了然：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215200101480.png)

所以 ET 只通知一次不是 bug，是语义。它把「还有没有剩余数据」的检查责任，从内核交给了你的代码。

## ET 的两条铁律

### 铁律一：一次通知，循环读到 EAGAIN

ET 只给一次通知，内核也不会告诉你「还有没有没读完的」。那怎么知道读完了？——**读到 `read` 返回 `-1` 且 `errno == EAGAIN` 为止**。`EAGAIN`（在 Linux 上和 `EWOULDBLOCK` 是同一个值）的意思是「现在没数据可读了」，它才是循环的出口。

如果只 `read` 一次会怎样？就是开头第二张截图：

```c
// 错误写法：ET 下只 read 一次
int n = read(fd, buffer, BUFFER_SIZE - 1);
if (n > 0) {
  buffer[n] = '\0';
  printf("Received data: %s\n", buffer);
}
```

服务端只拿走 `Hell`，剩下 10 字节留在内核缓冲区。没有新数据到达，就没有新的边沿，`epoll_wait` 再也不会返回这个 fd。我在服务器上复现了这个现象：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215200108392.png)

先发 `Hello, server!`，服务端只打印 `Hell`；隔一会儿再发 1 个字节 `X`，新边沿来了，服务端才被叫醒，但也只读走 `o, s`；客户端关闭连接时再通知一次，读走 `erve`；最后的 `r!X` 始终没被读走。

这就是 ET 最反直觉的地方：**数据没丢，但对你来说像丢了一样**——它既不在你的用户态缓冲区里，也不会再提醒你。

### 铁律二：fd 必须非阻塞

为什么必须非阻塞？因为循环读的**最后一次 `read` 必然是「没数据可读」**的那一次：

- 如果是非阻塞 fd：这次 `read` 立刻返回 `-1` + `EAGAIN`，循环体优雅退出，回到 `epoll_wait`；
- 如果是阻塞 fd：这次 `read` 会**一直睡下去**，直到对端再发数据或关闭连接。

单线程的事件循环里，一个连接卡在 `read` 上，意味着所有连接都停摆。我在服务器上把 ET 代码里的 `set_nonblocking(client_fd)` 注释掉跑了一次，`strace -T`（显示每个系统调用的耗时）记录得很清楚：

```text
read(5, "r!", 4)   = 2 <0.000017>
read(5, "", 4)     = 0 <1.599519>      ← 第 5 次 read 卡了 1.6 秒，直到 A 关闭连接
```

这 1.6 秒里，第二个客户端 B 已经连上来并发了数据，但服务端一直卡在客户端 A 的 `read` 上，直到 A 关闭连接才腾出手去 `accept` B：

```text
accept(3, ..., {sin_port=htons(32776)}) = 5 <0.000030>   ← A 关闭之后才轮到 B
```

这也解释了为什么 LT 的示例代码可以放心用阻塞 fd：LT 每次 `epoll_wait` 返回都保证「此刻至少可读」，只读一次不会阻塞。但注意，**LT 如果也想循环读到空，同样必须把 fd 设为非阻塞**——这个约束是「循环读」带来的，不是 ET 独有的。

如果不想改 fd 属性，也可以像原始 ET 代码那样每次 `recv(..., MSG_DONTWAIT)`，效果一样，但它只对这一次调用生效；更稳妥的做法还是 `accept` 之后统一把连接 fd 设为 `O_NONBLOCK`（或者直接用 `accept4(..., SOCK_NONBLOCK)`）。

两条铁律合起来，就是 ET 模式下一个连接的完整处理流程：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215200104972.png)

## 完整代码

下面两份代码是在实验代码基础上整理过的版本：修正了端口复用选项、补上 `EINTR` 处理和 `epoll_wait` 返回值检查、去掉没用到的 `argc/argv`，`gcc -Wall -Wextra -Werror` 零警告。实测环境 Ubuntu 24.04，内核 6.8，gcc 13.3。

### LT 版本

```c
#include <arpa/inet.h>
#include <errno.h>
#include <stdio.h>
#include <strings.h>
#include <sys/epoll.h>
#include <sys/socket.h>
#include <unistd.h>

#define SERVER_PORT 8080
#define BUFFER_SIZE 5
#define MAX_EVENTS 10

int main(void) {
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

  // 端口复用：只解决 TIME_WAIT 期间重启 bind 失败的问题，
  // 不会让两个进程同时监听 8080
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

  int epoll_fd = epoll_create1(0);
  if (epoll_fd < 0) {
    perror("epoll_create1 error");
    close(listen_fd);
    return -1;
  }

  struct epoll_event event;
  event.events = EPOLLIN;  // 不设 EPOLLET，就是水平触发（LT）
  event.data.fd = listen_fd;
  if (epoll_ctl(epoll_fd, EPOLL_CTL_ADD, listen_fd, &event) < 0) {
    perror("epoll_ctl error");
    close(listen_fd);
    close(epoll_fd);
    return -1;
  }

  struct epoll_event events[MAX_EVENTS];
  while (1) {
    int nfds = epoll_wait(epoll_fd, events, MAX_EVENTS, -1);
    if (nfds < 0) {
      if (errno == EINTR) continue;  // 被信号打断，重来
      perror("epoll_wait error");
      break;
    }

    for (int i = 0; i < nfds; i++) {
      if (events[i].data.fd == listen_fd) {
        // 监听 fd 就绪：接受新连接
        struct sockaddr_in client_addr;
        socklen_t client_addr_len = sizeof(client_addr);
        int client_fd = accept(listen_fd, (struct sockaddr *)&client_addr,
                               &client_addr_len);
        if (client_fd < 0) {
          perror("accept error");
          continue;
        }
        event.events = EPOLLIN;  // 客户端连接同样用 LT
        event.data.fd = client_fd;
        if (epoll_ctl(epoll_fd, EPOLL_CTL_ADD, client_fd, &event) < 0) {
          perror("epoll_ctl error");
          close(client_fd);
        }
        continue;
      }

      // 普通连接：每次通知只读一次，读多少算多少
      char buffer[BUFFER_SIZE];
      bzero(buffer, BUFFER_SIZE);
      int n = read(events[i].data.fd, buffer, BUFFER_SIZE - 1);
      if (n < 0) {
        if (errno == EINTR) continue;
        perror("read error");
        close(events[i].data.fd);  // close 会自动把 fd 从 epoll 里摘掉
      } else if (n == 0) {
        // 对端关闭
        close(events[i].data.fd);
      } else {
        buffer[n] = '\0';
        printf("Received data: %s\n", buffer);
      }
    }
  }

  close(listen_fd);
  close(epoll_fd);
  return 0;
}
```

LT 版本里值得注意的三处：

- `event.events = EPOLLIN;` 没有 `EPOLLET`，就是 LT；
- 每次通知只 `read` 一次——因为 LT 保证「还有数据会再通知」，没必要在这一次里硬读完；
- `close(fd)` 之后没有 `epoll_ctl(DEL)`：Linux 上 `close` 会自动把 fd 从所有 epoll 集合里摘掉（前提是这个 fd 没有被 `dup` 过）。

### ET 版本

```c
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <strings.h>
#include <sys/epoll.h>
#include <sys/socket.h>
#include <unistd.h>

#define SERVER_PORT 8080
#define BUFFER_SIZE 5
#define MAX_EVENTS 10

// 把 fd 设为非阻塞：ET 模式下这是硬性前提
static void set_nonblocking(int fd) {
  int flags = fcntl(fd, F_GETFL, 0);
  if (flags < 0) return;
  fcntl(fd, F_SETFL, flags | O_NONBLOCK);
}

int main(void) {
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

  int epoll_fd = epoll_create1(0);
  if (epoll_fd < 0) {
    perror("epoll_create1 error");
    close(listen_fd);
    return -1;
  }

  struct epoll_event event;
  event.events = EPOLLIN;  // 监听 fd 保持 LT：accept 一次就够
  event.data.fd = listen_fd;
  if (epoll_ctl(epoll_fd, EPOLL_CTL_ADD, listen_fd, &event) < 0) {
    perror("epoll_ctl error");
    close(listen_fd);
    close(epoll_fd);
    return -1;
  }

  struct epoll_event events[MAX_EVENTS];
  while (1) {
    int nfds = epoll_wait(epoll_fd, events, MAX_EVENTS, -1);
    if (nfds < 0) {
      if (errno == EINTR) continue;
      perror("epoll_wait error");
      break;
    }

    for (int i = 0; i < nfds; i++) {
      if (events[i].data.fd == listen_fd) {
        struct sockaddr_in client_addr;
        socklen_t client_addr_len = sizeof(client_addr);
        int client_fd = accept(listen_fd, (struct sockaddr *)&client_addr,
                               &client_addr_len);
        if (client_fd < 0) {
          perror("accept error");
          continue;
        }
        set_nonblocking(client_fd);        // 硬性前提：非阻塞
        event.events = EPOLLIN | EPOLLET;  // 边缘触发
        event.data.fd = client_fd;
        if (epoll_ctl(epoll_fd, EPOLL_CTL_ADD, client_fd, &event) < 0) {
          perror("epoll_ctl error");
          close(client_fd);
        }
        continue;
      }

      // ET 的正确读法：一次通知，循环读到 EAGAIN 为止
      int fd = events[i].data.fd;
      while (1) {
        char buffer[BUFFER_SIZE];
        bzero(buffer, BUFFER_SIZE);
        int n = read(fd, buffer, BUFFER_SIZE - 1);
        if (n > 0) {
          buffer[n] = '\0';
          printf("Received data: %s\n", buffer);
          continue;  // 还有可能没读完，继续读
        }
        if (n == 0) {
          // 对端关闭
          close(fd);
          break;
        }
        // n < 0：看 errno 决定下一步
        if (errno == EINTR) continue;  // 被信号打断，重试
        if (errno == EAGAIN || errno == EWOULDBLOCK) {
          break;  // 缓冲区读干净了，退出循环，回去等下一次通知
        }
        perror("read error");
        close(fd);
        break;
      }
    }
  }

  close(listen_fd);
  close(epoll_fd);
  return 0;
}
```

ET 版本多出来的都是「铁律」的落地：

- `set_nonblocking(client_fd)`：`accept` 之后立刻把连接 fd 设为非阻塞；
- `event.events = EPOLLIN | EPOLLET;`：注册边缘触发；
- `while (1)` 循环里按 `read` 的返回值分流：`n > 0` 继续读，`n == 0` 对端关闭，`n < 0` 时 `EINTR` 重试、`EAGAIN` 退出循环、其他错误才关闭连接。

## 验证：用 strace 看通知次数

光看打印结果，正确实现的 ET 和 LT 输出一模一样（都是 `Hell / o, s / erve / r!` 四行）。差别在 `epoll_wait` 被唤醒了多少次。客户端一次发送 `Hello, server!`，用 `strace` 跟踪两个服务端（为便于阅读，省略了 `data` 里那串 64 位地址）：

**LT**——每次 `epoll_wait` 返回后只 `read` 4 字节，同一个 fd 被反复通知：

```text
epoll_wait(4, [{events=EPOLLIN, data={u32=5, ...}}], 10, -1) = 1
read(5, "Hell", 4) = 4
epoll_wait(4, [{events=EPOLLIN, data={u32=5, ...}}], 10, -1) = 1
read(5, "o, s", 4) = 4
epoll_wait(4, [{events=EPOLLIN, data={u32=5, ...}}], 10, -1) = 1
read(5, "erve", 4) = 4
epoll_wait(4, [{events=EPOLLIN, data={u32=5, ...}}], 10, -1) = 1
read(5, "r!", 4)   = 2
epoll_wait(4, [{events=EPOLLIN, data={u32=5, ...}}], 10, -1) = 1
read(5, "", 4)     = 0        ← 对端关闭
```

**ET**——一次 `epoll_wait` 返回后，循环 `read` 把 4 块数据全读走，最后用一次 `EAGAIN` 收尾：

```text
epoll_wait(4, [{events=EPOLLIN, data={u32=5, ...}}], 10, -1) = 1
read(5, "Hell", 4) = 4
read(5, "o, s", 4) = 4
read(5, "erve", 4) = 4
read(5, "r!", 4)   = 2
read(5, 0x7ffcc569ce43, 4) = -1 EAGAIN (Resource temporarily unavailable)   ← 读干净了
epoll_wait(4, [{events=EPOLLIN, data={u32=5, ...}}], 10, -1) = 1
read(5, "", 4)     = 0        ← 对端关闭
```

| 指标                             | LT       | ET（正确写法）   | ET（只 read 一次）            |
| -------------------------------- | -------- | ---------------- | ----------------------------- |
| 读数据时的 `epoll_wait` 返回次数 | 4        | 1                | 1                             |
| `read` 成功次数                  | 4        | 4                | 1                             |
| 读到 `EAGAIN`                    | 不需要   | 1 次（退出循环） | 0                             |
| 数据结果                         | 全部读出 | 全部读出         | 只读出 `Hell`，剩 10 字节滞留 |

回到开头的第二张截图：它展示的其实是「ET + 只 read 一次」的**错误写法**，不是 ET 的正确行为。把读法改对之后，ET 打印出来的内容和 LT 一模一样，只是唤醒次数从 4 次变成了 1 次。

## LT 和 ET 怎么选

| 维度       | LT（水平触发）                        | ET（边缘触发）                     |
| ---------- | ------------------------------------- | ---------------------------------- |
| 通知语义   | 状态：可读就通知                      | 变化：状态跳变才通知               |
| 一次没读完 | 下次 `epoll_wait` 继续返回            | 不再通知，等新数据                 |
| fd 要求    | 阻塞/非阻塞皆可（循环读则必须非阻塞） | 必须非阻塞                         |
| 读法       | 读一次或循环读都行                    | 必须循环读到 `EAGAIN`              |
| 主要风险   | 不读就一直空转                        | 没读干净就「失联」                 |
| 代码复杂度 | 低                                    | 高，每个事件都要写「读干净」的循环 |
| 典型使用者 | Redis、muduo、libevent（默认）        | Nginx、libevent（`EV_ET`）         |

几点实话：

- **ET 并不「更快」。** 同样的数据，两边 `read` 的次数一样；ET 省掉的是中间几次 `epoll_wait` 返回和重复通知，而不是数据拷贝。它的收益是在「一次通知处理一批数据」的场景下减少系统调用往返；代价是每个 fd 都要自己保证读到 `EAGAIN`，漏一处就是线上事故。
- **LT 也不「慢」。** LT 只对就绪的 fd 通知，不会因为连接总数大就变慢——上一篇说的 O(k) 依然成立。LT 的问题只有一个：你收到通知却不读，它就会一直叫你。
- **默认用 LT 就够了。** 除非你有明确的理由（比如像 Nginx 那样对每个连接的状态机有完全控制，想压榨每一次唤醒），否则 ET 带来的复杂度远大于收益。

## 边界与踩坑清单

按踩到的痛苦程度排序：

1. **ET 下 `listen_fd` 只 `accept` 一次会漏连接。** 多个连接同时完成握手，在监听队列里可能只产生一次「可读」边沿；ET 下要循环 `accept` 到 `EAGAIN`，并且 `listen_fd` 也要非阻塞。本文代码让 `listen_fd` 保持 LT，所以 `accept` 一次是安全的——这是有意为之，不是忘了改。
2. **`EPOLLOUT` 别乱注册。** 发送缓冲区通常是空的，`EPOLLOUT` 几乎一直就绪：LT 下注册了它就会不停返回、CPU 空转。正确做法是「要写时才用 `EPOLL_CTL_MOD` 打开 `EPOLLOUT`，写完立刻关掉」。
3. **ET 不是「恰好通知一次」的承诺。** 内核可能合并事件，也可能有假唤醒（`EPOLLERR` / `EPOLLHUP` 总是会被报告）。代码必须能容忍「收到事件但 `read` 立刻返回 `EAGAIN`」。
4. **`close` 会自动把 fd 从 epoll 里摘掉，但仅限没有 `dup` 过的 fd。** 如果 fd 被复制过，必须显式 `epoll_ctl(DEL)`，否则会留下悬空的监听项。
5. **ET 循环里读到 `0` 要立刻 `close` 并 `break`。** `0` 是对端关闭（FIN），不是「暂时没数据」；继续 `read` 只会拿到一串 `0`。
6. **`EINTR` 要重试。** `epoll_wait`、`read`、`accept` 都可能被信号打断，直接当成错误处理会把正常连接关掉。
7. **`SO_REUSEPORT` 不是端口复用。** 原始代码用的是 `SO_REUSEPORT`，结果 LT_mode 和 ET_mode 可以同时绑在 8080 上（实测 `ss -tlnp` 能看到两个进程都在 LISTEN），内核按四元组哈希把新连接分给其中一个——你根本不知道连到了哪个服务，实验现象会乱成一锅粥。想解决 `TIME_WAIT` 重启失败，用的是 `SO_REUSEADDR`；改成它之后，第二个进程会老老实实报 `Address already in use`。
8. **`printf("%s")` 只适合演示。** 二进制数据里可能有 `'\0'`，`%s` 会截断；而且 TCP 是字节流，4 字节一次读到的不是「一条消息」——粘包、半包都要靠协议自己定界（长度前缀或分隔符）。

## 小结

- **语义**：LT 是「状态」——只要还就绪，每次都通知；ET 是「变化」——只在状态跳变时通知一次。
- **代价**：ET 把「还有没有剩余数据」的检查从内核转移给了你的代码，所以有了两条铁律——**fd 非阻塞**、**一次通知循环读到 `EAGAIN`**。
- **取舍**：默认 LT 足够好用；ET 是给「愿意为每一次唤醒负责」的人准备的。

理解了这两种触发模式，后面的 Reactor 就顺理成章了：事件循环拿到的每一个就绪事件，都要按「读干净 → 解码 → 处理 → 回写」的套路处理，而 ET 只是把「读干净」从可选变成了必须。

---

代码地址：<https://github.com/foolwei-code/netWorking-Tutorial/tree/main/netWorking-Programming>
