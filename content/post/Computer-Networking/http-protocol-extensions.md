+++
date = '2026-12-15T21:18:00+08:00'
draft = false
title = 'HTTP 服务器（四）：同一套 Reactor 上的 WebSocket 与 FTP'
summary = '换协议要不要重写 Reactor？不用。WebSocket 和 FTP 都可以跑在同一个「单线程 + epoll + 非阻塞 fd + 连接对象 + 回调」骨架上：WebSocket 用一次 HTTP 升级请求把连接切换成帧协议，FTP 用一条控制连接发命令、另一条 PASV 数据连接传内容。真正变的只有两件事——字节怎么解析、响应怎么生成'
weight = 10
+++

## 换协议，Reactor 要不要改

前三篇的 HTTP 服务器里，Reactor 的骨架是：`epoll_wait` 等事件 → 按 `data.ptr` 找连接对象 → 调 `read_cb` / `write_cb` → 读写切换靠 `epoll_mod`。

现在要在这个仓库里再加两个服务器：`ws_server.c`（WebSocket 回显，8081 端口）和 `ftp_server.c`（FTP 服务器，2121 端口）。直觉上会想「协议都变了，是不是得重新设计」——实际上不用：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215212059608.png)

Reactor 只回答两个问题：**什么时候能读、什么时候能写**。至于读到的字节是 HTTP 报文、WebSocket 帧还是 FTP 命令，那是「解析状态机」的事；发回去的是 HTTP 响应、WebSocket 帧还是 FTP 回复，那是「响应生成」的事。把这两件事换掉，事件循环一行都不用改。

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

### 完整代码：ws_server.c

```c
/*
 * 基于单线程 Reactor 的 WebSocket 回显服务器
 *   - 握手：解析 HTTP Upgrade 请求，计算 Sec-WebSocket-Accept（SHA-1 + Base64）
 *   - 帧  ：FIN / opcode / MASK / payload len（7 / 16 / 64 位），客户端帧必须带掩码
 *   - 支持 text / binary 回显、ping → pong、close 握手
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/epoll.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#define WS_PORT 8081
#define IN_BUF_SIZE 8192
#define OUT_BUF_SIZE 16384
#define MAX_FRAME_SIZE 4096
#define HANDSHAKE_MAX 4096
#define MAX_EVENTS 64
#define IDLE_TIMEOUT 60 /* 秒 */
#define WS_GUID "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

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

static int g_epoll_fd = -1;
static ws_conn_t *g_conn_head = NULL;

/* ------------------ epoll / 连接管理 ------------------ */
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

static void conn_list_add(ws_conn_t *c) {
  c->prev = NULL;
  c->next = g_conn_head;
  if (g_conn_head) g_conn_head->prev = c;
  g_conn_head = c;
}

static void conn_list_remove(ws_conn_t *c) {
  if (c->prev)
    c->prev->next = c->next;
  else if (g_conn_head == c)
    g_conn_head = c->next;
  if (c->next) c->next->prev = c->prev;
  c->prev = c->next = NULL;
}

static ws_conn_t *conn_new(int fd) {
  ws_conn_t *c = (ws_conn_t *)calloc(1, sizeof(ws_conn_t));
  if (!c) return NULL;
  c->fd = fd;
  c->last_active = time(NULL);
  return c;
}

static void ws_conn_free(ws_conn_t *c) {
  if (!c) return;
  if (c->is_listening) {
    free(c);
    return;
  }
  conn_list_remove(c);
  if (c->fd >= 0) {
    epoll_ctl(g_epoll_fd, EPOLL_CTL_DEL, c->fd, NULL);
    close(c->fd);
    c->fd = -1;
  }
  free(c);
}

/* ------------------ SHA-1（RFC 3174） ------------------ */
typedef struct {
  uint32_t state[5];
  uint32_t count[2];
  unsigned char buffer[64];
} sha1_ctx_t;

#define ROTLEFT(a, b) (((a) << (b)) | ((a) >> (32 - (b))))

static void sha1_transform(uint32_t state[5], const unsigned char block[64]) {
  uint32_t w[80];
  for (int i = 0; i < 16; i++) {
    w[i] = ((uint32_t)block[i * 4] << 24) | ((uint32_t)block[i * 4 + 1] << 16) |
           ((uint32_t)block[i * 4 + 2] << 8) | (uint32_t)block[i * 4 + 3];
  }
  for (int i = 16; i < 80; i++) w[i] = ROTLEFT(w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16], 1);

  uint32_t a = state[0], b = state[1], c = state[2], d = state[3], e = state[4];
  for (int i = 0; i < 80; i++) {
    uint32_t f, k;
    if (i < 20) {
      f = (b & c) | ((~b) & d);
      k = 0x5A827999;
    } else if (i < 40) {
      f = b ^ c ^ d;
      k = 0x6ED9EBA1;
    } else if (i < 60) {
      f = (b & c) | (b & d) | (c & d);
      k = 0x8F1BBCDC;
    } else {
      f = b ^ c ^ d;
      k = 0xCA62C1D6;
    }
    uint32_t t = ROTLEFT(a, 5) + f + e + k + w[i];
    e = d;
    d = c;
    c = ROTLEFT(b, 30);
    b = a;
    a = t;
  }
  state[0] += a;
  state[1] += b;
  state[2] += c;
  state[3] += d;
  state[4] += e;
}

static void sha1_init(sha1_ctx_t *ctx) {
  ctx->state[0] = 0x67452301;
  ctx->state[1] = 0xEFCDAB89;
  ctx->state[2] = 0x98BADCFE;
  ctx->state[3] = 0x10325476;
  ctx->state[4] = 0xC3D2E1F0;
  ctx->count[0] = ctx->count[1] = 0;
}

static void sha1_update(sha1_ctx_t *ctx, const unsigned char *data, size_t len) {
  size_t i = 0;
  size_t j = (ctx->count[0] >> 3) & 63;
  uint32_t bits = (uint32_t)(len << 3);
  if ((ctx->count[0] += bits) < bits) ctx->count[1]++;
  ctx->count[1] += (uint32_t)(len >> 29);

  size_t part = 64 - j;
  if (len >= part) {
    memcpy(&ctx->buffer[j], data, part);
    sha1_transform(ctx->state, ctx->buffer);
    for (i = part; i + 63 < len; i += 64) sha1_transform(ctx->state, &data[i]);
    j = 0;
  }
  memcpy(&ctx->buffer[j], &data[i], len - i);
}

static void sha1_final(sha1_ctx_t *ctx, unsigned char digest[20]) {
  unsigned char finalcount[8];
  for (int i = 0; i < 8; i++) {
    finalcount[i] = (unsigned char)((ctx->count[(i >= 4) ? 0 : 1] >> ((3 - (i & 3)) * 8)) & 0xFF);
  }
  unsigned char pad = 0x80;
  sha1_update(ctx, &pad, 1);
  while ((ctx->count[0] & 504) != 448) {
    pad = 0x00;
    sha1_update(ctx, &pad, 1);
  }
  sha1_update(ctx, finalcount, 8);
  for (int i = 0; i < 20; i++) {
    digest[i] = (unsigned char)((ctx->state[i >> 2] >> ((3 - (i & 3)) * 8)) & 0xFF);
  }
}

/* ------------------ Base64（只用于 20 字节摘要） ------------------ */
static void base64_encode(const unsigned char *in, size_t len, char *out) {
  static const char tbl[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  size_t i = 0, o = 0;
  while (i + 3 <= len) {
    uint32_t v = ((uint32_t)in[i] << 16) | ((uint32_t)in[i + 1] << 8) | in[i + 2];
    out[o++] = tbl[(v >> 18) & 63];
    out[o++] = tbl[(v >> 12) & 63];
    out[o++] = tbl[(v >> 6) & 63];
    out[o++] = tbl[v & 63];
    i += 3;
  }
  if (len - i == 1) {
    uint32_t v = (uint32_t)in[i] << 16;
    out[o++] = tbl[(v >> 18) & 63];
    out[o++] = tbl[(v >> 12) & 63];
    out[o++] = '=';
    out[o++] = '=';
  } else if (len - i == 2) {
    uint32_t v = ((uint32_t)in[i] << 16) | ((uint32_t)in[i + 1] << 8);
    out[o++] = tbl[(v >> 18) & 63];
    out[o++] = tbl[(v >> 12) & 63];
    out[o++] = tbl[(v >> 6) & 63];
    out[o++] = '=';
  }
  out[o] = '\0';
}

/* Sec-WebSocket-Accept = base64(SHA1(key + GUID)) */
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

/* ------------------ 握手解析 ------------------ */
static const char *ci_strstr(const char *haystack, const char *needle) {
  size_t nlen = strlen(needle);
  if (nlen == 0) return haystack;
  for (const char *p = haystack; *p; p++) {
    if (strncasecmp(p, needle, nlen) == 0) return p;
  }
  return NULL;
}

/* 在握手请求中查找某个头部字段（大小写不敏感），找到返回 1 */
static int ws_find_header(const char *req, const char *name, char *value, size_t val_size) {
  size_t name_len = strlen(name);
  const char *line = strstr(req, "\r\n");
  if (!line) return 0;
  line += 2;
  while (*line && strncmp(line, "\r\n", 2) != 0) {
    const char *eol = strstr(line, "\r\n");
    if (!eol) break;
    if (strncasecmp(line, name, name_len) == 0 && line[name_len] == ':') {
      const char *v = line + name_len + 1;
      while (v < eol && (*v == ' ' || *v == '\t')) v++;
      size_t len = (size_t)(eol - v);
      if (len >= val_size) len = val_size - 1;
      memcpy(value, v, len);
      value[len] = '\0';
      return 1;
    }
    line = eol + 2;
  }
  return 0;
}

/*
 * 尝试解析握手请求：
 *   1 = 握手成功（101 响应已放进 out_buf）
 *   0 = 数据还不完整
 *  -1 = 握手非法（400 响应已放进 out_buf，flush 后关闭）
 *  -2 = 直接关闭（请求头过大或内部错误）
 */
static int ws_try_handshake(ws_conn_t *c) {
  int limit = c->in_len < HANDSHAKE_MAX ? c->in_len : HANDSHAKE_MAX;
  int header_end = -1;
  for (int i = 0; i + 3 < limit; i++) {
    if (memcmp(c->in_buf + i, "\r\n\r\n", 4) == 0) {
      header_end = i + 4;
      break;
    }
  }
  if (header_end < 0) {
    if (c->in_len >= HANDSHAKE_MAX) return -2;
    return 0;
  }

  char req[HANDSHAKE_MAX + 1];
  memcpy(req, c->in_buf, (size_t)header_end);
  req[header_end] = '\0';

  char key[128] = {0}, upgrade[64] = {0}, connection[128] = {0}, version[32] = {0};
  int ok = 1;
  if (strncmp(req, "GET ", 4) != 0) ok = 0;
  if (ok && (!ws_find_header(req, "Sec-WebSocket-Key", key, sizeof(key)) || key[0] == '\0')) ok = 0;
  if (ok && (!ws_find_header(req, "Upgrade", upgrade, sizeof(upgrade)) || strcasecmp(upgrade, "websocket") != 0))
    ok = 0;
  if (ok && (!ws_find_header(req, "Connection", connection, sizeof(connection)) ||
             ci_strstr(connection, "upgrade") == NULL))
    ok = 0;
  if (ok && (!ws_find_header(req, "Sec-WebSocket-Version", version, sizeof(version)) ||
             strcmp(version, "13") != 0))
    ok = 0;

  if (!ok) {
    int n = snprintf(c->out_buf, OUT_BUF_SIZE,
                     "HTTP/1.1 400 Bad Request\r\n"
                     "Sec-WebSocket-Version: 13\r\n"
                     "Content-Length: 0\r\n"
                     "Connection: close\r\n\r\n");
    c->out_len = n;
    c->out_sent = 0;
    c->close_after_flush = 1;
    printf("WebSocket handshake rejected: fd=%d\n", c->fd);
    return -1;
  }

  char accept[64];
  ws_compute_accept(key, accept);
  int n = snprintf(c->out_buf, OUT_BUF_SIZE,
                   "HTTP/1.1 101 Switching Protocols\r\n"
                   "Upgrade: websocket\r\n"
                   "Connection: Upgrade\r\n"
                   "Sec-WebSocket-Accept: %s\r\n\r\n",
                   accept);
  if (n <= 0 || n >= OUT_BUF_SIZE) return -2;
  c->out_len = n;
  c->out_sent = 0;

  /* 把握手请求从输入缓冲区移除，后面可能已经跟着第一帧 */
  memmove(c->in_buf, c->in_buf + header_end, (size_t)(c->in_len - header_end));
  c->in_len -= header_end;
  c->handshake_done = 1;
  printf("WebSocket handshake ok: fd=%d accept=%s\n", c->fd, accept);
  return 1;
}

/* ------------------ WebSocket 帧 ------------------ */
/* 往 out_buf 追加一个服务端帧（FIN=1，不掩码）；空间不够返回 -1 */
static int ws_send_frame(ws_conn_t *c, int opcode, const unsigned char *data, size_t len) {
  if (c->out_len + 10 + (int)len > OUT_BUF_SIZE) return -1;
  unsigned char *o = (unsigned char *)c->out_buf + c->out_len;
  int n = 0;
  o[n++] = (unsigned char)(0x80 | (opcode & 0x0F));
  if (len < 126) {
    o[n++] = (unsigned char)len;
  } else if (len <= 0xFFFF) {
    o[n++] = 126;
    o[n++] = (unsigned char)((len >> 8) & 0xFF);
    o[n++] = (unsigned char)(len & 0xFF);
  } else {
    o[n++] = 127;
    for (int i = 7; i >= 0; i--) o[n++] = (unsigned char)((len >> (i * 8)) & 0xFF);
  }
  if (len > 0) memcpy(o + n, data, len);
  n += (int)len;
  c->out_len += n;
  return 0;
}

/* 发送 close 帧并标记关闭（协议错误时用） */
static void ws_fail(ws_conn_t *c, int code) {
  unsigned char payload[2] = {(unsigned char)((code >> 8) & 0xFF), (unsigned char)(code & 0xFF)};
  ws_send_frame(c, 0x8, payload, 2);
  c->close_after_flush = 1;
}

/*
 * 尝试从 in_buf 解析一个完整帧：
 *   > 0 : 消费的字节数（响应已追加到 out_buf）
 *   0   : 数据不够，或 out_buf 暂时放不下
 *  -1   : 协议错误（已安排 close 帧并标记关闭）
 */
static int ws_try_frame(ws_conn_t *c) {
  unsigned char *p = (unsigned char *)c->in_buf;
  if (c->in_len < 2) return 0;

  unsigned char b0 = p[0], b1 = p[1];
  int fin = (b0 & 0x80) != 0;
  int rsv = b0 & 0x70;
  int opcode = b0 & 0x0F;
  int masked = (b1 & 0x80) != 0;
  uint64_t len = b1 & 0x7F;
  int pos = 2;

  if (rsv != 0) { /* 没有协商任何扩展，RSV 必须为 0 */
    ws_fail(c, 1002);
    return -1;
  }
  if (!masked) { /* 客户端发来的帧必须带掩码 */
    ws_fail(c, 1002);
    return -1;
  }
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

  if (opcode >= 0x8) { /* 控制帧：不能分片，负载不能超过 125 字节 */
    if (!fin || len > 125) {
      ws_fail(c, 1002);
      return -1;
    }
    if (opcode == 0x8 && len == 1) { /* close 帧要么没负载，要么带 2 字节状态码 */
      ws_fail(c, 1002);
      return -1;
    }
  }
  if (len > MAX_FRAME_SIZE) {
    ws_fail(c, 1009); /* Message Too Big */
    return -1;
  }
  if ((uint64_t)c->in_len < (uint64_t)pos + 4 + len) return 0; /* 帧还没收全 */
  if (c->out_len + 10 + (int)len > OUT_BUF_SIZE) return 0;     /* 输出缓冲暂时放不下 */

  unsigned char mask[4];
  memcpy(mask, p + pos, 4);
  pos += 4;
  unsigned char *payload = p + pos;
  for (uint64_t i = 0; i < len; i++) payload[i] ^= mask[i & 3]; /* 去掩码 */

  int consumed = pos + (int)len;
  switch (opcode) {
    case 0x1: /* text */
    case 0x2: /* binary */
      if (!fin) { /* 演示服务器不支持分片消息 */
        ws_fail(c, 1003);
        return -1;
      }
      ws_send_frame(c, opcode, payload, (size_t)len); /* 原样回显 */
      break;
    case 0x8: /* close：回一个 close 帧，然后关闭 */
      ws_send_frame(c, 0x8, payload, (size_t)(len >= 2 ? 2 : 0));
      c->close_after_flush = 1;
      break;
    case 0x9: /* ping → pong，负载原样带回 */
      ws_send_frame(c, 0xA, payload, (size_t)len);
      break;
    case 0xA: /* pong：忽略 */
      break;
    default:
      ws_fail(c, 1003); /* 不支持的 opcode（含 continuation） */
      return -1;
  }
  return consumed;
}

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

/*
 * 把 out_buf 尽量发出去：
 *   返回 0 表示连接还活着（可能还有数据没发完，已注册 EPOLLOUT）
 *   返回 -1 表示应当关闭并释放连接
 */
static int ws_flush(ws_conn_t *c) {
  while (c->out_sent < c->out_len) {
    ssize_t n = send(c->fd, c->out_buf + c->out_sent, (size_t)(c->out_len - c->out_sent), MSG_NOSIGNAL);
    if (n > 0) {
      c->out_sent += (int)n;
      continue;
    }
    if (n < 0 && errno == EINTR) continue;
    if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
      epoll_mod(c->fd, EPOLLIN | EPOLLOUT, c);
      return 0;
    }
    return -1;
  }
  c->out_len = 0;
  c->out_sent = 0;
  if (c->close_after_flush) return -1;
  epoll_mod(c->fd, EPOLLIN, c);
  return 0;
}

/* ------------------ 回调函数 ------------------ */
static void ws_read_callback(ws_conn_t *c) {
  c->last_active = time(NULL);
  if (c->in_len >= IN_BUF_SIZE) {
    ws_conn_free(c);
    return;
  }

  ssize_t n;
  do {
    n = recv(c->fd, c->in_buf + c->in_len, (size_t)(IN_BUF_SIZE - c->in_len), 0);
  } while (n < 0 && errno == EINTR);
  if (n == 0) {
    ws_conn_free(c);
    return;
  }
  if (n < 0) {
    if (errno == EAGAIN || errno == EWOULDBLOCK) return;
    ws_conn_free(c);
    return;
  }
  c->in_len += (int)n;

  if (!c->handshake_done) {
    int r = ws_try_handshake(c);
    if (r == 0) return;
    if (r == -2) {
      ws_conn_free(c);
      return;
    }
    if (r == -1) {
      ws_flush(c);
      ws_conn_free(c);
      return;
    }
  }

  for (int guard = 0; guard < 16; guard++) {
    int before = c->in_len;
    ws_process_frames(c);
    if (ws_flush(c) < 0) {
      ws_conn_free(c);
      return;
    }
    if (c->out_len > 0) return;                    /* 还有数据没发完，等 EPOLLOUT */
    if (c->in_len == 0 || c->in_len == before) return; /* 没有新进展：等更多数据 */
  }
}

static void ws_write_callback(ws_conn_t *c) {
  c->last_active = time(NULL);
  if (ws_flush(c) < 0) ws_conn_free(c);
}

static void ws_accept_callback(int fd, ws_conn_t *listen_conn) {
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

    ws_conn_t *c = conn_new(client_fd);
    if (!c) {
      close(client_fd);
      continue;
    }
    conn_list_add(c);
    if (epoll_add(client_fd, EPOLLIN, c) == -1) {
      perror("epoll_add");
      ws_conn_free(c);
      continue;
    }
    printf("Accepted fd=%d from %s:%d\n", client_fd, inet_ntoa(client_addr.sin_addr),
           ntohs(client_addr.sin_port));
  }
}

static void close_idle_connections(void) {
  time_t now = time(NULL);
  ws_conn_t *c = g_conn_head;
  while (c) {
    ws_conn_t *next = c->next;
    if (now - c->last_active > IDLE_TIMEOUT) {
      printf("Close idle connection fd=%d\n", c->fd);
      ws_conn_free(c);
    }
    c = next;
  }
}

/* ------------------ Main ------------------ */
int main(void) {
  signal(SIGPIPE, SIG_IGN);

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
  addr.sin_port = htons(WS_PORT);
  if (bind(server_fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
    perror("bind");
    return 1;
  }
  if (listen(server_fd, SOMAXCONN) < 0) {
    perror("listen");
    return 1;
  }

  ws_conn_t *listen_conn = conn_new(server_fd);
  if (!listen_conn) {
    perror("conn_new");
    return 1;
  }
  listen_conn->is_listening = 1;
  if (epoll_add(server_fd, EPOLLIN, listen_conn) == -1) {
    perror("epoll_add");
    return 1;
  }

  printf("WebSocket echo server (Single Reactor) running on port %d\n", WS_PORT);

  struct epoll_event events[MAX_EVENTS];
  while (1) {
    int n = epoll_wait(g_epoll_fd, events, MAX_EVENTS, 1000);
    if (n < 0) {
      if (errno == EINTR) continue;
      perror("epoll_wait");
      break;
    }
    for (int i = 0; i < n; i++) {
      ws_conn_t *c = (ws_conn_t *)events[i].data.ptr;
      uint32_t ev = events[i].events;
      if (ev & EPOLLIN) {
        if (c->is_listening)
          ws_accept_callback(c->fd, c);
        else
          ws_read_callback(c);
      } else if (ev & EPOLLOUT) {
        ws_write_callback(c);
      } else if (ev & (EPOLLERR | EPOLLHUP)) {
        if (!c->is_listening) ws_conn_free(c);
      }
    }
    close_idle_connections();
  }

  close(server_fd);
  close(g_epoll_fd);
  return 0;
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
7. 发完关闭数据连接，控制连接回 `226 Transfer complete.`。

### 命令与回复

FTP 的回复都是「三位数字 + 空格 + 文本」，多行回复的第一行是 `三位数字-`（连字符），最后一行是 `三位数字 `（空格）。客户端只认数字，文本是给人看的。

| 命令 | 作用 | 成功回复 | 失败回复 |
| --- | --- | --- | --- |
| `USER <name>` | 用户名 | `331 Password required.` | — |
| `PASS <pass>` | 密码 | `230 Logged in.` | `530 Login incorrect.` |
| `SYST` | 系统类型 | `215 UNIX Type: L8` | — |
| `FEAT` | 支持的特性 | `211-Features:` 多行 + `211 End` | — |
| `NOOP` | 空操作 | `200 OK` | — |
| `TYPE I` / `TYPE A` | 二进制 / 文本 | `200 Type set to I.` | `501` |
| `PWD` / `XPWD` | 当前目录 | `257 "/sub" is current directory.` | — |
| `CWD <dir>` / `XCWD` | 切目录 | `250 Directory changed.` | `550` |
| `PASV` | 进入被动模式 | `227 Entering Passive Mode (...)` | `425` |
| `LIST [dir]` | 目录详情 | `150` → 数据 → `226` | `425` / `550` |
| `NLST [dir]` | 只列文件名 | `150` → 数据 → `226` | `425` / `550` |
| `RETR <file>` | 下载文件 | `150` → 数据 → `226` | `425` / `550` |
| `QUIT` | 退出 | `221 Bye.` | — |
| 其他 | 不支持 | — | `502 Command not implemented.` |

几条状态规则：

- 连接建立后服务器主动发 `220 Mini FTP server ready.`。
- **登录前只允许** `USER`、`PASS`、`QUIT`、`SYST`、`FEAT`、`NOOP`，其他命令一律回 `530 Please login first.`。
- `USER` 之后 `login_state = 1`（等密码），`PASS` 之后 `login_state = 2`（已登录）。用户名密码随便填，只要流程走对。
- 没有先 `PASV` 就发 `LIST`/`RETR` → `425 Use PASV first.`。
- 文件不存在或目录切不过去 → `550`，并且**把已经建立的 PASV 监听 / 数据连接关掉**，让客户端的数据 socket 收到 EOF 而不是一直挂着。

### 单 Reactor 怎么管三种 fd

FTP 里同时存在三种角色不同的 socket，`ftp_conn_t` 用 `kind` 区分，全部注册在同一个 `epoll` 里：

| `kind` | 对应 fd | 关心的事件 | 回调行为 |
| --- | --- | --- | --- |
| `FTP_KIND_CONTROL` | 控制连接 | `EPOLLIN`（有回复要发时加 `EPOLLOUT`） | 按行读命令，执行 `handle_command`，flush 回复 |
| `FTP_KIND_PASV` | PASV 临时监听 fd | `EPOLLIN` | `accept` 一个数据连接，**立刻关闭监听 fd**，把新 fd 包成 `FTP_KIND_DATA` |
| `FTP_KIND_DATA` | 数据连接 | 传输时 `EPOLLOUT`（下载）或 `EPOLLIN`（上传） | 发目录列表 / 文件内容，发完 `finish_transfer` |

几个实现要点：

1. **PASV 监听是一次性的**。`pasv_accept_callback` 接受一个连接后就把监听 fd 关掉，符合 PASV「一次 `PASV` 命令对应一次数据传输」的语义，也避免客户端不连导致 fd 泄漏。
2. **「命令」和「数据」到达顺序不固定**。客户端可能先 `PASV`，连上数据端口，再发 `RETR`；也可能发完 `RETR` 才连数据端口。所以会话里有两个字段 `transfer_type`（待传什么）和 `data_conn`（数据连接是否已就绪），`start_transfer_if_ready` 只有在两者都就绪时才把数据 fd 改成 `EPOLLOUT` 开始发。
3. **`reply_after_transfer` 记着 226 的文本**。`finish_transfer(s, ok)` 统一负责：关数据连接、释放列表/文件缓冲、`transfer_type = TRANSFER_NONE`、控制连接回 `226`（或 `426`）。无论是 LIST 还是 RETR，结束时走同一个出口。
4. **数据连接发送同样要处理部分写**：`data_write_callback` 用 `send` 循环发，`EAGAIN` 直接返回等下一次 `EPOLLOUT`，偏移量存在 `list_offset` / `file_offset` 里。
5. **路径规范化和根目录锁定**：`path_normalize` 把 `cwd` 和参数拼起来，用 `strtok_r` 按 `/` 切段，`.` 跳过，`..` 弹栈（**栈空时就留在根目录**，不会逃出去），最后拼回 `/a/b` 形式的虚拟路径；`resolve_fs` 再在前面加上 `./ftp_root`。所以 `CWD ../../` 结果是 `/`，`RETR ../../etc/passwd` 变成 `/etc/passwd` 然后去 `./ftp_root/etc/passwd` 找——找不到，回 `550`。
6. **命令行的半包处理**：控制连接是文本行协议，`control_read_callback` 把 `recv` 到的数据追加到 `in_buf`，按 `\n` 切行（去掉行尾 `\r`），循环执行 `handle_command`。没收到完整行就留着等下次 `EPOLLIN`——和 HTTP 的 `parse_line` 一个套路，只是更简单。

### 完整代码：ftp_server.c

```c
/*
 * 基于单线程 Reactor 的极简 FTP 服务器（被动模式 PASV）
 *   - 控制连接：行文本协议（USER / PASS / TYPE / PWD / CWD / PASV / LIST / RETR / QUIT ...）
 *   - 数据连接：PASV 时监听一个临时端口，LIST / RETR 时通过这条连接发送数据
 *   - 所有 fd（控制连接、PASV 监听、数据连接）都在同一个 epoll 里，不阻塞
 */
#include <arpa/inet.h>
#include <dirent.h>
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
#include <time.h>
#include <unistd.h>

#define FTP_PORT 2121
#define FTP_ROOT "./ftp_root"
#define CONTROL_BUF 1024
#define REPLY_BUF 4096
#define MAX_EVENTS 64
#define IDLE_TIMEOUT 120 /* 秒 */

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

static int g_epoll_fd = -1;
static ftp_conn_t *g_session_head = NULL;

/* ------------------ epoll / 基础工具 ------------------ */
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

static void conn_list_add(ftp_conn_t *s) {
  s->prev = NULL;
  s->next = g_session_head;
  if (g_session_head) g_session_head->prev = s;
  g_session_head = s;
}

static void conn_list_remove(ftp_conn_t *s) {
  if (s->prev)
    s->prev->next = s->next;
  else if (g_session_head == s)
    g_session_head = s->next;
  if (s->next) s->next->prev = s->prev;
  s->prev = s->next = NULL;
}

/* 关闭并释放一个 fd 对应的连接对象（不处理它指向的 session） */
static void epoll_conn_close(ftp_conn_t *c) {
  if (!c) return;
  if (c->fd >= 0) {
    epoll_ctl(g_epoll_fd, EPOLL_CTL_DEL, c->fd, NULL);
    close(c->fd);
    c->fd = -1;
  }
  free(c);
}

static void free_transfer_buffers(ftp_conn_t *s) {
  free(s->list_data);
  s->list_data = NULL;
  s->list_len = 0;
  s->list_offset = 0;
  if (s->file_data) {
    munmap(s->file_data, s->file_size);
    s->file_data = NULL;
  }
  s->file_size = 0;
  s->file_offset = 0;
}

/* 释放整个控制会话：包括 PASV 监听、数据连接和传输缓冲 */
static void session_free(ftp_conn_t *s) {
  if (!s) return;
  if (s->pasv_conn) {
    epoll_conn_close(s->pasv_conn);
    s->pasv_conn = NULL;
  }
  if (s->data_conn) {
    epoll_conn_close(s->data_conn);
    s->data_conn = NULL;
  }
  free_transfer_buffers(s);
  conn_list_remove(s);
  epoll_conn_close(s);
}

/* ------------------ 路径处理 ------------------ */
/* 把 cwd 和 arg 拼起来并规范化（处理 "." 和 ".."），结果形如 "/a/b"；不允许逃出根目录 */
static int path_normalize(const char *cwd, const char *arg, char *out, size_t outsz) {
  char tmp[1024];
  int n;
  if (arg[0] == '/')
    n = snprintf(tmp, sizeof(tmp), "%s", arg);
  else
    n = snprintf(tmp, sizeof(tmp), "%s/%s", cwd, arg);
  if (n < 0 || (size_t)n >= sizeof(tmp)) return -1;

  char *parts[64];
  int nparts = 0;
  char *save = NULL;
  for (char *tok = strtok_r(tmp, "/", &save); tok; tok = strtok_r(NULL, "/", &save)) {
    if (strcmp(tok, ".") == 0) continue;
    if (strcmp(tok, "..") == 0) {
      if (nparts > 0) nparts--;
      continue;
    }
    if (nparts < 64) parts[nparts++] = tok;
  }

  if (nparts == 0) {
    if (outsz < 2) return -1;
    strcpy(out, "/");
    return 0;
  }
  size_t pos = 0;
  for (int i = 0; i < nparts; i++) {
    int w = snprintf(out + pos, outsz - pos, "/%s", parts[i]);
    if (w < 0 || (size_t)w >= outsz - pos) return -1;
    pos += (size_t)w;
  }
  return 0;
}

/* 虚拟路径 → 真实文件系统路径 */
static int resolve_fs(const char *vpath, char *out, size_t outsz) {
  int n = snprintf(out, outsz, "%s%s", FTP_ROOT, vpath);
  return (n < 0 || (size_t)n >= outsz) ? -1 : 0;
}

/* ------------------ 控制连接回复 ------------------ */
static void control_reply(ftp_conn_t *s, const char *fmt, ...) {
  if (s->out_len >= REPLY_BUF) return;
  va_list ap;
  va_start(ap, fmt);
  int len = vsnprintf(s->out_buf + s->out_len, (size_t)(REPLY_BUF - s->out_len), fmt, ap);
  va_end(ap);
  if (len < 0) return;
  if (s->out_len + len >= REPLY_BUF) len = REPLY_BUF - s->out_len - 1;
  s->out_len += len;
}

/* 尽量把 out_buf 发出去；返回 0 表示连接还活着，-1 表示应当释放 */
static int control_flush(ftp_conn_t *s) {
  while (s->out_sent < s->out_len) {
    ssize_t n = send(s->fd, s->out_buf + s->out_sent, (size_t)(s->out_len - s->out_sent), MSG_NOSIGNAL);
    if (n > 0) {
      s->out_sent += (int)n;
      continue;
    }
    if (n < 0 && errno == EINTR) continue;
    if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
      epoll_mod(s->fd, EPOLLIN | EPOLLOUT, s);
      return 0;
    }
    return -1;
  }
  s->out_len = 0;
  s->out_sent = 0;
  if (s->close_after_flush) return -1;
  epoll_mod(s->fd, EPOLLIN, s);
  return 0;
}

/* ------------------ 数据传输 ------------------ */
static void finish_transfer(ftp_conn_t *s, int ok) {
  if (s->data_conn) {
    epoll_conn_close(s->data_conn);
    s->data_conn = NULL;
  }
  free_transfer_buffers(s);
  s->transfer_type = TRANSFER_NONE;
  if (ok)
    control_reply(s, "%s", s->reply_after_transfer[0] ? s->reply_after_transfer : "226 Transfer complete.\r\n");
  else
    control_reply(s, "426 Connection closed; transfer aborted.\r\n");
}

/* 数据连接和传输任务都就绪时，开始监听数据 fd 可写 */
static void start_transfer_if_ready(ftp_conn_t *s) {
  if (s->transfer_type == TRANSFER_NONE || !s->data_conn) return;
  epoll_mod(s->data_conn->fd, EPOLLOUT, s->data_conn);
}

/* 数据连接可写：把目录列表或文件内容发完 */
static void data_write_callback(ftp_conn_t *d) {
  ftp_conn_t *s = d->session;
  if (!s || s->transfer_type == TRANSFER_NONE) return;

  char *buf;
  size_t total, *offset;
  if (s->transfer_type == TRANSFER_LIST) {
    buf = s->list_data;
    total = s->list_len;
    offset = &s->list_offset;
  } else {
    buf = s->file_data;
    total = s->file_size;
    offset = &s->file_offset;
  }

  while (*offset < total) {
    ssize_t n = send(d->fd, buf + *offset, total - *offset, MSG_NOSIGNAL);
    if (n > 0) {
      *offset += (size_t)n;
      continue;
    }
    if (n < 0 && errno == EINTR) continue;
    if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) return;
    finish_transfer(s, 0);
    if (control_flush(s) < 0) session_free(s);
    return;
  }
  finish_transfer(s, 1);
  if (control_flush(s) < 0) session_free(s);
}

/* 数据连接可读：正常情况客户端不会发数据，读到 0 说明对端提前关闭 */
static void data_read_callback(ftp_conn_t *d) {
  ftp_conn_t *s = d->session;
  char tmp[256];
  ssize_t n = recv(d->fd, tmp, sizeof(tmp), 0);
  if (n == 0 || (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)) {
    finish_transfer(s, 0);
    if (control_flush(s) < 0) session_free(s);
  }
}

/* PASV 监听可读：客户端连上数据端口 */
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

  if (s->data_conn) { /* 理论上不会出现，保险起见 */
    epoll_conn_close(s->data_conn);
    s->data_conn = NULL;
  }
  ftp_conn_t *d = (ftp_conn_t *)calloc(1, sizeof(ftp_conn_t));
  if (!d) {
    close(data_fd);
    return;
  }
  d->fd = data_fd;
  d->kind = FTP_KIND_DATA;
  d->session = s;
  if (epoll_add(data_fd, EPOLLIN, d) == -1) {
    close(data_fd);
    free(d);
    return;
  }
  s->data_conn = d;
  printf("[ftp] data connection established (control fd=%d)\n", s->fd);
  start_transfer_if_ready(s); /* 如果 LIST / RETR 已经先到，马上开始发送 */
}

/* ------------------ 命令处理 ------------------ */
static void enter_pasv(ftp_conn_t *s) {
  if (s->pasv_conn) {
    epoll_conn_close(s->pasv_conn);
    s->pasv_conn = NULL;
  }
  if (s->data_conn) {
    epoll_conn_close(s->data_conn);
    s->data_conn = NULL;
  }
  if (s->transfer_type != TRANSFER_NONE) {
    free_transfer_buffers(s);
    s->transfer_type = TRANSFER_NONE;
  }

  int fd = socket(AF_INET, SOCK_STREAM, 0);
  if (fd == -1) {
    control_reply(s, "425 Can't open passive connection.\r\n");
    return;
  }
  int opt = 1;
  setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));
  set_nonblocking(fd);

  struct sockaddr_in addr;
  bzero(&addr, sizeof(addr));
  addr.sin_family = AF_INET;
  addr.sin_addr.s_addr = htonl(INADDR_ANY);
  addr.sin_port = 0; /* 让内核分配临时端口 */
  if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0 || listen(fd, 1) < 0) {
    close(fd);
    control_reply(s, "425 Can't open passive connection.\r\n");
    return;
  }

  struct sockaddr_in local;
  socklen_t len = sizeof(local);
  getsockname(fd, (struct sockaddr *)&local, &len);
  int port = ntohs(local.sin_port);

  /* 控制连接本端的 IP，回给客户端去连接 */
  struct sockaddr_in ctl;
  socklen_t clen = sizeof(ctl);
  getsockname(s->fd, (struct sockaddr *)&ctl, &clen);
  unsigned char *ip = (unsigned char *)&ctl.sin_addr.s_addr;

  ftp_conn_t *p = (ftp_conn_t *)calloc(1, sizeof(ftp_conn_t));
  if (!p) {
    close(fd);
    control_reply(s, "425 Can't open passive connection.\r\n");
    return;
  }
  p->fd = fd;
  p->kind = FTP_KIND_PASV;
  p->session = s;
  if (epoll_add(fd, EPOLLIN, p) == -1) {
    close(fd);
    free(p);
    control_reply(s, "425 Can't open passive connection.\r\n");
    return;
  }
  s->pasv_conn = p;
  control_reply(s, "227 Entering Passive Mode (%u,%u,%u,%u,%d,%d).\r\n", ip[0], ip[1], ip[2], ip[3],
                port >> 8, port & 0xFF);
}

/* 传输命令失败时，关闭已经建立的 PASV 监听 / 数据连接，让客户端的数据 socket 收到 EOF */
static void close_pending_data(ftp_conn_t *s) {
  if (s->data_conn) {
    epoll_conn_close(s->data_conn);
    s->data_conn = NULL;
  }
  if (s->pasv_conn) {
    epoll_conn_close(s->pasv_conn);
    s->pasv_conn = NULL;
  }
}

static void handle_list(ftp_conn_t *s, const char *arg, int names_only) {
  if (!s->pasv_conn && !s->data_conn) {
    control_reply(s, "425 Use PASV first.\r\n");
    return;
  }
  if (s->transfer_type != TRANSFER_NONE) {
    control_reply(s, "425 Another transfer is in progress.\r\n");
    return;
  }

  char vpath[512], fspath[768];
  if (path_normalize(s->cwd, arg[0] ? arg : ".", vpath, sizeof(vpath)) != 0 ||
      resolve_fs(vpath, fspath, sizeof(fspath)) != 0) {
    close_pending_data(s);
    control_reply(s, "550 Failed to list directory.\r\n");
    return;
  }
  DIR *dir = opendir(fspath);
  if (!dir) {
    close_pending_data(s);
    control_reply(s, "550 Failed to open directory.\r\n");
    return;
  }

  size_t cap = 4096, len = 0;
  char *buf = (char *)malloc(cap);
  if (!buf) {
    closedir(dir);
    close_pending_data(s);
    control_reply(s, "451 Local error.\r\n");
    return;
  }

  struct dirent *ent;
  while ((ent = readdir(dir)) != NULL) {
    if (strcmp(ent->d_name, ".") == 0 || strcmp(ent->d_name, "..") == 0) continue;
    char child[1024];
    int cn = snprintf(child, sizeof(child), "%s/%s", fspath, ent->d_name);
    if (cn < 0 || (size_t)cn >= sizeof(child)) continue;
    if (names_only) { /* NLST：只回文件名 */
      char name_line[512];
      int nl = snprintf(name_line, sizeof(name_line), "%s\r\n", ent->d_name);
      if (nl <= 0 || (size_t)nl >= sizeof(name_line)) continue;
      if (len + (size_t)nl + 1 > cap) {
        cap *= 2;
        char *nb = (char *)realloc(buf, cap);
        if (!nb) {
          free(buf);
          closedir(dir);
          close_pending_data(s);
          control_reply(s, "451 Local error.\r\n");
          return;
        }
        buf = nb;
      }
      memcpy(buf + len, name_line, (size_t)nl);
      len += (size_t)nl;
      continue;
    }

    struct stat st;
    if (stat(child, &st) != 0) continue;

    char perms[11] = "-rw-r--r--";
    if (S_ISDIR(st.st_mode)) perms[0] = 'd';
    char date[32] = "Jan 01 00:00";
    struct tm *tm = localtime(&st.st_mtime);
    if (tm) strftime(date, sizeof(date), "%b %d %H:%M", tm);

    char line[512];
    int n = snprintf(line, sizeof(line), "%s 1 ftp ftp %lld %s %s\r\n", perms,
                     (long long)st.st_size, date, ent->d_name);
    if (n <= 0 || (size_t)n >= sizeof(line)) continue;
    if (len + (size_t)n + 1 > cap) {
      cap *= 2;
      char *nb = (char *)realloc(buf, cap);
      if (!nb) {
        free(buf);
        closedir(dir);
        close_pending_data(s);
        control_reply(s, "451 Local error.\r\n");
        return;
      }
      buf = nb;
    }
    memcpy(buf + len, line, (size_t)n);
    len += (size_t)n;
  }
  closedir(dir);

  s->list_data = buf;
  s->list_len = len;
  s->list_offset = 0;
  s->transfer_type = TRANSFER_LIST;
  snprintf(s->reply_after_transfer, sizeof(s->reply_after_transfer), "226 Directory send OK.\r\n");
  control_reply(s, "150 Here comes the directory listing.\r\n");
  start_transfer_if_ready(s);
}

static void handle_retr(ftp_conn_t *s, const char *arg) {
  if (arg[0] == '\0') {
    close_pending_data(s);
    control_reply(s, "501 Missing file name.\r\n");
    return;
  }
  if (!s->pasv_conn && !s->data_conn) {
    control_reply(s, "425 Use PASV first.\r\n");
    return;
  }
  if (s->transfer_type != TRANSFER_NONE) {
    control_reply(s, "425 Another transfer is in progress.\r\n");
    return;
  }

  char vpath[512], fspath[768];
  if (path_normalize(s->cwd, arg, vpath, sizeof(vpath)) != 0 ||
      resolve_fs(vpath, fspath, sizeof(fspath)) != 0) {
    close_pending_data(s);
    control_reply(s, "550 Failed to open file.\r\n");
    return;
  }
  struct stat st;
  if (stat(fspath, &st) != 0 || !S_ISREG(st.st_mode)) {
    close_pending_data(s);
    control_reply(s, "550 Failed to open file.\r\n");
    return;
  }
  int fd = open(fspath, O_RDONLY);
  if (fd < 0) {
    close_pending_data(s);
    control_reply(s, "550 Failed to open file.\r\n");
    return;
  }
  char *addr = NULL;
  if (st.st_size > 0) {
    addr = (char *)mmap(NULL, (size_t)st.st_size, PROT_READ, MAP_PRIVATE, fd, 0);
    if (addr == MAP_FAILED) {
      close(fd);
      close_pending_data(s);
      control_reply(s, "451 Local error.\r\n");
      return;
    }
  }
  close(fd);

  s->file_data = addr;
  s->file_size = (size_t)st.st_size;
  s->file_offset = 0;
  s->transfer_type = TRANSFER_RETR;
  snprintf(s->reply_after_transfer, sizeof(s->reply_after_transfer), "226 Transfer complete.\r\n");
  control_reply(s, "150 Opening BINARY mode data connection for %s (%lld bytes).\r\n", arg,
                (long long)st.st_size);
  start_transfer_if_ready(s);
}

static void handle_command(ftp_conn_t *s, char *line) {
  char *arg = strchr(line, ' ');
  if (arg) {
    *arg++ = '\0';
    while (*arg == ' ') arg++;
  } else {
    arg = "";
  }

  /* 不要求登录的命令 */
  if (strcasecmp(line, "USER") == 0) {
    s->login_state = 1;
    control_reply(s, "331 Please specify the password.\r\n");
    return;
  }
  if (strcasecmp(line, "PASS") == 0) {
    s->login_state = 2;
    control_reply(s, "230 Login successful.\r\n");
    return;
  }
  if (strcasecmp(line, "QUIT") == 0) {
    s->close_after_flush = 1;
    control_reply(s, "221 Goodbye.\r\n");
    return;
  }
  if (strcasecmp(line, "SYST") == 0) {
    control_reply(s, "215 UNIX Type: L8\r\n");
    return;
  }
  if (strcasecmp(line, "FEAT") == 0) {
    control_reply(s, "211-Features:\r\n PASV\r\n UTF8\r\n211 End\r\n");
    return;
  }
  if (strcasecmp(line, "NOOP") == 0) {
    control_reply(s, "200 NOOP ok.\r\n");
    return;
  }

  if (s->login_state != 2) {
    control_reply(s, "530 Please login with USER and PASS.\r\n");
    return;
  }

  if (strcasecmp(line, "TYPE") == 0) {
    control_reply(s, "200 Switching to %s mode.\r\n", (arg[0] == 'I' || arg[0] == 'i') ? "Binary" : "ASCII");
  } else if (strcasecmp(line, "PWD") == 0 || strcasecmp(line, "XPWD") == 0) {
    control_reply(s, "257 \"%s\" is the current directory.\r\n", s->cwd);
  } else if (strcasecmp(line, "CWD") == 0 || strcasecmp(line, "XCWD") == 0) {
    char vpath[512], fspath[768];
    struct stat st;
    if (path_normalize(s->cwd, arg[0] ? arg : "/", vpath, sizeof(vpath)) != 0 ||
        resolve_fs(vpath, fspath, sizeof(fspath)) != 0 || stat(fspath, &st) != 0 ||
        !S_ISDIR(st.st_mode)) {
      control_reply(s, "550 Failed to change directory.\r\n");
      return;
    }
    snprintf(s->cwd, sizeof(s->cwd), "%s", vpath);
    control_reply(s, "250 Directory successfully changed.\r\n");
  } else if (strcasecmp(line, "PASV") == 0) {
    enter_pasv(s);
  } else if (strcasecmp(line, "LIST") == 0) {
    handle_list(s, arg, 0);
  } else if (strcasecmp(line, "NLST") == 0) {
    handle_list(s, arg, 1);
  } else if (strcasecmp(line, "RETR") == 0) {
    handle_retr(s, arg);
  } else {
    control_reply(s, "502 Command not implemented.\r\n");
  }
}

/* ------------------ 回调函数 ------------------ */
static void control_read_callback(ftp_conn_t *s) {
  s->last_active = time(NULL);
  if (s->in_len >= CONTROL_BUF) {
    session_free(s);
    return;
  }

  ssize_t n;
  do {
    n = recv(s->fd, s->in_buf + s->in_len, (size_t)(CONTROL_BUF - s->in_len), 0);
  } while (n < 0 && errno == EINTR);
  if (n == 0) {
    session_free(s);
    return;
  }
  if (n < 0) {
    if (errno == EAGAIN || errno == EWOULDBLOCK) return;
    session_free(s);
    return;
  }
  s->in_len += (int)n;

  /* 按行取命令（FTP 命令以 \r\n 结尾） */
  while (!s->close_after_flush) {
    char *nl = (char *)memchr(s->in_buf, '\n', (size_t)s->in_len);
    if (!nl) break;
    int line_len = (int)(nl - s->in_buf);
    char line[512];
    int copy = line_len < (int)sizeof(line) - 1 ? line_len : (int)sizeof(line) - 1;
    memcpy(line, s->in_buf, (size_t)copy);
    line[copy] = '\0';
    if (copy > 0 && line[copy - 1] == '\r') line[copy - 1] = '\0';
    int consume = line_len + 1;
    memmove(s->in_buf, s->in_buf + consume, (size_t)(s->in_len - consume));
    s->in_len -= consume;

    handle_command(s, line);
  }

  if (control_flush(s) < 0) session_free(s);
}

static void control_write_callback(ftp_conn_t *s) {
  s->last_active = time(NULL);
  if (control_flush(s) < 0) session_free(s);
}

static void accept_callback(int fd, ftp_conn_t *listen_conn) {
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

    ftp_conn_t *s = (ftp_conn_t *)calloc(1, sizeof(ftp_conn_t));
    if (!s) {
      close(client_fd);
      continue;
    }
    s->fd = client_fd;
    s->kind = FTP_KIND_CONTROL;
    s->last_active = time(NULL);
    snprintf(s->cwd, sizeof(s->cwd), "/");
    conn_list_add(s);
    if (epoll_add(client_fd, EPOLLIN, s) == -1) {
      perror("epoll_add");
      session_free(s);
      continue;
    }
    printf("[ftp] control connection fd=%d from %s:%d\n", client_fd, inet_ntoa(client_addr.sin_addr),
           ntohs(client_addr.sin_port));
    control_reply(s, "220 Mini FTP server ready.\r\n");
    if (control_flush(s) < 0) session_free(s);
  }
}

static void close_idle_sessions(void) {
  time_t now = time(NULL);
  ftp_conn_t *s = g_session_head;
  while (s) {
    ftp_conn_t *next = s->next;
    if (now - s->last_active > IDLE_TIMEOUT) {
      printf("[ftp] close idle control connection fd=%d\n", s->fd);
      session_free(s);
    }
    s = next;
  }
}

/* ------------------ Main ------------------ */
int main(void) {
  signal(SIGPIPE, SIG_IGN);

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
  addr.sin_port = htons(FTP_PORT);
  if (bind(server_fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
    perror("bind");
    return 1;
  }
  if (listen(server_fd, SOMAXCONN) < 0) {
    perror("listen");
    return 1;
  }

  ftp_conn_t *listen_conn = (ftp_conn_t *)calloc(1, sizeof(ftp_conn_t));
  if (!listen_conn) {
    perror("calloc");
    return 1;
  }
  listen_conn->fd = server_fd;
  listen_conn->kind = FTP_KIND_CONTROL;
  listen_conn->session = listen_conn; /* 标记为监听对象，释放时跳过 */
  if (epoll_add(server_fd, EPOLLIN, listen_conn) == -1) {
    perror("epoll_add");
    return 1;
  }

  printf("Mini FTP server (Single Reactor, PASV) running on port %d\n", FTP_PORT);
  printf("Root: %s\n", FTP_ROOT);

  struct epoll_event events[MAX_EVENTS];
  while (1) {
    int n = epoll_wait(g_epoll_fd, events, MAX_EVENTS, 1000);
    if (n < 0) {
      if (errno == EINTR) continue;
      perror("epoll_wait");
      break;
    }
    for (int i = 0; i < n; i++) {
      ftp_conn_t *c = (ftp_conn_t *)events[i].data.ptr;
      uint32_t ev = events[i].events;

      if (c == c->session) { /* 监听连接 */
        if (ev & EPOLLIN) accept_callback(c->fd, c);
        continue;
      }

      if (c->kind == FTP_KIND_CONTROL) {
        if (ev & EPOLLIN) {
          control_read_callback(c);
        } else if (ev & EPOLLOUT) {
          control_write_callback(c);
        } else if (ev & (EPOLLERR | EPOLLHUP)) {
          session_free(c);
        }
      } else if (c->kind == FTP_KIND_PASV) {
        if (ev & EPOLLIN) {
          pasv_accept_callback(c);
        } else if (ev & (EPOLLERR | EPOLLHUP)) {
          ftp_conn_t *s = c->session;
          if (s && s->pasv_conn == c) s->pasv_conn = NULL;
          epoll_conn_close(c);
        }
      } else { /* FTP_KIND_DATA */
        if (ev & EPOLLOUT) {
          data_write_callback(c);
        } else if (ev & EPOLLIN) {
          data_read_callback(c);
        } else if (ev & (EPOLLERR | EPOLLHUP)) {
          ftp_conn_t *s = c->session;
          if (s) {
            finish_transfer(s, 0);
            if (control_flush(s) < 0) session_free(s);
          }
        }
      }
    }
    close_idle_sessions();
  }

  close(server_fd);
  close(g_epoll_fd);
  return 0;
}
```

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

ALL TESTS PASSED
```

其中「len126」「two frames in one packet」「frame split across packets」「handshake with early frame」分别验证 16 位扩展长度、帧粘包、帧半包、握手与第一帧同包这四个边界。

### FTP（`test_ftp.py`，30 项）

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
PASS  RETR /hello.txt content
PASS  LIST without PASV -> 425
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

ALL TESTS PASSED
```

最后 5 项直接用 Python 标准库 `ftplib` 当客户端：`login`、`pwd`、`nlst`、`LIST`、`RETR`、`cwd` 全部能正常工作，说明我们实现的子集和真实客户端兼容。写的时候还踩了两个坑，都是被 `ftplib` 测出来的：`nlst()` 用的是 `NLST` 命令（一开始没实现，回了 502）；`RETR` 失败时如果不关数据连接，`ftplib` 会卡在读取数据上（所以所有失败分支都加了 `close_pending_data`）。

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

代码地址：<https://github.com/foolwei-code/netWorking-Tutorial/tree/main/netWorking-Programming>
