+++
date = '2026-12-15T21:17:00+08:00'
draft = false
title = 'HTTP 服务器（三）：状态机解析与缓冲区的三个游标'
summary = 'TCP 是字节流，一次 recv 可能只有半个请求，也可能粘着两个请求。HTTP 解析因此必须是一个「在缓冲区上逐步推进」的状态机：parse_line 负责切出一行，process_read 按 check_state 分发，read_idx / checked_idx / start_line 三个游标记录读到哪、解析到哪、当前行从哪开始。解析成功时记下的 request_len，是长连接和流水线能正确工作的关键'
weight = 10
+++

本文分析的 `parse_line` / `process_read` / `parse_request_line` 等函数都在 [`HTTP-Server/http_server.c`](https://github.com/foolwei-code/netWorking-Tutorial/blob/main/netWorking-Programming/HTTP-Server/http_server.c) 里，完整代码见仓库。

## 一次 recv 不等于一个请求

回显服务器可以假设「读到什么就发什么」，HTTP 不行。TCP 只提供字节流，它不保留发送方的 `write` 边界，所以服务端一次 `recv` 读到的内容完全不可控：

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215212022525.png)

- **半包**：请求只到了前一半（比如只收到 `GET /hello.txt HT`），剩下的要等下一次 `EPOLLIN`。
- **粘包**：客户端流水线连发两个请求，一次 `recv` 把两个都读进来了。
- **跨包切在任意位置**：连 `\r\n` 这两个字节都可能被拆到两次 `recv` 里（第一个包以 `\r` 结尾，第二个包以 `\n` 开头）。

所以解析器不能写成「读一次、按行 split、处理」，只能写成**状态机**：把数据累积在 `read_buf` 里，每次有新数据就从头把状态往前推；推不动了（数据不够）就返回 `NO_REQUEST`，等下一次 `EPOLLIN` 再推。

## 三个游标：read_idx、checked_idx、start_line

`http_conn_t` 的读缓冲区有三个下标：

| 游标 | 含义 | 谁在动它 |
| --- | --- | --- |
| `read_idx` | `read_buf` 中已有数据的末尾（有效字节数） | `read_callback` 里 `recv` 之后加上读到的字节数 |
| `checked_idx` | 解析器当前扫描到的位置 | `parse_line` 逐字节前移；解析完一行后等于下一行的起点 |
| `start_line` | 当前这一行在缓冲区里的起点 | 每取出一行后，设为新的 `checked_idx` |

`recv` 永远往 `read_buf + read_idx` 追加，解析器永远从 `checked_idx` 往后看，互不干扰。这就是「半包」能自然处理的原因：下一次 `EPOLLIN` 只是让 `read_idx` 变大，`checked_idx` 停在原地，接着扫就行。

### parse_line：从字节流里切出一行

```c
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
```

三个返回值：

- `LINE_OK`：成功切出一行。注意它把 `\r` 和 `\n` **原地替换成两个 `'\0'`**，并且 `checked_idx` 往后跳过这两个字节。这样这一行就成了一个 C 字符串，调用方直接当 `char *` 用，不需要拷贝，也不需要手动补结束符。
- `LINE_OPEN`：还没遇到行尾，数据不够，回去等下一次 `EPOLLIN`。**注意 `checked_idx` 停在当前位置没动**，下次进来从断点继续扫，不会重复扫描。
- `LINE_BAD`：遇到了单独的 `\r` 或单独的 `\n`（前一字节不是 `\r`）。HTTP 规定行尾必须是 CRLF，这种情况直接 `400`。

有个细节容易写错：`\n` 分支里判断「前一字节是不是 `\r`」要写 `conn->checked_idx > 0`，保证位于缓冲区第一个字节的 `\n` 不会去读 `read_buf[-1]`；写成 `> 1` 会漏判 `checked_idx == 1` 的情况，边界行为变得不可预测。

还有一个容易忽略的点：**切出来的行和缓冲区是共享内存的**。`text = &conn->read_buf[conn->start_line]` 不是拷贝，解析函数里的 `*p++ = '\0'` 会直接改写 `read_buf`。所以 `parse_line` 必须保证「已经解析过的字节不会再被需要」——这就是为什么 `start_line` 每行都要前移。

## 主状态机：这一行是什么

`process_read` 是驱动层：反复调 `parse_line` 取行，再按 `check_state` 分发给对应的解析函数：

```c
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
```

![](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261215212033112.png)

两层状态机的分工：

- **行状态机（`parse_line`）**：只关心「哪里是一行的结束」，产出 `LINE_OK / LINE_OPEN / LINE_BAD`。
- **主状态机（`process_read` + `check_state`）**：关心「这一行的语义」，产出 `HTTP_CODE`。

主状态机只有三个状态：`CHECK_STATE_REQUESTLINE` → `CHECK_STATE_HEADER` → `CHECK_STATE_CONTENT`。前两个按行推进（每取一行，`parse_request_line` 或 `parse_headers` 返回 `NO_REQUEST`，循环继续取下一行）；到了 `CHECK_STATE_CONTENT` **不再走 `parse_line`**，直接按 `Content-Length` 数字节——因为请求体可能是二进制，里面出现 `\r\n` 或单独的 `\n` 都是正常数据，不能当行尾。

这里还有个循环设计的细节：**每取一行，`start_line` 立刻更新为新的 `checked_idx`**。这样即使 `parse_headers` 返回 `NO_REQUEST` 继续取下一行，下一行的起点也是对的；而如果 `parse_headers` 返回了 `FULL_REQUEST`，`checked_idx` 正好停在空行之后、请求体开始的位置，`body_offset` 就能直接用。

## 请求行：METHOD SP URL SP VERSION

```c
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
```

按顺序看几个要点：

1. **三段切分**：用「找空格 → 写 `\0` → 跳过空白」的循环，每段原地变成独立字符串。版本号后面还有空格（比如 `HTTP/1.1 extra`）判 `400`，防止请求行有垃圾尾巴。
2. **方法白名单**：不是 GET/HEAD/POST 就返回 `METHOD_NOT_ALLOWED`（405），而不是笼统的 400。
3. **版本判断**：只认 `HTTP/1.0` 和 `HTTP/1.1`，其他返回 `VERSION_NOT_SUPPORTED`（505）。**版本在这里就决定了 `keep_alive` 的默认值**——1.1 默认 1，1.0 默认 0。
4. **绝对 URI**：`GET http://example.com/a HTTP/1.1` 是代理风格的请求行，取 `http://` 之后的第一个 `/` 作为路径起点；没有 `/` 就当 `/`。
5. **路径必须以 `/` 开头**：不是就 `400`。
6. **查询串和百分号解码**：先切掉 `?` 之后的内容（`/a?x=1` → `/a`），再解码 `%XX`。顺序不能反：先解码的话，`%3F` 会被解码成 `?`，然后被当成查询串切掉——语义就错了。解码放在这里，`..` 检查放在 `do_request`，两者都完成后才拼文件路径。

## 请求头：逐行解析，空行结束

```c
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
```

- **空行是头部结束的标志**。`parse_line` 已经把空行的 `\r\n` 替换成了 `\0`，所以 `text[0] == '\0'` 就是空行。
- **HTTP/1.1 必须有 `Host`**：没见到 `Host:` 就 `400`。
- **`Content-Length` 严格校验**：用 `strtol` 而不是 `atoi`。`atoi("abc")` 返回 0，`atoi("12abc")` 返回 12，都会把非法请求当合法处理；`strtol` 能拿到 `end` 指针，`end == value` 说明不是数字，`*end != '\0'` 说明后面还有垃圾，全部判 `400`。另外 `len > 100000000L` 防溢出（`int` 存不下更大的值）。
- **`Transfer-Encoding` 直接回 501**：chunked 请求体的长度是运行时才知道的（每块带一个十六进制长度前缀），我们的 FSM 只按 `Content-Length` 切，不支持就明说，而不是错误地解析。
- **头部顺序无关、字段名大小写不敏感**：用 `strncasecmp` 比较前缀，所以 `connection:`、`CONTENT-LENGTH:` 都能认；`Connection` 的值用前缀匹配，`Connection: keep-alive, Upgrade` 这种列表值也能识别。

空行之后分两种：

- `content_length > 0`：记下 `body_offset = checked_idx`（此时 `checked_idx` 正好在空行之后），状态切到 `CHECK_STATE_CONTENT`，返回 `NO_REQUEST` 让 `process_read` 下一次循环去调 `parse_content`。同时检查 `MAX_BODY_SIZE`（4KB），超了直接 `413`。
- 没有正文：`request_len = checked_idx`，返回 `FULL_REQUEST`。**`request_len` 就是「这个请求一共占了多少字节」**，头部偏移就是空行之后的位置。

## 请求体：只数长度，不按行

```c
/* 请求体：只要凑够 Content-Length 字节就算完整 */
static HTTP_CODE parse_content(http_conn_t *conn) {
  if (conn->read_idx - conn->body_offset >= conn->content_length) {
    conn->request_len = conn->body_offset + conn->content_length;
    return FULL_REQUEST;
  }
  return NO_REQUEST;
}
```

两行代码，但有两个关键点：

- **不调用 `parse_line`**：请求体是二进制，可能有 `\r\n`、单独的 `\n`、`\0`，按行读必然出错。所以 `process_read` 在 `CHECK_STATE_CONTENT` 状态直接走 `parse_content`，绕过行状态机。
- **`request_len = body_offset + content_length`**：长连接下，缓冲区里可能还粘着下一个请求，响应发完后要按 `request_len` 把剩余字节保留下来。

`body_offset` 之所以单独记，是因为进入 `CHECK_STATE_CONTENT` 时 `checked_idx` 停在空行之后，但后面 `parse_line` 可能因为缓冲区里粘着下一个请求而继续移动；把请求体起点固定下来，`parse_content` 才能只用 `read_idx - body_offset` 数长度，不会被后面的字节干扰。

## HTTP_CODE 与响应的映射

FSM 的返回值 `HTTP_CODE` 一共有 13 个，每个对应一种响应或一个「继续等」：

| HTTP_CODE | 含义 | 后续动作 |
| --- | --- | --- |
| `NO_REQUEST` | 数据不完整 | 什么都不做，回 `EPOLLIN` 等下一次可读 |
| `FULL_REQUEST` | 请求完整 | 交给 `do_request` 定位资源 |
| `FILE_REQUEST` | 静态文件已 mmap | `process_write` 组装 200 + 两块 iovec |
| `ECHO_REQUEST` | `POST /echo` | `process_write` 组装 200 + 指向 `read_buf` 的请求体 |
| `BAD_REQUEST` | 语法错误 | 400，回完关连接 |
| `FORBIDDEN_REQUEST` | 拒绝访问 | 403 |
| `NO_RESOURCE` | 文件不存在 | 404 |
| `METHOD_NOT_ALLOWED` | 方法不支持 | 405 |
| `PAYLOAD_TOO_LARGE` | 正文超过 4KB | 413，回完关连接 |
| `HEADER_TOO_LARGE` | 头部塞满缓冲区 | 431，回完关连接 |
| `INTERNAL_ERROR` | open/mmap 失败 | 500，回完关连接 |
| `NOT_IMPLEMENTED` | chunked 等 | 501，回完关连接 |
| `VERSION_NOT_SUPPORTED` | 非 1.0/1.1 | 505，回完关连接 |

`process_request` 把「继续等」和「出错要关连接」两件事处理掉：

```c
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
```

两条规则：

1. **`NO_REQUEST` 但缓冲区满了 → 431**。解析器一直说「不够」，可 `read_buf`（8KB）已经塞满，只可能是头部太大（或者客户端在发一个超长的行）。不能继续等（再读也没地方放），回 `431` 并关连接。
2. **哪些错误必须关连接**。`400` 说明请求行/头部的边界已经不可信（比如一行写坏了，后面的字节到底属于谁说不清），`431`/`413` 说明我们没把客户端发来的字节读完，`501` 说明请求体格式我们不认识，`505`/`500` 也一律关。**这些错误响应带 `Connection: close`，发完就释放连接**。而 `403`/`404`/`405` 的请求边界是清晰的（请求已完整解析），可以保持长连接继续服务。

## 缓冲区满了怎么办

`read_callback` 在 `recv` 之前先检查：

```c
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
```

- `recv` 最多读到缓冲区末尾，`read_idx` 不会越界。
- `EINTR` 用 `do/while` 重试；`EAGAIN` 直接返回（非阻塞 socket 的正常情况）；`n == 0` 是对端关闭，释放连接。
- 如果 `read_idx` 已经满了（上一次 `recv` 把缓冲区填满但请求还不完整），不再 `recv`，直接让 `process_request` 去判定 431。否则 `recv(fd, buf + 8192, 0)` 会返回 0，被误判成对端关闭。

## 长连接重置与流水线

响应发完后 `finish_response` 负责收尾，这里藏着整个解析器最容易写错的地方：

```c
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
```

逐条解释：

1. **`request_len` 是唯一知道「该丢多少字节」的依据**。头部长度不固定，正文长度由 `Content-Length` 决定，只有解析器自己知道边界在哪。没有 `request_len`，长连接根本没法区分「下一个请求」和「上一个请求的残余」。
2. **`memmove` 而不是 `memcpy`**：源和目标是同一块缓冲区的重叠区域，必须用 `memmove`。把 `read_buf[request_len .. read_idx)` 挪到开头，然后 `read_idx = leftover`、`checked_idx = start_line = 0`。
3. **所有解析字段全部清零**：`content_length`、`has_host`、`body_offset`、`request_len`、`method/url/version` 指针、`http_minor`，以及 `keep_alive = 1`（新请求会重新按版本决定默认值）。漏清一个，下一个请求就会继承上一个请求的状态——比如上一个请求有 `Content-Length: 10`，下一个 GET 就会被误以为有 10 字节正文。
4. **`iv` 和写状态清空**，并把 `epoll` 改回 `EPOLLIN`。
5. **如果还有剩余字节，立刻递归调用 `process_request`**。因为那可能就是一个完整的请求，不需要等下一次 `EPOLLIN`（数据已经在了，等也等不来新的可读事件——内核缓冲区已经空了）。递归深度最多等于一次 `recv` 里粘着的请求个数，可控。

这一段的顺序也重要：先按 `request_len` 处理 leftover 并 `memmove`，再清零游标，最后才 `epoll_mod` 并递归解析。如果先把 `read_idx` 置 0，粘在缓冲区里的下一个请求就丢了。

## 用测试把边界钉死

状态机的正确性靠正常请求测不出来，必须专门构造「半个包」「粘包」「坏字节」：

| 测试用例 | 构造方式 | 验证点 |
| --- | --- | --- |
| 拆包 | 把 `GET /hello.txt HTTP/1.1\r\nHost: x\r\n\r\n` 分两次 `send`，中间 `sleep` | 第一次 `LINE_OPEN` 不推进，第二次拼接后解析成功 |
| CRLF 跨包 | 第一包以 `\r` 结尾，第二包以 `\n` 开头 | `parse_line` 的 `checked_idx + 1 == read_idx` 分支 |
| 流水线 | 一次 `send` 两个完整请求 | `request_len` + `memmove` + 递归解析，收到两个响应且顺序正确 |
| 超大头部 | 把 8KB 读缓冲填满仍没有完整请求头 | 缓冲区满 → 431，且连接被关 |
| 非法 `%` 转义 | `GET /%zz HTTP/1.1` | `url_decode` 返回 -1 → 400 |
| HTTP/1.1 缺 Host | 请求头里不写 `Host:` | 空行处校验失败 → 400 |
| 非法 Content-Length | `Content-Length: abc` | `strtol` 校验失败 → 400 |
| chunked | `Transfer-Encoding: chunked` | 501，连接关闭 |
| 正文超限 | `Content-Length: 5000` | 413，连接关闭 |
| 二进制文件 | `GET /big.bin`（1MB） | `mmap` + `writev` 完整返回，逐字节一致 |
| 长连接连续 4 个请求 | 同一条连接依次发 4 个不同请求 | 状态重置正确、无串味 |
| 30 并发 × 11 请求 | 30 个线程各自长连接循环 | 单线程 Reactor 不串连接、无泄漏 |

跑出来全部 `PASS`（完整的 37 项输出见上一篇末尾）。

## 小结

- **解析器 = 缓冲区 + 三个游标 + 两层状态机**。`read_idx` 管「读到哪」，`checked_idx` 管「解析到哪」，`start_line` 管「当前行从哪开始」。
- **`parse_line` 只找行尾**（`LINE_OK / LINE_OPEN / LINE_BAD`），**`process_read` 只管语义**（`check_state` 分发），职责分开后每个函数都很短。
- **请求体不走行状态机**，按 `Content-Length` 数够字节就行；`request_len` 记录整个请求占用的字节数，是长连接和流水线的基石。
- **错误码要精确**：400/403/404/405/413/431/500/501/505 各有触发条件；**报文边界不可信的错误必须 `Connection: close`**，边界清晰的 404/405 可以继续复用连接。
- 状态机的 bug 往往只在边界输入下出现：拆包、粘包、CRLF 跨包、满缓冲、非法字符，这些用例必须写进测试。

下一篇跳出 HTTP：同一个 Reactor 骨架，怎么接上 WebSocket 和 FTP 两种完全不同的协议。

---

代码地址：<https://github.com/foolwei-code/netWorking-Tutorial/tree/main/netWorking-Programming/HTTP-Server>
