+++
date = '2026-12-15T21:16:00+08:00'
draft = false
title = 'HTTP 服务器（二）：在 Reactor 上封装 http_conn_t'
summary = 'Reactor 只管「谁就绪」，HTTP 的复杂度全在连接对象里。把 connection_t 升级成 http_conn_t，塞进读写缓冲区、解析游标、状态机、mmap 的文件和空闲超时；一个 GET 请求从 EPOLLIN 到 EPOLLOUT 再回到 EPOLLIN，六步走完。再逐条拆开请求行解析、统一收尾、路径穿越防护、writev 部分写和空闲回收这些关键实现细节'
weight = 9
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

字段按用途分六组：

| 分组 | 字段 | 作用 |
| --- | --- | --- |
| 连接 | `fd` / `is_listening` | 监听连接和客户端连接复用同一个结构体；监听连接 `is_listening = 1`，`read_cb` 指向 `accept_callback` |
| 读缓冲 | `read_buf[8192]` / `read_idx` / `checked_idx` / `start_line` | 已读到的末尾、正在分析的字符、当前行的起点（第三篇细讲） |
| 写缓冲 | `write_buf[2048]` / `write_idx` / `bytes_to_send` / `bytes_have_send` / `iv[2]` / `iv_count` | 响应头拼在 `write_buf`；`iv[0]` 指向头，`iv[1]` 指向正文（文件页或请求体）；`writev` 一次发两块 |
| 解析结果 | `method` / `url` / `version` / `http_minor` / `content_length` / `has_host` / `keep_alive` / `body_offset` / `request_len` | 请求行和头部解析出来的东西，供 `do_request` 和 `process_write` 使用 |
| 文件 | `real_file[512]` / `file_stat` / `file_address` / `file_size` | 静态文件路径、`stat` 结果、`mmap` 地址和长度 |
| 状态与超时 | `check_state` / `read_cb` / `write_cb` / `last_active` / `prev` / `next` | 主状态机当前状态、两个回调、空闲超时双向链表节点 |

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

## 关键实现细节

完整实现放在仓库的 [`HTTP-Server/http_server.c`](https://github.com/foolwei-code/netWorking-Tutorial/blob/main/netWorking-Programming/HTTP-Server/http_server.c)，这里只挑最容易写错的几处展开。

### ① 请求行：老老实实按三段切

请求行是 `METHOD SP URL SP VERSION CRLF`，切分用「找空格 → 写 `\0` → 跳过空白」的循环，每段原地变成独立字符串：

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

- 方法只认 `GET` / `HEAD` / `POST`（大小写不敏感），其他返回 `405`；版本只认 `HTTP/1.0` 和 `HTTP/1.1`，其他返回 `505`——**错误码要精确**，不能什么都回 400。
- 版本在这里就决定了 `keep_alive` 的默认值：1.1 默认 1，1.0 默认 0，后面的 `Connection` 头可以覆盖。
- 绝对 URI（代理风格）`http://host/path` 只保留路径部分；路径必须以 `/` 开头。
- **先去查询串，再做百分号解码**：`/a?x=1` 先切成 `/a`，再解码 `%XX`。顺序反了的话，`%3F` 解码出的 `?` 会被误当成查询串切掉。

### ② 响应结束只有一个出口：`finish_response`

响应发完之后要干的事不少：`munmap`、判断关连接还是复用、重置解析状态、处理流水线里粘着的下一个请求。这些全部收进 `finish_response`，第一件事就是判断连接是否还活着：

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
  /* 只有活着的长连接才重置状态、保留 leftover、递归解析下一个请求 */
  ...
}
```

**先 `conn_free` 就立刻 `return`**，绝不在释放之后继续访问 `conn`；短连接（`Connection: close` 或 HTTP/1.0）每次都走这条路径，是最容易出现 use-after-free 的地方。

### ③ 错误码与响应分支要一一对应

`HTTP_CODE` 枚举一共 13 个：除了 `NO_REQUEST` / `FULL_REQUEST` / `FILE_REQUEST` / `ECHO_REQUEST`，剩下 9 个错误码 `400 / 403 / 404 / 405 / 413 / 431 / 500 / 501 / 505` 都有对应的响应分支。其中需要 HTML 错误页的统一走 `build_error_response`，生成带 `Content-Length` 的完整响应；`default: return` 这种「没列到的错误码直接返回」绝对不能有——否则 `bytes_to_send` 为 0，`write_callback` 会把它当成「发送完毕」切回 `EPOLLIN`，客户端一个字节都收不到，永久挂起。

哪些错误要关连接也有讲究：`400` 说明报文边界已经不可信，`431`/`413` 说明客户端发来的字节没读完，`501` 说明请求体格式不认识，`505`/`500` 也一样——这些响应都带 `Connection: close`，回完就释放。而 `403` / `404` / `405` 的请求已经完整解析，边界清晰，可以保持长连接继续服务。

### ④ mmap 的生命周期：谁映射、谁释放

文件映射要处理三个边界：`HEAD` 只要响应头、0 字节文件 `mmap` 长度 0 会失败、`mmap` 本身可能返回 `MAP_FAILED`：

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

映射的释放点只有两个：`finish_response`（正常发完）和 `conn_free`（连接中途出错/超时）。每响应一次文件就 `munmap` 一次，映射数不会累积到 `/proc/sys/vm/max_map_count` 上限。

### ⑤ 路径处理：顺序不能乱

静态文件路径的拼装顺序是：**去掉查询串 → 百分号解码 → 检查 `..` 段 → 拼 `./www`**。解码必须在检查之前，因为 `%2e%2e` 解码后才会变成 `..`：

```c
/* parse_request_line 里：先去查询串，再解码 */
char *query = strchr(conn->url, '?');
if (query) *query = '\0';
if (url_decode(conn->url) != 0) return BAD_REQUEST;

/* do_request 里：解码之后再检查 .. 段 */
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

`has_dotdot_segment` 只拒绝**整段等于 `..`** 的路径（`/..`、`/../x`、`/x/..`），所以 `/a..b.txt` 这种正常文件名不会被误伤。`url_decode` 遇到非法转义（`%zz`、`%` 结尾）或 `%00` 返回错误 → `400`。目录请求（以 `/` 结尾）统一追加 `index.html`；权限检查用 `S_ISREG` + `access(R_OK)`，而不是看某个权限位。

### ⑥ `writev` 的部分写与 EINTR

`writev` 可能只写出去一部分，也可能被信号打断，还可能返回 0。处理方式是记录总进度，再按「已写字节」循环推进 iovec 数组：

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

用循环推进而不是写死「先 `iv[0]` 再 `iv[1]`」，错误响应只有 1 块 iovec 时也不会去对 `NULL` 做指针算术；`EINTR` 和 `EAGAIN` 都直接返回等下一次 `EPOLLOUT`，不会误关正常连接。

### ⑦ 空闲长连接回收

HTTP/1.1 默认长连接，客户端发完一个请求后可能再也不说话，所以必须有超时回收。每个连接挂在一条双向链表上，`last_active` 在 `conn_new`、`read_callback`、`write_callback` 入口更新；`epoll_wait` 带 1 秒超时，顺便扫描一遍链表：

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

`IDLE_TIMEOUT` 是 30 秒。实测 `curl` 长连接停 31 秒后服务端打印 `Close idle connection fd=5`，客户端收到 EOF。

### 其他实现要点

- 监听 fd 和客户端 fd 都设非阻塞；`accept` 循环到 `EAGAIN`，`EINTR` 时 `continue` 而不是 `break`。
- `signal(SIGPIPE, SIG_IGN)`：对端提前关闭时 `writev` 会触发 `SIGPIPE`，默认行为是杀掉进程。
- 事件分发用 `else if`，避免 `read_cb` 释放连接后继续调 `write_cb`；`EPOLLERR | EPOLLHUP` 分支只释放非监听连接。
- `Host` 校验（HTTP/1.1 必须有）、`Content-Length` 用 `strtol` 严格校验（`atoi` 会把 `abc` 解析成 0）、`Transfer-Encoding` 回 `501`。
- 响应头按扩展名给 `Content-Type`，支持 `HEAD`、支持 `POST /echo`。

## 代码结构与编译运行

`HTTP-Server/` 目录下一次构建三个服务器：

```text
HTTP-Server/
├── http_server.c     # 本文的 HTTP 静态文件服务器（8080）
├── ws_server.c       # 第四篇：WebSocket 回显服务器（8081）
├── ftp_server.c      # 第四篇：FTP 服务器（2121）
├── www/              # 示例站点（index.html、style.css、hello.txt、sub/index.html）
├── ftp_root/         # FTP 根目录（hello.txt、sub/note.txt）
└── CMakeLists.txt
```

```cmake
add_executable(http_server http_server.c)
add_executable(ws_server ws_server.c)
add_executable(ftp_server ftp_server.c)
```

单文件编译运行：

```bash
gcc -Wall -Wextra -Werror -O2 -o http_server http_server.c
./http_server
```

启动后监听 `8080`，文档根目录是相对路径 `./www`（所以要在 `HTTP-Server` 目录下运行）。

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

配套的 `test_http.py` 覆盖正常路径、异常路径、流水线、拆包和并发，实测输出：

```text
PASS  GET / -> 200
PASS  GET / content-type html
PASS  GET /hello.txt -> 200 text/plain
PASS  GET /hello.txt content-length 72
PASS  GET /hello.txt body matches file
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
PASS  HTTP/1.0 keep-alive second request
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
PASS  empty file -> 200 length 0
PASS  30 clients x 11 requests concurrency
PASS  server survives abrupt client close

ALL TESTS PASSED (37 checks)
```

其中「流水线」「拆包」「CRLF 跨包」「30 并发」这些项目测的正是状态机和缓冲区游标，下一篇专门讲。

## 小结

- **`http_conn_t` = Reactor 的连接对象 + HTTP 的解析状态**。Reactor 事件循环一行不改，所有复杂度都收进连接对象。
- **一个请求的路径是固定的六步**：`EPOLLIN → read_callback → process_read → do_request → process_write → EPOLLOUT → write_callback → finish_response`。
- **正文零拷贝**：文件靠 `mmap`，请求体靠指向 `read_buf`，`writev` 一次发「头 + 体」。
- **两个最容易出错的点**：`finish_response` 必须在 `conn_free` 之后立刻返回；`HTTP_CODE` 的每个错误码都必须有响应分支，不能静默返回。

下一篇把 `process_read` 拆开：行状态机怎么切行、主状态机怎么流转、三个游标怎么配合、流水线粘包怎么处理。

---

代码地址：<https://github.com/foolwei-code/netWorking-Tutorial/tree/main/netWorking-Programming/HTTP-Server>
