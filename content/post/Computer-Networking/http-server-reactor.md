+++
date = '2026-12-15T21:16:00+08:00'
draft = false
title = 'HTTP 服务器（二）：在 Reactor 上封装 http_conn_t'
summary = 'Reactor 只管「谁就绪」，HTTP 的复杂度全在连接对象里。把 connection_t 升级成 http_conn_t，塞进读写缓冲区、解析游标、状态机、mmap 的文件和空闲超时；一个 GET 请求从 EPOLLIN 到 EPOLLOUT 再回到 EPOLLIN，六步走完。同时把参考游双书写的原始代码里 7 个真实存在的问题逐条修掉——它实测连一个正常的 GET / 都返回 400'
weight = 8
+++

## 从 connection_t 到 http_conn_t

第一篇的 Reactor 骨架是这样的：事件循环 `epoll_wait` 拿到就绪事件，通过 `data.ptr` 找到连接对象，再调它的 `read_cb` / `write_cb`。回显服务器里连接对象只有读写缓冲区和三个回调，因为「收到什么就发什么」不需要记住任何语义。

HTTP 完全不一样。一个连接上可能：

- 读到了半个请求（等下一次 `EPOLLIN`）；
- 读到了两个粘在一起的请求（流水线）；
- 响应头发了一半，发送缓冲区满了（等下一次 `EPOLLOUT`）；
- 正在发送一个 mmap 映射的文件（要记住映射地址和长度，发完 `munmap`）；
- 发完响应后要判断这条连接是关还是留（`keep_alive`）；
- 空闲太久要被回收（`last_active`）。

这些状态全部属于「这一个连接」，所以全部塞进 `http_conn_t`，Reactor 本身一行不改：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215212054387.png)

字段按用途分四组：

| 分组 | 字段 | 作用 |
| --- | --- | --- |
| 连接 | `fd` / `is_listening` | 监听连接和客户端连接复用同一个结构体；监听连接 `is_listening = 1`，`read_cb` 指向 `accept_callback` |
| 读缓冲 | `read_buf[8192]` / `read_idx` / `checked_idx` / `start_line` | 已读到的末尾、正在分析的字符、当前行的起点（第三篇细讲） |
| 写缓冲 | `write_buf[2048]` / `write_idx` / `bytes_to_send` / `bytes_have_send` / `iv[2]` / `iv_count` | 响应头拼在 `write_buf`；`iv[0]` 指向头，`iv[1]` 指向正文（文件页或请求体）；`writev` 一次发两块 |
| 解析结果 | `method` / `url` / `version` / `http_minor` / `content_length` / `has_host` / `keep_alive` / `body_offset` / `request_len` | 请求行和头部解析出来的东西，供 `do_request` 和 `process_write` 使用 |
| 文件 | `real_file[512]` / `file_stat` / `file_address` / `file_size` | 静态文件路径、`stat` 结果、`mmap` 地址和长度 |
| 状态 | `check_state` / `read_cb` / `write_cb` | 主状态机当前状态 + 两个回调 |
| 超时 | `last_active` / `prev` / `next` | 空闲超时扫描用的双向链表节点 |

监听连接也复用了这个结构体：`conn_new` 创建后把 `is_listening` 置 1、`read_cb` 指向 `accept_callback`，事件循环就不需要写 `if (fd == listen_fd)` 这种特殊判断了——和 Reactor 那篇的分发思路完全一致。

## 一个 GET 请求的一生

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215212043558.png)

把这张图翻译成函数调用链，就是六步：

1. **`EPOLLIN` → `read_callback`**：`recv` 把字节追加到 `read_buf + read_idx`，更新 `read_idx`，然后调 `process_request`。
2. **`process_request` → `process_read`**：FSM 解析，可能返回 `NO_REQUEST`（数据不够，回去继续等读）或者一个完整结果（`FULL_REQUEST` 等）。
3. **`FULL_REQUEST` → `do_request`**：拼出 `./www` 下的真实路径，`stat` 检查，`mmap` 映射文件，返回 `FILE_REQUEST`。
4. **`process_write`**：组装响应头到 `write_buf`；`iv[0] = 响应头`，`iv[1] = mmap 地址 + 文件长度`，`bytes_to_send = 头长 + 文件长`；`epoll_mod(fd, EPOLLOUT)` 切到可写。
5. **`EPOLLOUT` → `write_callback`**：`writev(fd, iv, iv_count)` 把两块一起发出去；没发完就按已写字节推进 `iv`，留在 `EPOLLOUT` 等下次。
6. **发完 → `finish_response`**：`munmap` 文件；`keep_alive` 为假就关连接，为真就重置解析状态、把缓冲区里粘着的下一个请求 `memmove` 到开头、切回 `EPOLLIN` 并立刻再解析一次。

有两个设计点值得单独说：

- **响应头在 `write_buf`，响应体不拷贝**。文件内容通过 `mmap` 直接映射成内存，`iv[1].iov_base` 指向映射页；请求体回显（`POST /echo`）更省事，`iv[1]` 直接指向 `read_buf + body_offset`。**整个响应过程没有一次 `memcpy` 正文**，只有一次 `writev` 系统调用（发不完才多次）。
- **同一时刻只注册 `EPOLLIN` 或 `EPOLLOUT` 之一**。这和 Reactor 那篇的理由一样：发送缓冲区通常为空，同时注册 `EPOLLOUT` 会让 LT 模式下的 `epoll_wait` 疯狂空转。代价是每次读写切换多一次 `epoll_ctl(MOD)`，完全值得。

## 原始代码里修掉的 7 个问题

仓库里原本有一份参考游双《Linux高性能服务器编程》写的 `http_server.c`。它结构很完整：`http_conn_t`、`parse_line`、主状态机、`mmap + writev` 都有。但实测下来，**一个完全正常的 `GET / HTTP/1.1` 也会收到 `400 Bad Request`**：

```text
$ curl -si http://127.0.0.1:8080/
HTTP/1.1 400 Bad Request
Content-Length: 68
Connection: keep-alive
Content-Type: text/html

Your request has bad syntax or is inherently impossible to satisfy.
```

于是把整份代码逐函数过了一遍，一共修了 7 处。前 3 个是「正常请求就会踩到」的硬伤，后 4 个是「压测或恶意请求才会暴露」的隐患。

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215212629746.png)

### ① 请求行解析错位：任何请求都 400

原始 `parse_request_line` 想复用 `conn->method` 当游标：

```c
conn->method = strpbrk(text, " \t");
if (!conn->method) return BAD_REQUEST;
*conn->method++ = '\0';

if (strcasecmp(text, "GET") == 0) {
    /* 可以扩展 POST 等 */
} else {
    return BAD_REQUEST;
}

conn->method += strspn(conn->method, " \t");
conn->url = strpbrk(conn->method, " \t");
```

问题在于 `*conn->method++ = '\0'` 之后，`conn->method` 指向的是**分隔符的下一个字符**（也就是 URL 的 `/`），而不是方法字符串本身（方法字符串在 `text` 里）。于是 `conn->url` 找到的是 URL 和版本之间的空格，`conn->version = strpbrk(conn->url, " \t")` 在 `"HTTP/1.1"` 里再也找不到空格，直接 `return BAD_REQUEST`。

修正版老老实实按三段切：

```c
/* 方法 */
while (*p && *p != ' ' && *p != '\t') p++;
if (*p == '\0') return BAD_REQUEST;
*p++ = '\0';
conn->method = text;

/* URL */
while (*p == ' ' || *p == '\t') p++;
if (*p == '\0') return BAD_REQUEST;
conn->url = p;
while (*p && *p != ' ' && *p != '\t') p++;
if (*p == '\0') return BAD_REQUEST; /* 缺少版本号 */
*p++ = '\0';

/* 版本 */
while (*p == ' ' || *p == '\t') p++;
if (*p == '\0') return BAD_REQUEST;
if (strpbrk(p, " \t") != NULL) return BAD_REQUEST; /* 版本号后面还有多余字段 */
conn->version = p;
```

顺手把「只认 GET」改成「GET/HEAD/POST 之外回 405」，把「只认 HTTP/1.1」改成「HTTP/1.0 / 1.1 之外回 505」——**错误码要精确**，不能什么都回 400。

### ② 长连接释放后仍访问 conn（use-after-free）

原始 `write_callback` 末尾：

```c
if (conn->bytes_to_send == 0) {
    epoll_mod(fd, EPOLLIN, conn); // 长连接重置读取状态
    if (!conn->linger) conn_free(conn);
    // 长连接需要重置 buffer 索引
    conn->read_idx = 0; conn->checked_idx = 0; conn->start_line = 0;
    conn->write_idx = 0;
    conn->check_state = CHECK_STATE_REQUESTLINE;
}
```

`conn_free(conn)` 已经 `close(fd)` + `free(conn)` 了，后面还继续往 `conn->read_idx` 写。短连接（`Connection: close` 或 HTTP/1.0）每次都会走这条路径——堆内存被改写，轻则状态错乱，重则崩溃。

修正版把「发完之后干什么」独立成 `finish_response`，第一件事就是判断：

```c
static void finish_response(http_conn_t *conn) {
  int keep = conn->keep_alive;

  if (conn->file_address) {
    munmap(conn->file_address, conn->file_size);
    conn->file_address = NULL;
    conn->file_size = 0;
  }
  if (!keep) {
    conn_free(conn);
    return; /* 连接已经释放，后面什么都不碰 */
  }
  /* 只有活着的长连接才重置状态 */
  ...
}
```

顺带把 `finish_response` 作为所有响应结束路径的唯一出口，`munmap`、状态重置、流水线剩余字节处理都集中在一处。

### ③ 403 没有响应分支，客户端永久挂起

原始 `process_write` 只处理了 `INTERNAL_ERROR`、`BAD_REQUEST`、`NO_RESOURCE`、`FILE_REQUEST`，其余 `default: return;`。而 `do_request` 在文件不可读时返回 `FORBIDDEN_REQUEST`——于是 `process_write` 直接返回，`bytes_to_send` 还是 0，`read_callback` 紧接着 `epoll_mod(EPOLLOUT)`。

`write_callback` 一进来看到 `bytes_to_send == 0`，就当作「发送完毕」，切回 `EPOLLIN`，然后（如果是长连接）什么也没发给客户端，客户端就一直等。**一个 `default: return` 就能让连接永久挂起**。

修正版把 `HTTP_CODE` 枚举扩到 13 个，每个都有对应的响应分支：`400 / 403 / 404 / 405 / 413 / 431 / 500 / 501 / 505` 统一走 `build_error_response`，错误正文是一段完整的小 HTML 页面，带 `Content-Length`。

### ④ mmap 从不 munmap，空文件映射失败

原始 `do_request`：

```c
int fd = open(conn->real_file, O_RDONLY);
conn->file_address = (char *)mmap(0, conn->file_stat.st_size, PROT_READ, MAP_PRIVATE, fd, 0);
close(fd);
return FILE_REQUEST;
```

- 没有检查 `mmap` 返回值：失败时是 `MAP_FAILED`（`(void *)-1`），`process_write` 会把 `-1` 当地址塞进 `iov_base`，`writev` 返回 `EFAULT`。
- 从来没有 `munmap`：每响应一次文件就泄漏一段虚拟内存映射，映射数到 `/proc/sys/vm/max_map_count` 就再也映射不上。
- 空文件 `mmap` 长度 0 会直接失败。

修正版：

```c
conn->file_size = (size_t)conn->file_stat.st_size;
conn->file_address = NULL;

/* HEAD 只要响应头，不需要映射文件内容 */
if (strcasecmp(conn->method, "HEAD") == 0 || conn->file_size == 0) return FILE_REQUEST;

int fd = open(conn->real_file, O_RDONLY);
if (fd < 0) return INTERNAL_ERROR;
void *addr = mmap(NULL, conn->file_size, PROT_READ, MAP_PRIVATE, fd, 0);
close(fd);
if (addr == MAP_FAILED) return INTERNAL_ERROR;
conn->file_address = (char *)addr;
return FILE_REQUEST;
```

`finish_response` 和 `conn_free` 里都做 `munmap`，HEAD 和 0 字节文件根本不映射。

### ⑤ 路径穿越、查询串、百分号编码

原始拼接路径就一行：

```c
snprintf(conn->real_file, 255, "%s%s", g_doc_root, conn->url);
```

三个问题：

- `GET /../etc/passwd`：`./www/../etc/passwd` 就是 `/etc/passwd`，**直接读走系统文件**。
- `GET /hello.txt?x=1`：查询串被当成文件名的一部分，`stat` 失败返回 404。
- `GET /%2e%2e/etc/passwd`：URL 编码后的 `..` 绕过了简单字符串检查。

修正版按顺序处理：**先去查询串，再做百分号解码，解码之后再检查 `..` 段**（因为 `%2e%2e` 解码后才会变成 `..`）：

```c
/* 去掉查询串（? 及其后面的内容） */
char *query = strchr(conn->url, '?');
if (query) *query = '\0';

/* 百分号解码；解码后可能产生新的 '..' 或 '/'，所以解码后由 do_request 统一检查 */
if (url_decode(conn->url) != 0) return BAD_REQUEST;
```

```c
static int has_dotdot_segment(const char *url) {
  const char *p = url;
  while ((p = strstr(p, "..")) != NULL) {
    int start_ok = (p == url || p[-1] == '/');
    int end_ok = (p[2] == '\0' || p[2] == '/');
    if (start_ok && end_ok) return 1;
    p += 2;
  }
  return 0;
}
```

`has_dotdot_segment` 只拒绝**整段等于 `..`** 的路径（`/..`、`/../x`、`/x/..`），所以 `/a..b.txt` 这种正常文件名不会被误伤。`url_decode` 遇到非法转义（`%zz`、`%` 结尾）或 `%00` 返回错误 → `400`。

另外目录请求 `/sub/` 统一追加 `index.html`（原始代码只特判了 `/` 这一种），权限检查从 `st_mode & S_IROTH`（判断「其他人可读」位，逻辑不对）改成 `S_ISREG` + `access(R_OK)`。

### ⑥ writev 的 EINTR 与脆弱的 iovec 更新

原始 `write_callback`：

```c
int bytes_write = writev(fd, conn->iv, conn->iv_count);
if (bytes_write <= 0) {
    if (errno != EAGAIN) conn_free(conn);
    return;
}
...
if (bytes_write >= conn->iv[0].iov_len) {
    bytes_write -= conn->iv[0].iov_len;
    conn->iv[0].iov_len = 0;
    conn->iv[1].iov_base = (char*)conn->iv[1].iov_base + bytes_write;
    conn->iv[1].iov_len -= bytes_write;
} else {
    conn->iv[0].iov_base = (char*)conn->iv[0].iov_base + bytes_write;
    conn->iv[0].iov_len -= bytes_write;
}
```

两个毛病：

- **EINTR 当错误**：`errno != EAGAIN` 就 `conn_free`，被信号打断一次就白白关掉一个正常连接。
- **iovec 推进只硬编码了「两块」**：错误响应只有 1 块 `iovec`（`iv[1]` 是 `NULL / 0`），写完之后代码仍然去算 `iv[1].iov_base + 0` 和 `iv[1].iov_len -= 0`，对 `NULL` 做指针算术是未定义行为；一旦以后响应块数变化，这套 `if/else` 立刻出错。

修正版统一成按「已写字节」循环推进：

```c
ssize_t n = writev(fd, conn->iv, conn->iv_count);
if (n < 0) {
  if (errno == EINTR) return;
  if (errno == EAGAIN || errno == EWOULDBLOCK) return; /* 发送缓冲区满，等下次 EPOLLOUT */
  perror("writev");
  conn_free(conn);
  return;
}
if (n == 0) return;

conn->bytes_have_send += (int)n;
conn->bytes_to_send -= (int)n;

/* 按写出去的字节数推进 iovec 数组 */
ssize_t left = n;
for (int i = 0; i < conn->iv_count && left > 0; i++) {
  if ((size_t)left >= conn->iv[i].iov_len) {
    left -= (ssize_t)conn->iv[i].iov_len;
    conn->iv[i].iov_len = 0;
  } else {
    conn->iv[i].iov_base = (char *)conn->iv[i].iov_base + left;
    conn->iv[i].iov_len -= (size_t)left;
    left = 0;
  }
}

if (conn->bytes_to_send == 0) finish_response(conn);
```

`write_callback` 开头也补了 `if (conn->bytes_to_send <= 0) { finish_response(conn); return; }` 的兜底。

### ⑦ 空闲长连接永不回收

原始 `main` 里 `epoll_wait(g_epoll_fd, events, MAX_EVENTS, -1)` 永久阻塞，连接对象建了就不管，没有任何超时逻辑。客户端连上来发一个请求然后静默，这条连接就永远占着 fd 和 8KB+ 的 `http_conn_t`。

修正版加了一条双向链表和超时扫描：

```c
struct epoll_event events[MAX_EVENTS];
while (1) {
  int n = epoll_wait(g_epoll_fd, events, MAX_EVENTS, 1000); /* 1 秒超时，顺便扫空闲连接 */
  ...
  for (int i = 0; i < n; i++) { ... }
  close_idle_connections();
}
```

```c
static void close_idle_connections(void) {
  time_t now = time(NULL);
  http_conn_t *conn = g_conn_head;
  while (conn) {
    http_conn_t *next = conn->next;
    if (now - conn->last_active > IDLE_TIMEOUT) {
      printf("Close idle connection fd=%d\n", conn->fd);
      conn_free(conn);
    }
    conn = next;
  }
}
```

`last_active` 在 `conn_new` 时初始化，在 `read_callback` 和 `write_callback` 入口更新。实测：`curl` 长连接停 31 秒后服务端打印 `Close idle connection fd=5`，客户端收到 EOF。

### 顺手补齐的零碎项

除了上面 7 个，还有一批小修正一并完成：

- 监听 fd 和客户端 fd 都设非阻塞；`accept` 循环到 `EAGAIN`，`EINTR` 时 `continue` 而不是 `break`。
- `epoll_add` 返回 `int` 并检查失败（`conn_free` 回收），不再忽略错误。
- `signal(SIGPIPE, SIG_IGN)`：对端提前关闭时 `writev` 会触发 `SIGPIPE`，默认行为是杀掉进程。
- 事件分发用 `else if`，避免 `read_cb` 释放连接后继续调 `write_cb`；`EPOLLERR | EPOLLHUP` 分支只释放非监听连接。
- 补 `Host` 校验（HTTP/1.1 必须有）、`Content-Length` 用 `strtol` 严格校验（`atoi` 会把 `abc` 解析成 0）、`Transfer-Encoding` 回 501。
- 响应头补 `Content-Type`（按扩展名给 MIME）、支持 HEAD、支持 `POST /echo`。

## 完整代码

修正后的 `http_server.c` 全文如下（`-Wall -Wextra -Werror -O2` 零警告）：

```c
/*
 * 单线程单 Reactor 实现的 HTTP 服务器
 *   - Reactor：一个线程 + 一个 epoll，在 EPOLLIN / EPOLLOUT 之间切换
 *   - FSM   ：请求行 → 请求头 → 请求体（见 process_read）
 *   - 静态文件：mmap + writev 发送；支持 Keep-Alive、空闲超时
 * 参考游双《Linux高性能服务器编程》的思路，并修正了原实现中的若干问题
 */
#include <arpa/inet.h>
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/epoll.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/uio.h>
#include <time.h>
#include <unistd.h>

#define SERVER_PORT 8080
#define READ_BUF_SIZE 8192
#define WRITE_BUF_SIZE 2048
#define MAX_EVENTS 1024
#define MAX_BODY_SIZE 4096
#define MAX_PATH_LEN 512
#define WEB_ROOT "./www"
#define IDLE_TIMEOUT 30 /* 秒：长连接空闲超过该值就关闭 */

/* ------------------ 状态机与结果码 ------------------ */
/* 主状态机：当前在解析请求的哪一部分 */
typedef enum CHECK_STATE {
  CHECK_STATE_REQUESTLINE = 0, /* 请求行 */
  CHECK_STATE_HEADER,          /* 请求头 */
  CHECK_STATE_CONTENT          /* 请求体 */
} CHECK_STATE;

/* 行读取状态 */
typedef enum LINE_STATUS { LINE_OK = 0, LINE_BAD, LINE_OPEN } LINE_STATUS;

/* 请求处理结果 */
typedef enum HTTP_CODE {
  NO_REQUEST = 0,        /* 数据不完整，继续读 */
  FULL_REQUEST,          /* 收到一个完整请求 */
  FILE_REQUEST,          /* 静态文件已就绪（mmap 完成） */
  ECHO_REQUEST,          /* POST /echo，回显请求体 */
  BAD_REQUEST,           /* 400 */
  FORBIDDEN_REQUEST,     /* 403 */
  NO_RESOURCE,           /* 404 */
  METHOD_NOT_ALLOWED,    /* 405 */
  PAYLOAD_TOO_LARGE,     /* 413 */
  HEADER_TOO_LARGE,      /* 431 */
  INTERNAL_ERROR,        /* 500 */
  NOT_IMPLEMENTED,       /* 501 */
  VERSION_NOT_SUPPORTED  /* 505 */
} HTTP_CODE;

struct http_conn;
typedef void (*handler_t)(int, struct http_conn *);

typedef struct http_conn {
  int fd;
  int is_listening;

  /* 读缓冲区与解析游标 */
  char read_buf[READ_BUF_SIZE];
  int read_idx;    /* read_buf 中已有数据的末尾 */
  int checked_idx; /* 当前正在分析的字符位置 */
  int start_line;  /* 当前行在 read_buf 中的起点 */

  /* 写缓冲区与聚集写 */
  char write_buf[WRITE_BUF_SIZE];
  int write_idx;
  int bytes_to_send;
  int bytes_have_send;
  struct iovec iv[2]; /* iv[0] = 响应头，iv[1] = 响应体（文件或请求体） */
  int iv_count;

  /* 解析结果 */
  char *method;
  char *url;
  char *version;
  int http_minor; /* 0 = HTTP/1.0，1 = HTTP/1.1 */
  int content_length;
  int has_host;
  int keep_alive;
  int body_offset; /* 请求体在 read_buf 中的起点 */
  int request_len; /* 本次请求在 read_buf 中占用的字节数 */

  CHECK_STATE check_state;
  handler_t read_cb;
  handler_t write_cb;

  /* 目标文件 */
  char real_file[MAX_PATH_LEN];
  struct stat file_stat;
  char *file_address;
  size_t file_size;

  /* 空闲超时 */
  time_t last_active;
  struct http_conn *prev;
  struct http_conn *next;
} http_conn_t;

static int g_epoll_fd = -1;
static const char *g_doc_root = WEB_ROOT;
static http_conn_t *g_conn_head = NULL; /* 所有客户端连接，用于空闲超时扫描 */

/* 错误响应正文 */
static const char *error_400_body =
    "<html><head><title>400 Bad Request</title></head><body><h1>400 Bad "
    "Request</h1><p>Your request has bad syntax or is inherently impossible "
    "to satisfy.</p></body></html>\n";
static const char *error_403_body =
    "<html><head><title>403 Forbidden</title></head><body><h1>403 "
    "Forbidden</h1><p>You do not have permission to get this "
    "resource.</p></body></html>\n";
static const char *error_404_body =
    "<html><head><title>404 Not Found</title></head><body><h1>404 Not "
    "Found</h1><p>The requested file was not found on this "
    "server.</p></body></html>\n";
static const char *error_405_body =
    "<html><head><title>405 Method Not Allowed</title></head><body><h1>405 "
    "Method Not Allowed</h1><p>This resource only supports GET / HEAD, or "
    "POST /echo.</p></body></html>\n";
static const char *error_413_body =
    "<html><head><title>413 Payload Too Large</title></head><body><h1>413 "
    "Payload Too Large</h1><p>Request body is larger than the server "
    "limit.</p></body></html>\n";
static const char *error_431_body =
    "<html><head><title>431 Request Header Fields Too Large</title></head>"
    "<body><h1>431 Request Header Fields Too Large</h1><p>Request header "
    "does not fit into the read buffer.</p></body></html>\n";
static const char *error_500_body =
    "<html><head><title>500 Internal Server Error</title></head><body><h1>500 "
    "Internal Server Error</h1><p>There was an unusual problem serving the "
    "requested file.</p></body></html>\n";
static const char *error_501_body =
    "<html><head><title>501 Not Implemented</title></head><body><h1>501 Not "
    "Implemented</h1><p>This feature is not implemented by this "
    "server.</p></body></html>\n";
static const char *error_505_body =
    "<html><head><title>505 HTTP Version Not Supported</title></head><body>"
    "<h1>505 HTTP Version Not Supported</h1><p>Only HTTP/1.0 and HTTP/1.1 "
    "are supported.</p></body></html>\n";

/* ------------------ 基础工具函数 ------------------ */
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

static void conn_list_add(http_conn_t *conn) {
  conn->prev = NULL;
  conn->next = g_conn_head;
  if (g_conn_head) g_conn_head->prev = conn;
  g_conn_head = conn;
}

static void conn_list_remove(http_conn_t *conn) {
  if (conn->prev)
    conn->prev->next = conn->next;
  else if (g_conn_head == conn)
    g_conn_head = conn->next;
  if (conn->next) conn->next->prev = conn->prev;
  conn->prev = conn->next = NULL;
}

static http_conn_t *conn_new(int fd) {
  http_conn_t *conn = (http_conn_t *)calloc(1, sizeof(http_conn_t));
  if (!conn) return NULL;
  conn->fd = fd;
  conn->keep_alive = 1;
  conn->last_active = time(NULL);
  return conn;
}

static void conn_free(http_conn_t *conn) {
  if (!conn) return;
  if (conn->is_listening) { /* 监听连接不关闭 fd，只在退出时释放 */
    free(conn);
    return;
  }
  conn_list_remove(conn);
  if (conn->file_address) {
    munmap(conn->file_address, conn->file_size);
    conn->file_address = NULL;
    conn->file_size = 0;
  }
  if (conn->fd >= 0) {
    epoll_ctl(g_epoll_fd, EPOLL_CTL_DEL, conn->fd, NULL);
    close(conn->fd);
    conn->fd = -1;
  }
  free(conn);
}

/* ------------------ FSM 解析 HTTP 请求 ------------------ */

/* 从 read_buf 的 checked_idx 处取出一行，成功时把行尾的 \r\n 替换成两个 '\0' */
static LINE_STATUS parse_line(http_conn_t *conn) {
  char ch;
  for (; conn->checked_idx < conn->read_idx; ++conn->checked_idx) {
    ch = conn->read_buf[conn->checked_idx];
    if (ch == '\r') {
      if (conn->checked_idx + 1 == conn->read_idx) return LINE_OPEN; /* 只收到 \r，等 \n */
      if (conn->read_buf[conn->checked_idx + 1] == '\n') {
        conn->read_buf[conn->checked_idx++] = '\0';
        conn->read_buf[conn->checked_idx++] = '\0';
        return LINE_OK;
      }
      return LINE_BAD; /* 单独的 \r，不合法 */
    } else if (ch == '\n') {
      if (conn->checked_idx > 0 && conn->read_buf[conn->checked_idx - 1] == '\r') {
        conn->read_buf[conn->checked_idx - 1] = '\0';
        conn->read_buf[conn->checked_idx++] = '\0';
        return LINE_OK;
      }
      return LINE_BAD; /* 单独的 \n，不合法 */
    }
  }
  return LINE_OPEN; /* 还没收到行尾 */
}

/* 把 URL 中的 %XX 原地解码；遇到非法转义或 %00 返回 -1 */
static int url_decode(char *s) {
  char *r = s, *w = s;
  while (*r) {
    if (*r == '%') {
      if (!isxdigit((unsigned char)r[1]) || !isxdigit((unsigned char)r[2])) return -1;
      int hi = isdigit((unsigned char)r[1]) ? r[1] - '0' : (tolower((unsigned char)r[1]) - 'a' + 10);
      int lo = isdigit((unsigned char)r[2]) ? r[2] - '0' : (tolower((unsigned char)r[2]) - 'a' + 10);
      char c = (char)((hi << 4) | lo);
      if (c == '\0') return -1;
      *w++ = c;
      r += 3;
    } else {
      *w++ = *r++;
    }
  }
  *w = '\0';
  return 0;
}

/* 路径中是否含有 ".." 段（解码之后判断，防止 /../etc/passwd 之类的穿越） */
static int has_dotdot_segment(const char *url) {
  const char *p = url;
  while ((p = strstr(p, "..")) != NULL) {
    int start_ok = (p == url || p[-1] == '/');
    int end_ok = (p[2] == '\0' || p[2] == '/');
    if (start_ok && end_ok) return 1;
    p += 2;
  }
  return 0;
}

/* 解析请求行：METHOD SP URL SP VERSION CRLF */
static HTTP_CODE parse_request_line(http_conn_t *conn, char *text) {
  char *p = text;

  /* 方法 */
  while (*p && *p != ' ' && *p != '\t') p++;
  if (*p == '\0') return BAD_REQUEST;
  *p++ = '\0';
  conn->method = text;

  /* URL */
  while (*p == ' ' || *p == '\t') p++;
  if (*p == '\0') return BAD_REQUEST;
  conn->url = p;
  while (*p && *p != ' ' && *p != '\t') p++;
  if (*p == '\0') return BAD_REQUEST; /* 缺少版本号 */
  *p++ = '\0';

  /* 版本 */
  while (*p == ' ' || *p == '\t') p++;
  if (*p == '\0') return BAD_REQUEST;
  if (strpbrk(p, " \t") != NULL) return BAD_REQUEST; /* 版本号后面还有多余字段 */
  conn->version = p;

  if (strcasecmp(conn->method, "GET") != 0 && strcasecmp(conn->method, "HEAD") != 0 &&
      strcasecmp(conn->method, "POST") != 0) {
    return METHOD_NOT_ALLOWED;
  }

  if (strcasecmp(conn->version, "HTTP/1.1") == 0) {
    conn->http_minor = 1;
  } else if (strcasecmp(conn->version, "HTTP/1.0") == 0) {
    conn->http_minor = 0;
  } else {
    return VERSION_NOT_SUPPORTED;
  }
  /* HTTP/1.1 默认长连接，HTTP/1.0 默认短连接，后面的 Connection 头可以覆盖 */
  conn->keep_alive = (conn->http_minor == 1);

  /* 绝对 URI（代理风格）：http://host/path → 只保留路径 */
  if (strncasecmp(conn->url, "http://", 7) == 0) {
    char *slash = strchr(conn->url + 7, '/');
    conn->url = slash ? slash : "/";
  }
  if (conn->url[0] != '/') return BAD_REQUEST;

  /* 去掉查询串（? 及其后面的内容） */
  char *query = strchr(conn->url, '?');
  if (query) *query = '\0';

  /* 百分号解码；解码后可能产生新的 '..' 或 '/'，所以解码后由 do_request 统一检查 */
  if (url_decode(conn->url) != 0) return BAD_REQUEST;

  conn->check_state = CHECK_STATE_HEADER;
  return NO_REQUEST;
}

/* 解析一行请求头；空行表示头部结束 */
static HTTP_CODE parse_headers(http_conn_t *conn, char *text) {
  if (text[0] == '\0') { /* 空行：头部结束 */
    if (conn->http_minor == 1 && !conn->has_host) return BAD_REQUEST; /* 1.1 必须有 Host */
    if (conn->content_length > 0) {
      if (conn->content_length > MAX_BODY_SIZE) return PAYLOAD_TOO_LARGE;
      conn->body_offset = conn->checked_idx; /* 请求体从这里开始 */
      conn->check_state = CHECK_STATE_CONTENT;
      return NO_REQUEST;
    }
    conn->request_len = conn->checked_idx;
    return FULL_REQUEST;
  }

  if (strncasecmp(text, "Connection:", 11) == 0) {
    char *value = text + 11;
    value += strspn(value, " \t");
    if (strncasecmp(value, "keep-alive", 10) == 0)
      conn->keep_alive = 1;
    else if (strncasecmp(value, "close", 5) == 0)
      conn->keep_alive = 0;
  } else if (strncasecmp(text, "Content-Length:", 15) == 0) {
    char *value = text + 15;
    value += strspn(value, " \t");
    char *end = NULL;
    long len = strtol(value, &end, 10);
    if (end == value || len < 0 || len > 100000000L) return BAD_REQUEST;
    while (*end == ' ' || *end == '\t') end++;
    if (*end != '\0') return BAD_REQUEST; /* 长度后面不能有别的字符 */
    conn->content_length = (int)len;
  } else if (strncasecmp(text, "Host:", 5) == 0) {
    conn->has_host = 1;
  } else if (strncasecmp(text, "Transfer-Encoding:", 18) == 0) {
    return NOT_IMPLEMENTED; /* 暂不支持 chunked 请求体 */
  }
  return NO_REQUEST;
}

/* 请求体：只要凑够 Content-Length 字节就算完整 */
static HTTP_CODE parse_content(http_conn_t *conn) {
  if (conn->read_idx - conn->body_offset >= conn->content_length) {
    conn->request_len = conn->body_offset + conn->content_length;
    return FULL_REQUEST;
  }
  return NO_REQUEST;
}

/* FSM 主循环：反复取行，按 check_state 分发；返回 NO_REQUEST 表示还要继续读 */
static HTTP_CODE process_read(http_conn_t *conn) {
  while (1) {
    if (conn->check_state == CHECK_STATE_CONTENT) {
      /* 请求体可能是二进制，不能按行解析，只按长度判断 */
      return parse_content(conn);
    }

    LINE_STATUS line_status = parse_line(conn);
    if (line_status == LINE_BAD) return BAD_REQUEST;
    if (line_status == LINE_OPEN) return NO_REQUEST; /* 这一行还没收全 */

    char *text = &conn->read_buf[conn->start_line];
    conn->start_line = conn->checked_idx;

    HTTP_CODE ret = NO_REQUEST;
    switch (conn->check_state) {
      case CHECK_STATE_REQUESTLINE:
        ret = parse_request_line(conn, text);
        if (ret != NO_REQUEST) return ret;
        break;
      case CHECK_STATE_HEADER:
        ret = parse_headers(conn, text);
        if (ret != NO_REQUEST) return ret;
        break;
      default:
        return BAD_REQUEST;
    }
  }
}

/* ------------------ 资源定位与响应组装 ------------------ */
static const char *mime_type(const char *path) {
  const char *ext = strrchr(path, '.');
  if (!ext) return "application/octet-stream";
  if (strcasecmp(ext, ".html") == 0 || strcasecmp(ext, ".htm") == 0)
    return "text/html; charset=utf-8";
  if (strcasecmp(ext, ".css") == 0) return "text/css; charset=utf-8";
  if (strcasecmp(ext, ".js") == 0) return "application/javascript; charset=utf-8";
  if (strcasecmp(ext, ".json") == 0) return "application/json; charset=utf-8";
  if (strcasecmp(ext, ".txt") == 0) return "text/plain; charset=utf-8";
  if (strcasecmp(ext, ".png") == 0) return "image/png";
  if (strcasecmp(ext, ".jpg") == 0 || strcasecmp(ext, ".jpeg") == 0) return "image/jpeg";
  if (strcasecmp(ext, ".gif") == 0) return "image/gif";
  if (strcasecmp(ext, ".svg") == 0) return "image/svg+xml";
  if (strcasecmp(ext, ".ico") == 0) return "image/x-icon";
  return "application/octet-stream";
}

/* 根据解析结果打开文件并 mmap；返回 FILE_REQUEST / NO_RESOURCE / FORBIDDEN_REQUEST 等 */
static HTTP_CODE do_request(http_conn_t *conn) {
  if (strcasecmp(conn->method, "POST") == 0) {
    if (strcmp(conn->url, "/echo") == 0) return ECHO_REQUEST;
    return METHOD_NOT_ALLOWED;
  }

  /* GET / HEAD：静态文件 */
  if (has_dotdot_segment(conn->url)) return FORBIDDEN_REQUEST;

  int n;
  size_t ulen = strlen(conn->url);
  if (conn->url[ulen - 1] == '/') { /* 目录请求：追加 index.html */
    n = snprintf(conn->real_file, sizeof(conn->real_file), "%s%sindex.html", g_doc_root, conn->url);
  } else {
    n = snprintf(conn->real_file, sizeof(conn->real_file), "%s%s", g_doc_root, conn->url);
  }
  if (n < 0 || (size_t)n >= sizeof(conn->real_file)) return BAD_REQUEST;

  if (stat(conn->real_file, &conn->file_stat) < 0) return NO_RESOURCE;
  if (!S_ISREG(conn->file_stat.st_mode)) return FORBIDDEN_REQUEST;
  if (access(conn->real_file, R_OK) != 0) return FORBIDDEN_REQUEST;

  conn->file_size = (size_t)conn->file_stat.st_size;
  conn->file_address = NULL;

  /* HEAD 只要响应头，不需要映射文件内容 */
  if (strcasecmp(conn->method, "HEAD") == 0 || conn->file_size == 0) return FILE_REQUEST;

  int fd = open(conn->real_file, O_RDONLY);
  if (fd < 0) return INTERNAL_ERROR;
  void *addr = mmap(NULL, conn->file_size, PROT_READ, MAP_PRIVATE, fd, 0);
  close(fd);
  if (addr == MAP_FAILED) return INTERNAL_ERROR;
  conn->file_address = (char *)addr;
  return FILE_REQUEST;
}

/* 往 write_buf 追加格式化内容；放不下返回 -1（当前响应都很短，正常不会触发） */
static int add_response(http_conn_t *conn, const char *format, ...) {
  if (conn->write_idx >= WRITE_BUF_SIZE) return -1;
  va_list arg_list;
  va_start(arg_list, format);
  int len = vsnprintf(conn->write_buf + conn->write_idx, (size_t)(WRITE_BUF_SIZE - conn->write_idx),
                      format, arg_list);
  va_end(arg_list);
  if (len < 0 || conn->write_idx + len >= WRITE_BUF_SIZE) return -1;
  conn->write_idx += len;
  return 0;
}

/* 组装错误响应：单块 iovec，写完即可关闭或复用连接 */
static void build_error_response(http_conn_t *conn, int status, const char *title, const char *body) {
  size_t len = strlen(body);
  add_response(conn, "HTTP/1.1 %d %s\r\n", status, title);
  add_response(conn, "Server: myhttp/1.0\r\n");
  add_response(conn, "Content-Type: text/html; charset=utf-8\r\n");
  add_response(conn, "Content-Length: %zu\r\n", len);
  add_response(conn, "Connection: %s\r\n", conn->keep_alive ? "keep-alive" : "close");
  add_response(conn, "\r\n");
  add_response(conn, "%s", body);

  conn->iv[0].iov_base = conn->write_buf;
  conn->iv[0].iov_len = (size_t)conn->write_idx;
  conn->iv[1].iov_base = NULL;
  conn->iv[1].iov_len = 0;
  conn->iv_count = 1;
  conn->bytes_to_send = conn->write_idx;
  conn->bytes_have_send = 0;
}

/* 根据结果码组装响应；FILE_REQUEST / ECHO_REQUEST 用两块 iovec 做聚集写 */
static void process_write(http_conn_t *conn, HTTP_CODE ret) {
  conn->write_idx = 0;
  conn->bytes_to_send = 0;
  conn->bytes_have_send = 0;
  conn->iv_count = 0;

  switch (ret) {
    case FILE_REQUEST: {
      int is_head = (strcasecmp(conn->method, "HEAD") == 0);
      add_response(conn, "HTTP/1.1 200 OK\r\n");
      add_response(conn, "Server: myhttp/1.0\r\n");
      add_response(conn, "Content-Type: %s\r\n", mime_type(conn->real_file));
      add_response(conn, "Content-Length: %zu\r\n", conn->file_size);
      add_response(conn, "Connection: %s\r\n", conn->keep_alive ? "keep-alive" : "close");
      add_response(conn, "\r\n");

      conn->iv[0].iov_base = conn->write_buf;
      conn->iv[0].iov_len = (size_t)conn->write_idx;
      conn->iv[1].iov_base = NULL;
      conn->iv[1].iov_len = 0;
      conn->iv_count = 1;
      conn->bytes_to_send = conn->write_idx;
      if (!is_head && conn->file_size > 0) {
        conn->iv[1].iov_base = conn->file_address;
        conn->iv[1].iov_len = conn->file_size;
        conn->iv_count = 2;
        conn->bytes_to_send += (int)conn->file_size;
      }
      break;
    }
    case ECHO_REQUEST: {
      add_response(conn, "HTTP/1.1 200 OK\r\n");
      add_response(conn, "Server: myhttp/1.0\r\n");
      add_response(conn, "Content-Type: text/plain; charset=utf-8\r\n");
      add_response(conn, "Content-Length: %d\r\n", conn->content_length);
      add_response(conn, "Connection: %s\r\n", conn->keep_alive ? "keep-alive" : "close");
      add_response(conn, "\r\n");

      conn->iv[0].iov_base = conn->write_buf;
      conn->iv[0].iov_len = (size_t)conn->write_idx;
      conn->iv[1].iov_base = NULL;
      conn->iv[1].iov_len = 0;
      conn->iv_count = 1;
      conn->bytes_to_send = conn->write_idx;
      if (conn->content_length > 0) { /* 请求体还躺在 read_buf 里，直接指过去 */
        conn->iv[1].iov_base = conn->read_buf + conn->body_offset;
        conn->iv[1].iov_len = (size_t)conn->content_length;
        conn->iv_count = 2;
        conn->bytes_to_send += conn->content_length;
      }
      break;
    }
    case BAD_REQUEST:
      build_error_response(conn, 400, "Bad Request", error_400_body);
      break;
    case FORBIDDEN_REQUEST:
      build_error_response(conn, 403, "Forbidden", error_403_body);
      break;
    case NO_RESOURCE:
      build_error_response(conn, 404, "Not Found", error_404_body);
      break;
    case METHOD_NOT_ALLOWED:
      build_error_response(conn, 405, "Method Not Allowed", error_405_body);
      break;
    case PAYLOAD_TOO_LARGE:
      build_error_response(conn, 413, "Payload Too Large", error_413_body);
      break;
    case HEADER_TOO_LARGE:
      build_error_response(conn, 431, "Request Header Fields Too Large", error_431_body);
      break;
    case NOT_IMPLEMENTED:
      build_error_response(conn, 501, "Not Implemented", error_501_body);
      break;
    case VERSION_NOT_SUPPORTED:
      build_error_response(conn, 505, "HTTP Version Not Supported", error_505_body);
      break;
    case INTERNAL_ERROR:
    default:
      build_error_response(conn, 500, "Internal Server Error", error_500_body);
      break;
  }
}

/* ------------------ 请求处理主流程 ------------------ */

/* 解析并生成响应：要么继续等数据，要么把写缓冲准备好并切到 EPOLLOUT */
static void process_request(http_conn_t *conn) {
  HTTP_CODE ret = process_read(conn);

  if (ret == NO_REQUEST) {
    if (conn->read_idx >= READ_BUF_SIZE) {
      /* 缓冲区都塞满了还没解析出完整请求：头部太大 */
      conn->keep_alive = 0;
      process_write(conn, HEADER_TOO_LARGE);
      epoll_mod(conn->fd, EPOLLOUT, conn);
    }
    return; /* 数据不完整，继续等 EPOLLIN */
  }

  if (ret == FULL_REQUEST) ret = do_request(conn);

  if (ret == BAD_REQUEST || ret == HEADER_TOO_LARGE || ret == PAYLOAD_TOO_LARGE ||
      ret == VERSION_NOT_SUPPORTED || ret == NOT_IMPLEMENTED || ret == INTERNAL_ERROR) {
    conn->keep_alive = 0; /* 报文边界已经不可靠（或服务端异常）：回完就关 */
  }

  process_write(conn, ret);
  epoll_mod(conn->fd, EPOLLOUT, conn); /* 切到可写，等 write_callback 发送 */
}

/* 响应发完后的收尾：关闭连接，或者重置状态复用长连接 */
static void finish_response(http_conn_t *conn) {
  int keep = conn->keep_alive;

  if (conn->file_address) {
    munmap(conn->file_address, conn->file_size);
    conn->file_address = NULL;
    conn->file_size = 0;
  }
  if (!keep) {
    conn_free(conn);
    return;
  }

  /* 长连接：read_buf 里可能还留着客户端「捎带」发来的下一个请求（流水线） */
  int consumed = conn->request_len;
  int leftover = conn->read_idx - consumed;
  if (consumed < 0 || consumed > conn->read_idx) {
    consumed = conn->read_idx;
    leftover = 0;
  }
  if (leftover > 0) memmove(conn->read_buf, conn->read_buf + consumed, (size_t)leftover);

  conn->read_idx = leftover > 0 ? leftover : 0;
  conn->checked_idx = 0;
  conn->start_line = 0;
  conn->write_idx = 0;
  conn->bytes_to_send = 0;
  conn->bytes_have_send = 0;
  conn->iv_count = 0;
  conn->iv[0].iov_base = conn->iv[1].iov_base = NULL;
  conn->iv[0].iov_len = conn->iv[1].iov_len = 0;
  conn->content_length = 0;
  conn->has_host = 0;
  conn->body_offset = 0;
  conn->request_len = 0;
  conn->method = conn->url = conn->version = NULL;
  conn->http_minor = 0;
  conn->keep_alive = 1;
  conn->check_state = CHECK_STATE_REQUESTLINE;

  epoll_mod(conn->fd, EPOLLIN, conn);
  if (conn->read_idx > 0) process_request(conn); /* 立刻处理流水线里的下一个请求 */
}

/* ------------------ 回调函数 ------------------ */
static void read_callback(int fd, http_conn_t *conn) {
  conn->last_active = time(NULL);

  if (conn->read_idx >= READ_BUF_SIZE) { /* 上次就满了，还没凑出完整请求 */
    process_request(conn);
    return;
  }

  ssize_t n;
  do {
    n = recv(fd, conn->read_buf + conn->read_idx, (size_t)(READ_BUF_SIZE - conn->read_idx), 0);
  } while (n < 0 && errno == EINTR);

  if (n == 0) { /* 对端关闭 */
    conn_free(conn);
    return;
  }
  if (n < 0) {
    if (errno == EAGAIN || errno == EWOULDBLOCK) return;
    perror("recv");
    conn_free(conn);
    return;
  }
  conn->read_idx += (int)n;
  process_request(conn);
}

static void write_callback(int fd, http_conn_t *conn) {
  conn->last_active = time(NULL);

  if (conn->bytes_to_send <= 0) {
    finish_response(conn);
    return;
  }

  ssize_t n = writev(fd, conn->iv, conn->iv_count);
  if (n < 0) {
    if (errno == EINTR) return;
    if (errno == EAGAIN || errno == EWOULDBLOCK) return; /* 发送缓冲区满，等下次 EPOLLOUT */
    perror("writev");
    conn_free(conn);
    return;
  }
  if (n == 0) return;

  conn->bytes_have_send += (int)n;
  conn->bytes_to_send -= (int)n;

  /* 按写出去的字节数推进 iovec 数组 */
  ssize_t left = n;
  for (int i = 0; i < conn->iv_count && left > 0; i++) {
    if ((size_t)left >= conn->iv[i].iov_len) {
      left -= (ssize_t)conn->iv[i].iov_len;
      conn->iv[i].iov_len = 0;
    } else {
      conn->iv[i].iov_base = (char *)conn->iv[i].iov_base + left;
      conn->iv[i].iov_len -= (size_t)left;
      left = 0;
    }
  }

  if (conn->bytes_to_send == 0) finish_response(conn);
}

/* ------------------ 监听套接字处理 ------------------ */
static void accept_callback(int fd, http_conn_t *listen_conn) {
  (void)listen_conn;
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

    http_conn_t *conn = conn_new(client_fd);
    if (!conn) {
      close(client_fd);
      continue;
    }
    conn->read_cb = read_callback;
    conn->write_cb = write_callback;
    conn_list_add(conn);
    if (epoll_add(client_fd, EPOLLIN, conn) == -1) {
      perror("epoll_add");
      conn_free(conn);
      continue;
    }
    printf("Accepted fd=%d from %s:%d\n", client_fd, inet_ntoa(client_addr.sin_addr),
           ntohs(client_addr.sin_port));
  }
}

/* ------------------ 空闲连接回收 ------------------ */
static void close_idle_connections(void) {
  time_t now = time(NULL);
  http_conn_t *conn = g_conn_head;
  while (conn) {
    http_conn_t *next = conn->next;
    if (now - conn->last_active > IDLE_TIMEOUT) {
      printf("Close idle connection fd=%d\n", conn->fd);
      conn_free(conn);
    }
    conn = next;
  }
}

/* ------------------ Main ------------------ */
int main(void) {
  signal(SIGPIPE, SIG_IGN); /* 对端提前关闭时 writev 会触发 SIGPIPE，忽略之 */

  g_epoll_fd = epoll_create1(0);
  if (g_epoll_fd == -1) {
    perror("epoll_create1");
    return 1;
  }

  int server_fd = socket(AF_INET, SOCK_STREAM, 0);
  if (server_fd == -1) {
    perror("socket");
    return 1;
  }
  int opt = 1;
  setsockopt(server_fd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));
  set_nonblocking(server_fd);

  struct sockaddr_in addr;
  bzero(&addr, sizeof(addr));
  addr.sin_family = AF_INET;
  addr.sin_addr.s_addr = htonl(INADDR_ANY);
  addr.sin_port = htons(SERVER_PORT);
  if (bind(server_fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
    perror("bind");
    return 1;
  }
  if (listen(server_fd, SOMAXCONN) < 0) {
    perror("listen");
    return 1;
  }

  http_conn_t *listen_conn = conn_new(server_fd);
  if (!listen_conn) {
    perror("conn_new");
    return 1;
  }
  listen_conn->is_listening = 1;
  listen_conn->read_cb = accept_callback;
  if (epoll_add(server_fd, EPOLLIN, listen_conn) == -1) {
    perror("epoll_add");
    return 1;
  }

  printf("HTTP Server (Single Reactor) running on port %d\n", SERVER_PORT);
  printf("Doc root: %s\n", WEB_ROOT);

  struct epoll_event events[MAX_EVENTS];
  while (1) {
    int n = epoll_wait(g_epoll_fd, events, MAX_EVENTS, 1000); /* 1 秒超时，顺便扫空闲连接 */
    if (n < 0) {
      if (errno == EINTR) continue;
      perror("epoll_wait");
      break;
    }
    for (int i = 0; i < n; i++) {
      http_conn_t *conn = (http_conn_t *)events[i].data.ptr;
      uint32_t ev = events[i].events;
      if (ev & EPOLLIN) {
        conn->read_cb(conn->fd, conn);
      } else if (ev & EPOLLOUT) {
        conn->write_cb(conn->fd, conn);
      } else if (ev & (EPOLLERR | EPOLLHUP)) {
        if (!conn->is_listening) conn_free(conn);
      }
    }
    close_idle_connections();
  }

  close(server_fd);
  close(g_epoll_fd);
  return 0;
}
```

配套的示例站点放在 `www/` 下（`index.html`、`style.css`、`hello.txt`、`sub/index.html`），仓库里的 `CMakeLists.txt` 现在一次构建三个服务器：

```cmake
add_executable(http_server http_server.c)
add_executable(ws_server ws_server.c)
add_executable(ftp_server ftp_server.c)
```

## 编译与运行

```bash
gcc -Wall -Wextra -Werror -O2 -o http_server http_server.c
mkdir -p www && echo "hello" > www/index.html
./http_server
```

启动后监听 `8080`，文档根目录是相对路径 `./www`（所以要在 `www` 的上一级目录运行）。

## 跑起来看看

### 正常的 GET

```text
$ curl -v http://127.0.0.1:8080/hello.txt
> GET /hello.txt HTTP/1.1
> Host: 127.0.0.1:8080
> User-Agent: curl/8.5.0
> Accept: */*
>
< HTTP/1.1 200 OK
< Server: myhttp/1.0
< Content-Type: text/plain; charset=utf-8
< Content-Length: 72
< Connection: keep-alive
<
Hello from my tiny HTTP server!
This file is served with mmap + writev.
```

`Content-Type` 是 `text/plain; charset=utf-8`（按 `.txt` 后缀），`Content-Length: 72` 正好是文件字节数。

### 404 与 403

```text
$ curl -si http://127.0.0.1:8080/not-exist
HTTP/1.1 404 Not Found
Server: myhttp/1.0
Content-Type: text/html; charset=utf-8
Content-Length: 145
Connection: keep-alive

<html><head><title>404 Not Found</title></head><body><h1>404 Not Found</h1><p>The requested file was not found on this server.</p></body></html>
```

```text
$ curl -si --path-as-is http://127.0.0.1:8080/../etc/passwd
HTTP/1.1 403 Forbidden
Server: myhttp/1.0
Content-Type: text/html; charset=utf-8
Content-Length: 145
Connection: keep-alive

<html><head><title>403 Forbidden</title></head><body><h1>403 Forbidden</h1><p>You do not have permission to get this resource.</p></body></html>
```

注意 `--path-as-is`：不加这个参数 curl 会自己把 `/../etc/passwd` 规范化成 `/etc/passwd` 再发出去，测不到服务端的防护。

### POST 回显

```text
$ curl -si -X POST --data 'hello post' http://127.0.0.1:8080/echo
HTTP/1.1 200 OK
Server: myhttp/1.0
Content-Type: text/plain; charset=utf-8
Content-Length: 10
Connection: keep-alive

hello post
```

请求体没有拷贝：`iv[1]` 直接指向 `read_buf + body_offset`，`writev` 把它和响应头一起发出去。

### 自动化测试

写了一个 35 项的 `test_http.py` 覆盖正常路径和异常路径，全部通过：

```text
PASS  GET / -> 200
PASS  GET / hello.txt -> 200 text/plain
PASS  HEAD /hello.txt -> 200 no body
PASS  GET /sub/ -> index.html
PASS  GET /style.css -> text/css
PASS  GET /not-exist -> 404
PASS  GET /../etc/passwd -> 403
PASS  GET /%2e%2e/etc/passwd -> 403
PASS  GET /sub/../hello.txt -> 403
PASS  query string ignored
PASS  percent-decoded path
PASS  bad percent escape -> 400
PASS  POST /echo -> 200 echo
PASS  POST /other -> 405
PASS  PUT -> 405
PASS  HTTP/2.0 -> 505
PASS  1.1 without Host -> 400
PASS  HTTP/1.0 -> 200 close
PASS  HTTP/1.0 keep-alive honored
PASS  garbage -> 400
PASS  keep-alive 4 sequential requests
PASS  pipelined 2 requests -> 2 responses
PASS  split request across 2 packets
PASS  CRLF split across packets
PASS  body too large -> 413
PASS  chunked -> 501
PASS  oversized header -> 431
PASS  bad content-length -> 400
PASS  case-insensitive headers
PASS  1MB binary file integrity
PASS  30 clients x 11 requests concurrency
PASS  server survives abrupt client close

ALL TESTS PASSED
```

其中「流水线」「拆包」「CRLF 跨包」「30 并发」这些项目测的正是状态机和缓冲区游标，下一篇专门讲。

## 小结

- **`http_conn_t` = Reactor 的连接对象 + HTTP 的解析状态**。Reactor 事件循环一行不改，所有复杂度都收进连接对象。
- **一个请求的路径是固定的六步**：`EPOLLIN → read_callback → process_read → do_request → process_write → EPOLLOUT → write_callback → finish_response`。
- **正文零拷贝**：文件靠 `mmap`，请求体靠指向 `read_buf`，`writev` 一次发「头 + 体」。
- **原始代码的教训**：指针游标切错一个位置（①）就能让服务器全盘不可用；`conn_free` 之后的代码（②）、`default: return`（③）这种「正常请求不触发、一触发就挂死」的 bug，必须靠异常用例去测。

下一篇把 `process_read` 拆开：行状态机怎么切行、主状态机怎么流转、三个游标怎么配合、流水线粘包怎么处理。

---

代码地址：<https://github.com/foolwei-code/netWorking-Tutorial/tree/main/netWorking-Programming>
