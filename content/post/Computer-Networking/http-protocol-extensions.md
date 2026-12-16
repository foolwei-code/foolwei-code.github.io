+++
date = '2026-12-15T21:18:00+08:00'
draft = false
title = 'HTTP 服务器（四）：同一套 Reactor 上的 WebSocket 与 FTP'
summary = '换协议要不要重写 Reactor？不用。WebSocket 和 FTP 都可以跑在同一个「单线程 + epoll + 非阻塞 fd + 连接对象 + 回调」骨架上：WebSocket 用一次 HTTP 升级请求把连接切换成帧协议，FTP 用一条控制连接发命令、另一条 PASV 数据连接传内容。真正变的只有两件事——字节怎么解析、响应怎么生成'
weight = 11
+++

## 换协议，Reactor 要不要改

前三篇的 HTTP 服务器里，Reactor 的骨架是：`epoll_wait` 等事件 → 按 `data.ptr` 找连接对象 → 调 `read_cb` / `write_cb` → 读写切换靠 `epoll_mod`。

现在要在这个仓库里再加两个服务器：`ws_server.c`（WebSocket 回显，8081 端口）和 `ftp_server.c`（FTP 服务器，2121 端口）。直觉上会想「协议都变了，是不是得重新设计」——实际上不用：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215212059608.png)

Reactor 只回答两个问题：**什么时候能读、什么时候能写**。至于读到的字节是 HTTP 报文、WebSocket 帧还是 FTP 命令，那是「解析状态机」的事；发回去的是 HTTP 响应、WebSocket 帧还是 FTP 回复，那是「响应生成」的事。把这两件事换掉，事件循环一行都不用改。

两个服务器的完整实现分别在 [`HTTP-Server/ws_server.c`](https://github.com/foolwei-code/netWorking-Tutorial/blob/main/netWorking-Programming/HTTP-Server/ws_server.c) 和 [`HTTP-Server/ftp_server.c`](https://github.com/foolwei-code/netWorking-Tutorial/blob/main/netWorking-Programming/HTTP-Server/ftp_server.c)，下面只挑关键代码片段来看。

两个新服务器都是单线程单 Reactor，都用非阻塞 socket，都维护一条连接链表做空闲超时。区别只在 `conn` 结构体和解析函数：

| | `http_server.c` | `ws_server.c` | `ftp_server.c` |
| --- | --- | --- | --- |
| 端口 | 8080 | 8081 | 2121 |
| 连接对象 | `http_conn_t` | `ws_conn_t` | `ftp_conn_t`（三种 kind） |
| 消息边界 | 空行 + `Content-Length` | 2 字节头 + 扩展长度 + 掩码 + 负载 | `\r\n` 结尾的文本行 |
| 协议状态 | HTTP 主状态机 | 握手 → 帧 | 登录状态 + 传输状态 |
| 写回方式 | `writev`（头 + mmap 文件） | `out_buf` 攒帧，`send` 循环 | 控制回复缓冲 / 数据连接独立发送 |

下面分别看两种协议怎么套进这个骨架。

## WebSocket：用一次 HTTP 请求完成「协议升级」

### 为什么需要 WebSocket

HTTP 是「客户端问、服务器答」：服务器不能主动给客户端推消息，想实时更新只能轮询或者长轮询。WebSocket 的思路是：**先用一次标准的 HTTP/1.1 请求完成握手，握手成功后这条 TCP 连接就不再走 HTTP，而是双方都可以随时发「帧」**。之后服务器想推就推，不需要客户端先问。

### 握手

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215212110626.png)

客户端发来的握手请求长这样（RFC 6455 的官方示例 key）：

```text
GET /ws HTTP/1.1
Host: 127.0.0.1:8081
Upgrade: websocket
Connection: Upgrade
Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==
Sec-WebSocket-Version: 13
```

服务器要做的校验：

| 检查项 | 要求 |
| --- | --- |
| 请求行 | 必须是 `GET` |
| `Upgrade` | 值必须是 `websocket`（大小写不敏感） |
| `Connection` | 值里**包含** `Upgrade`（可能是 `keep-alive, Upgrade` 这种列表） |
| `Sec-WebSocket-Key` | 存在且非空（16 字节随机数的 Base64） |
| `Sec-WebSocket-Version` | 必须是 `13` |

任何一项不满足，回 `400 Bad Request` 并关闭连接；全部通过，计算 accept 并回 `101`：

```text
HTTP/1.1 101 Switching Protocols
Upgrade: websocket
Connection: Upgrade
Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=
```

`Sec-WebSocket-Accept` 的算法是固定公式：

```text
accept = Base64( SHA1( Sec-WebSocket-Key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11" ) )
```

那个 GUID `258EAFA5-E914-47DA-95CA-C5AB0DC85B11` 是 RFC 里写死的，作用是防止普通的 HTTP 服务器或缓存误把这个请求当成普通请求处理。官方示例：key 为 `dGhlIHNhbXBsZSBub25jZQ==` 时算出来正好是 `s3pPLMBiTxaQ9kYGzzhZRbK+xOo=`——我们的实现拿这个用例验证过。

代码里 `ws_compute_accept` 直接用自带的 SHA-1 和 Base64 实现算出来，**不依赖 OpenSSL**：

```c
static void ws_compute_accept(const char *key, char *out) {
  char buf[256];
  snprintf(buf, sizeof(buf), "%s%s", key, WS_GUID);
  sha1_ctx_t ctx;
  unsigned char digest[20];
  sha1_init(&ctx);
  sha1_update(&ctx, (const unsigned char *)buf, strlen(buf));
  sha1_final(&ctx, digest);
  base64_encode(digest, 20, out);
}
```

`ws_try_handshake` 的返回值设计成四种状态，和 HTTP 的 `HTTP_CODE` 是一个思路：

| 返回值 | 含义 | 后续动作 |
| --- | --- | --- |
| `1` | 握手成功，101 已放进 `out_buf` | 切到帧处理 |
| `0` | 还没收全（没看到 `\r\n\r\n`） | 等下一次 `EPOLLIN` |
| `-1` | 握手非法，400 已放进 `out_buf` | flush 后关闭 |
| `-2` | 请求头超过 4KB 或内部错误 | 直接关闭 |

一个容易漏的细节：**握手成功之后，`in_buf` 里可能已经跟着客户端的第一帧**（客户端把握手请求和第一帧放在同一个包里发）。所以握手完成后要把握手请求占用的字节 `memmove` 掉，剩下的字节当作帧数据继续解析——这和 HTTP 流水线里「保留 `leftover`」是同一个道理。

### 帧格式

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215212104833.png)

握手之后，所有数据都以「帧」为单位。一个帧的格式：

```text
 0                   1                   2                   3
 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1
+-+-+-+-+-------+-+-------------+-------------------------------+
|F|R|R|R| opcode|M| Payload len |    Extended payload length    |
|I|S|S|S|  (4)  |A|     (7)     |             (16/64)           |
|N|V|V|V|       |S|             |   (if payload len==126/127)   |
| |1|2|3|       |K|             |                               |
+-+-+-+-+-------+-+-------------+-------------------------------+
|     Extended payload length continued, if payload len == 127  |
+---------------------------------------------------------------+
|                      Masking-key (if MASK set)                |
+---------------------------------------------------------------+
|                         Payload Data                          |
+---------------------------------------------------------------+
```

逐字段：

- **FIN**（1 bit）：是不是消息的最后一帧。分片消息第一帧 FIN=0，最后一帧 FIN=1，中间用 opcode=0（continuation）的帧续上。
- **RSV1/2/3**（各 1 bit）：扩展位。没有协商任何扩展时必须为 0，否则协议错误。
- **opcode**（4 bit）：帧类型。`0x0` 续帧、`0x1` 文本、`0x2` 二进制、`0x8` 关闭、`0x9` ping、`0xA` pong。
- **MASK**（1 bit）：**客户端发往服务端的帧必须为 1**，服务端发往客户端的帧必须为 0。掩码不是加密，是为了防止恶意页面通过 WebSocket 帧构造能骗过中间缓存的 HTTP 请求（缓存投毒）。
- **Payload len**（7 bit）：小于 126 就直接是长度；等于 126 后面跟 2 字节（最大 65535）；等于 127 后面跟 8 字节（64 位长度）。
- **Masking-key**：MASK=1 时才有，4 字节；负载每个字节 `payload[i] ^= mask[i & 3]`。**同一个 XOR 既是加掩码也是去掩码**。
- **Payload**：真正的数据。

规则里最容易写错的是控制帧：

- 控制帧（opcode ≥ 0x8）**不能分片**（FIN 必须为 1），**负载不能超过 125 字节**，因为控制帧可能夹在分片消息中间，太大会让实现没法在固定缓冲区里处理。
- close 帧的负载要么 0 字节，要么至少 2 字节（前 2 字节是 16 位状态码），**1 字节的 close 帧是协议错误**。

我们的 `ws_try_frame` 按这些规则做校验，不合法就发一个带状态码的 close 帧然后关闭：

| 触发条件 | close 状态码 | 含义 |
| --- | --- | --- |
| RSV 不为 0 | `1002` | 协议错误 |
| 客户端帧没带掩码 | `1002` | 协议错误 |
| 控制帧被分片或负载 > 125 | `1002` | 协议错误 |
| close 帧负载正好 1 字节 | `1002` | 协议错误 |
| 帧长度 > 4096（`MAX_FRAME_SIZE`） | `1009` | 消息太大 |
| 文本/二进制帧 FIN=0（不支持分片） | `1003` | 不支持的数据类型 |
| 未知 opcode / continuation 帧 | `1003` | 不支持的数据类型 |

### 解析循环

和 HTTP 的 FSM 一样，WebSocket 的帧也可能半包、粘包，所以 `in_buf` + `out_buf` 两个缓冲区配一个 `while` 循环：

```c
/* 尽可能多地把 in_buf 里的完整帧处理掉 */
static void ws_process_frames(ws_conn_t *c) {
  while (c->in_len > 0 && !c->close_after_flush) {
    int consumed = ws_try_frame(c);
    if (consumed <= 0) break;
    if (consumed > c->in_len) consumed = c->in_len;
    memmove(c->in_buf, c->in_buf + consumed, (size_t)(c->in_len - consumed));
    c->in_len -= consumed;
  }
}
```

`ws_try_frame` 返回三种值：`> 0` 消费了多少字节（响应已追加到 `out_buf`）、`0` 数据不够或输出缓冲放不下、`-1` 协议错误（已经调 `ws_fail` 安排了 close 帧）。处理完一帧就把 `in_buf` 剩下的往前挪，接着解下一帧——**一次 `recv` 收到两帧也能都处理掉**。

`ws_read_callback` 的循环：先 `recv` 追加到 `in_buf`，如果还没握手就试握手；握手完成后循环「解析帧 → 发 `out_buf`」最多 16 轮，`ws_flush` 用 `send(..., MSG_NOSIGNAL)` 发，遇到 `EAGAIN` 就把 `epoll` 改成 `EPOLLIN | EPOLLOUT` 等下次可写。`close_after_flush` 标记在 close 帧或错误帧发出之后才真正关闭连接。

### 关键代码

完整实现见 [`HTTP-Server/ws_server.c`](https://github.com/foolwei-code/netWorking-Tutorial/blob/main/netWorking-Programming/HTTP-Server/ws_server.c)。连接对象在 Reactor 的 `connection_t` 基础上加了握手状态、输入缓冲和输出缓冲：

```c
typedef struct ws_conn {
  int fd;
  int is_listening;
  int handshake_done;
  int close_after_flush; /* 发完 out_buf 就关闭（协议错误 / close 握手） */

  char in_buf[IN_BUF_SIZE];
  int in_len;

  char out_buf[OUT_BUF_SIZE];
  int out_len;
  int out_sent;

  time_t last_active;
  struct ws_conn *prev;
  struct ws_conn *next;
} ws_conn_t;
```

`ws_try_frame` 是帧解析的核心：先校验 RSV / MASK / 控制帧规则，再处理 7 位、16 位、64 位三种长度，最后去掩码并分发：

```c
if (rsv != 0) { ws_fail(c, 1002); return -1; }      /* 没有协商扩展，RSV 必须为 0 */
if (!masked)  { ws_fail(c, 1002); return -1; }      /* 客户端帧必须带掩码 */
if (len == 126) {
  if (c->in_len < pos + 2) return 0;
  len = ((uint64_t)p[pos] << 8) | p[pos + 1];
  pos += 2;
} else if (len == 127) {
  if (c->in_len < pos + 8) return 0;
  len = 0;
  for (int i = 0; i < 8; i++) len = (len << 8) | p[pos + i];
  pos += 8;
}

if (opcode >= 0x8) {                                 /* 控制帧：不能分片，负载 <= 125 */
  if (!fin || len > 125) { ws_fail(c, 1002); return -1; }
  if (opcode == 0x8 && len == 1) { ws_fail(c, 1002); return -1; }
}
if (len > MAX_FRAME_SIZE) { ws_fail(c, 1009); return -1; }
if ((uint64_t)c->in_len < (uint64_t)pos + 4 + len) return 0; /* 帧还没收全 */

unsigned char mask[4];
memcpy(mask, p + pos, 4);
pos += 4;
unsigned char *payload = p + pos;
for (uint64_t i = 0; i < len; i++) payload[i] ^= mask[i & 3]; /* 去掩码 */
```

读完 socket 之后，`ws_read_callback` 先处理握手，再循环「解析帧 → flush」，发送遇到 `EAGAIN` 就把 epoll 改成 `EPOLLIN | EPOLLOUT`：

```c
if (!c->handshake_done) {
  int r = ws_try_handshake(c);
  if (r == 0) return;                 /* 握手请求还没收全 */
  if (r == -2) { ws_conn_free(c); return; }
  if (r == -1) { ws_flush(c); ws_conn_free(c); return; } /* 400 发完再关 */
}

for (int guard = 0; guard < 16; guard++) {
  int before = c->in_len;
  ws_process_frames(c);
  if (ws_flush(c) < 0) { ws_conn_free(c); return; }
  if (c->out_len > 0) return;                      /* 还有数据没发完，等 EPOLLOUT */
  if (c->in_len == 0 || c->in_len == before) return; /* 没有新进展：等更多数据 */
}
```

## FTP：两条 TCP 连接，一条发命令一条传内容

### 双连接模型

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215212016125.png)

FTP 诞生得比 HTTP 还早，它的设计思路和 HTTP 完全不同：**一个 FTP 会话有两条 TCP 连接**。

- **控制连接**（默认 21，我们监听 2121）：传文本命令和回复，一行一条，以 `\r\n` 结尾。登录、切目录、列目录、下载的「指令」都走这条连接。
- **数据连接**：真正传文件内容或目录列表的连接。它可以是**主动模式（PORT）**——服务器从 20 端口主动连客户端；也可以是**被动模式（PASV）**——服务器开一个临时端口，把 IP 和端口告诉客户端，让客户端来连。现代客户端和 NAT 环境下几乎都用 PASV。

我们实现的是 PASV 模式。一次下载的 7 步：

1. 客户端在控制连接发 `PASV`。
2. 服务器 `socket` + `bind` 到端口 0（内核分配临时端口）+ `listen`，回 `227 Entering Passive Mode (h1,h2,h3,h4,p1,p2).`，其中端口号 = `p1 * 256 + p2`。
3. 客户端用**另一条** TCP 连接连上这个临时端口。
4. 客户端在控制连接发 `RETR filename` 或 `LIST`。
5. 服务器回 `150 Opening data connection.`。
6. 服务器通过数据连接发送文件字节或目录列表。
7. 发完关闭数据连接，控制连接回 `226`（`RETR` 是 `226 Transfer complete.`，`LIST` 是 `226 Directory send OK.`）。

### 命令与回复

FTP 的回复都是「三位数字 + 空格 + 文本」，多行回复的第一行是 `三位数字-`（连字符），最后一行是 `三位数字 `（空格）。客户端只认数字，文本是给人看的。

| 命令 | 作用 | 成功回复 | 失败回复 |
| --- | --- | --- | --- |
| `USER <name>` | 用户名 | `331 Please specify the password.` | — |
| `PASS <pass>` | 密码 | `230 Login successful.` | — |
| `SYST` | 系统类型 | `215 UNIX Type: L8` | — |
| `FEAT` | 支持的特性 | `211-Features:` 多行 + `211 End` | — |
| `NOOP` | 空操作 | `200 NOOP ok.` | — |
| `TYPE I` / `TYPE A` | 二进制 / 文本 | `200 Switching to Binary mode.` / `200 Switching to ASCII mode.` | — |
| `PWD` / `XPWD` | 当前目录 | `257 "/sub" is the current directory.` | — |
| `CWD <dir>` / `XCWD` | 切目录 | `250 Directory successfully changed.` | `550 Failed to change directory.` |
| `PASV` | 进入被动模式 | `227 Entering Passive Mode (...)` | `425 Can't open passive connection.` |
| `LIST [dir]` | 目录详情 | `150 Here comes the directory listing.` → 数据 → `226 Directory send OK.` | `425 Use PASV first.` / `550 Failed to ...` |
| `NLST [dir]` | 只列文件名 | 同 `LIST`，数据里每行一个名字 | 同 `LIST` |
| `RETR <file>` | 下载文件 | `150 Opening BINARY mode data connection ...` → 数据 → `226 Transfer complete.` | `425 Use PASV first.` / `550 Failed to open file.` / `501 Missing file name.` |
| `QUIT` | 退出 | `221 Goodbye.` | — |
| 其他 | 不支持 | — | `502 Command not implemented.` |

几条状态规则：

- 连接建立后服务器主动发 `220 Mini FTP server ready.`。
- **登录前只允许** `USER`、`PASS`、`QUIT`、`SYST`、`FEAT`、`NOOP`，其他命令一律回 `530 Please login with USER and PASS.`。
- `USER` 把 `login_state` 置为 1（等密码），`PASS` 直接置为 2（已登录）——不校验用户名和密码，只演示登录流程；即使没发 `USER`，直接 `PASS` 也会成功。
- 没有先 `PASV` 就发 `LIST` / `RETR` → `425 Use PASV first.`。
- 文件不存在或目录切不过去 → `550`，并且**把已经建立的 PASV 监听 / 数据连接关掉**，让客户端的数据 socket 收到 EOF 而不是一直挂着。

### 单 Reactor 怎么管三种 fd

FTP 里同时存在三种角色不同的 socket，`ftp_conn_t` 用 `kind` 区分，全部注册在同一个 `epoll` 里：

| `kind` | 对应 fd | 关心的事件 | 回调行为 |
| --- | --- | --- | --- |
| `FTP_KIND_CONTROL` | 控制连接 | `EPOLLIN`（有回复要发时加 `EPOLLOUT`） | 按行读命令，执行 `handle_command`，flush 回复 |
| `FTP_KIND_PASV` | PASV 临时监听 fd | `EPOLLIN` | `accept` 一个数据连接，**立刻关闭监听 fd**，把新 fd 包成 `FTP_KIND_DATA` |
| `FTP_KIND_DATA` | 数据连接 | 初始 `EPOLLIN`，开始传输后切到 `EPOLLOUT` | 发目录列表 / 文件内容，发完 `finish_transfer` |

几个实现要点：

1. **PASV 监听是一次性的**。`pasv_accept_callback` 接受一个连接后就把监听 fd 关掉，符合 PASV「一次 `PASV` 命令对应一次数据传输」的语义，也避免客户端不连导致 fd 泄漏。
2. **「命令」和「数据」到达顺序不固定**。客户端可能先 `PASV`，连上数据端口，再发 `RETR`；也可能发完 `RETR` 才连数据端口。所以会话里有两个字段 `transfer_type`（待传什么）和 `data_conn`（数据连接是否已就绪），`start_transfer_if_ready` 只有在两者都就绪时才把数据 fd 改成 `EPOLLOUT` 开始发。
3. **`reply_after_transfer` 记着 226 的文本**。`finish_transfer(s, ok)` 统一负责：关数据连接、释放列表/文件缓冲、`transfer_type = TRANSFER_NONE`、控制连接回 `226`（或 `426`）。无论是 LIST 还是 RETR，结束时走同一个出口。
4. **数据连接发送同样要处理部分写**：`data_write_callback` 用 `send` 循环发，`EAGAIN` 直接返回等下一次 `EPOLLOUT`，偏移量存在 `list_offset` / `file_offset` 里。
5. **路径规范化和根目录锁定**：`path_normalize` 把 `cwd` 和参数拼起来，用 `strtok_r` 按 `/` 切段，`.` 跳过，`..` 弹栈（**栈空时就留在根目录**，不会逃出去），最后拼回 `/a/b` 形式的虚拟路径；`resolve_fs` 再在前面加上 `./ftp_root`。所以 `CWD ../../` 结果是 `/`，`RETR ../../etc/passwd` 变成 `/etc/passwd` 然后去 `./ftp_root/etc/passwd` 找——找不到，回 `550`。
6. **命令行的半包处理**：控制连接是文本行协议，`control_read_callback` 把 `recv` 到的数据追加到 `in_buf`，按 `\n` 切行（去掉行尾 `\r`），循环执行 `handle_command`。没收到完整行就留着等下次 `EPOLLIN`——和 HTTP 的 `parse_line` 一个套路，只是更简单。

### 关键代码

完整实现见 [`HTTP-Server/ftp_server.c`](https://github.com/foolwei-code/netWorking-Tutorial/blob/main/netWorking-Programming/HTTP-Server/ftp_server.c)。三种角色（控制连接、PASV 监听、数据连接）共用同一个 `ftp_conn_t`，用 `kind` 区分，后两者通过 `session` 指回控制连接：

```c
enum { FTP_KIND_CONTROL = 1, FTP_KIND_PASV = 2, FTP_KIND_DATA = 3 };
enum { TRANSFER_NONE = 0, TRANSFER_LIST, TRANSFER_RETR };

typedef struct ftp_conn {
  int fd;
  int kind;
  struct ftp_conn *session; /* PASV / DATA 连接指向所属的控制连接 */

  /* 以下字段只有控制连接使用 */
  char in_buf[CONTROL_BUF];
  int in_len;
  char out_buf[REPLY_BUF];
  int out_len;
  int out_sent;
  int login_state; /* 0=未登录 1=已发 USER 2=已登录 */
  int close_after_flush;
  char cwd[512];

  struct ftp_conn *pasv_conn; /* PASV 监听连接 */
  struct ftp_conn *data_conn; /* 已建立的数据连接 */

  int transfer_type;
  char *list_data; /* LIST 的目录列表内容 */
  size_t list_len;
  size_t list_offset;
  char *file_data; /* RETR 的 mmap 文件内容 */
  size_t file_size;
  size_t file_offset;
  char reply_after_transfer[128];

  time_t last_active;
  struct ftp_conn *prev;
  struct ftp_conn *next;
} ftp_conn_t;
```

路径规范化用 `strtok_r` 按 `/` 切段：`.` 跳过，`..` 弹栈，**栈空时就留在根目录**，最后拼回 `/a/b` 形式；`resolve_fs` 再在前面拼上 `./ftp_root`：

```c
char *parts[64];
int nparts = 0;
char *save = NULL;
for (char *tok = strtok_r(tmp, "/", &save); tok; tok = strtok_r(NULL, "/", &save)) {
  if (strcmp(tok, ".") == 0) continue;
  if (strcmp(tok, "..") == 0) {
    if (nparts > 0) nparts--; /* 已经在根目录时再 .. 也不动，锁死在根内 */
    continue;
  }
  if (nparts < 64) parts[nparts++] = tok;
}
```

PASV 监听是一次性的：`accept` 到一个数据连接后立刻关闭监听 fd，并把新 fd 包成 `FTP_KIND_DATA`；如果 `LIST` / `RETR` 已经先到了，`start_transfer_if_ready` 会马上开始发送：

```c
static void pasv_accept_callback(ftp_conn_t *p) {
  ftp_conn_t *s = p->session;
  int data_fd = accept(p->fd, NULL, NULL);
  if (data_fd == -1) {
    if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR) return;
    return;
  }
  set_nonblocking(data_fd);

  /* PASV 监听是一次性的：接受一个连接后关闭监听 */
  if (s->pasv_conn == p) s->pasv_conn = NULL;
  epoll_conn_close(p);

  ftp_conn_t *d = (ftp_conn_t *)calloc(1, sizeof(ftp_conn_t));
  if (!d) { close(data_fd); return; }
  d->fd = data_fd;
  d->kind = FTP_KIND_DATA;
  d->session = s;
  if (epoll_add(data_fd, EPOLLIN, d) == -1) { close(data_fd); free(d); return; }
  s->data_conn = d;
  start_transfer_if_ready(s); /* 如果 LIST / RETR 已经先到，马上开始发送 */
}
```

传输结束统一走 `finish_transfer(s, ok)`：关闭数据连接、释放列表 / 文件缓冲、清空 `transfer_type`，再往控制连接回 `226`（失败回 `426`）。`RETR` 失败（文件不存在、路径非法）时则走 `close_pending_data`，把已经建立的 PASV 监听和数据连接一起关掉，让客户端的数据 socket 收到 EOF，而不是一直挂着。

## 测试

两个服务器各配了一套 Python 测试脚本，覆盖正常流程和协议错误。

### WebSocket（`test_ws.py`，21 项）

```text
PASS  RFC 6455 handshake 101 + accept
PASS  text echo
PASS  binary echo 512B
PASS  ping -> pong
PASS  text echo 300B (len126)
PASS  binary echo 4096B
PASS  two frames in one packet
PASS  frame split across packets
PASS  close handshake
PASS  server closes after close frame
PASS  unmasked client frame -> close 1002
PASS  oversized frame -> close 1009
PASS  fragmented frame -> close 1003
PASS  unknown opcode -> close 1003
PASS  handshake missing key -> 400
PASS  handshake bad version -> 400
PASS  handshake bad upgrade -> 400
PASS  handshake with early frame: 101
PASS  handshake with early frame: echo
PASS  split handshake
PASS  10 clients x 20 frames

ALL TESTS PASSED (21 checks)
```

其中「len126」「two frames in one packet」「frame split across packets」「handshake with early frame」分别验证 16 位扩展长度、帧粘包、帧半包、握手与第一帧同包这四个边界。

### FTP（`test_ftp.py`，33 项）

```text
PASS  220 greeting
PASS  PWD before login -> 530
PASS  USER -> 331
PASS  PASS -> 230
PASS  SYST -> 215
PASS  FEAT multiline 211
PASS  TYPE I -> 200
PASS  PWD -> /
PASS  CWD sub -> 250
PASS  PWD -> /sub
PASS  PASV + RETR note.txt
PASS  CWD .. -> 250
PASS  PWD -> /
PASS  CWD /nonexist -> 550
PASS  CWD ../../ -> clamped to /
PASS  PASV + LIST
PASS  PASV + NLST names only
PASS  RETR /hello.txt content
PASS  LIST without PASV -> 425
PASS  RETR missing without PASV -> 425
PASS  RETR missing -> 550 + data closed
PASS  RETR ../../etc/passwd -> 550
PASS  unknown command -> 502
PASS  RETR 1MB binary integrity
PASS  two transfers on one control connection
PASS  QUIT -> 221
PASS  split command line
PASS  PASS after split USER
PASS  ftplib login/pwd/nlst
PASS  ftplib LIST
PASS  ftplib RETR hello.txt
PASS  ftplib CWD sub + RETR note.txt
PASS  5 ftplib clients x 3 downloads

ALL TESTS PASSED (33 checks)
```

最后 5 项直接用 Python 标准库 `ftplib` 当客户端：`login`、`pwd`、`nlst`、`LIST`、`RETR`、`cwd` 全部能正常工作，说明实现的子集和真实客户端兼容。其中 `nlst()` 走的是 `NLST` 命令；`RETR` 失败时服务端会主动关闭数据连接，客户端不会卡在读取数据上。

## 三种协议对比

| | HTTP | WebSocket | FTP |
| --- | --- | --- | --- |
| 连接数 | 一条连接多路请求（长连接） | 一条连接，握手后双向 | **两条**：控制 + 数据 |
| 消息边界 | 空行 + `Content-Length` | 帧头里的长度字段 | 控制连接按 `\r\n` 分行 |
| 谁先说话 | 客户端请求，服务器响应 | 握手后双方都可以主动发帧 | 服务器先 `220`，之后客户端发命令 |
| 分帧状态机 | 行状态机 + 主状态机 | 固定头 + 扩展长度 + 掩码 | 行缓冲（更简单） |
| 大块数据传输 | `mmap` + `writev` 发文件 | `out_buf` 攒帧，`send` 循环 | 数据连接上 `send` 循环 |
| 特殊之处 | 无状态、可流水线、空闲超时 | 掩码、控制帧、close 状态码 | 被动模式临时端口、路径锁根 |

## 小结

- **Reactor 与协议解耦**：事件循环只管「谁就绪、该读还是该写」，协议差异全部关在「解析状态机 + 响应生成」里。三个服务器共用同一个骨架。
- **WebSocket**：一次 HTTP Upgrade 握手（`Sec-WebSocket-Accept = Base64(SHA1(key + GUID))`）把连接切成帧协议；客户端帧必须掩码，控制帧不能分片且 ≤125 字节；错误用 close 帧状态码（1002/1003/1009）表达。
- **FTP**：控制连接发命令、PASV 临时端口开数据连接；单 Reactor 里用 `kind` 区分控制 / 被动监听 / 数据三种 fd；路径用「切段 + 弹栈 + 锁根」防穿越；传输失败一定要关数据连接。
- **所有协议共享同一组套路**：读缓冲 + 状态机 + 半包保留 + 粘包循环 + `EPOLLIN/EPOLLOUT` 切换 + 空闲超时。

到这里，从 TCP 回显、IO 多路复用、LT/ET、Reactor 三种模型，到 HTTP 服务器、状态机解析、WebSocket 与 FTP 扩展，这条「单线程 Reactor 写网络服务器」的线就串起来了。

---

代码地址：<https://github.com/foolwei-code/netWorking-Tutorial/tree/main/netWorking-Programming/HTTP-Server>
