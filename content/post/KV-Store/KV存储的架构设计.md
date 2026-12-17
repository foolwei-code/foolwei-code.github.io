+++
date = '2026-12-17T17:40:00+08:00'
draft = false
title = 'KV 存储的架构设计：Reactor、协程与三层解耦'
summary = '从图床短链的需求出发，搭一个 KV 存储的三层骨架：网络层（Reactor / 协程可插拔）、协议解析层（空格分隔文本协议）、存储引擎层（1024 槽位数组），三层只靠一个 connection_item 结构对话'
weight = 2
+++

## 引子：图床的短链接，背后就是一个 KV

你在图床里上传一张图片，系统给你一个短链接 `https://img.example.com/8c366740.png`。访问这个短链时，服务端要做的事只有一件：**拿 `8c366740` 当 key，查回真正的图片地址**。

这就是一个 KV 存储：`set 8c366740 https://.../8c366740.png`，访问时 `get 8c366740`。Redis 是这类系统的代表，但它的核心骨架并不神秘——**网络层收字节、协议层拆指令、存储引擎存键值**。

这篇从零搭一个能跑的 `kvstore` 独立进程，重点在**架构**：

- 网络层怎么用之前写过的单线程单 Reactor 接住连接；
- 协议层怎么把 `set key value` 拆成 token 并分派到具体命令；
- 存储引擎先用最简单的定长数组；
- **最关键的一点**：网络层做成可插拔的，epoll Reactor 和协程两套实现，业务代码一行不改。

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261217174113773.png" alt="" width="820" data-align="center" />

一句话主线：**三层之间只通过 `connection_item` 这个结构对话，换掉网络框架，协议层和存储引擎完全不用动。**

---

## 一、先看全貌：三层各管什么

在写第一行代码之前，先把职责边界划清楚。划分原则只有一条：**每一层只知道自己下一层的事**。

| 层 | 文件 | 该做的事 | 不该做的事 |
|---|---|---|---|
| 网络层 | `epoll_entry.c` / `coroutine_entry.c` | 监听端口、accept、收发字节、事件循环 | 不解析 `set/get`，不碰 key/value |
| 协议解析层 | `kvstore.c` | 切 token、匹配命令、校验参数、组装响应字符串 | 不关心 fd 是 epoll 还是协程 |
| 存储引擎层 | `kvstore_array.c` | key/value 的内存管理与增删改查 | 不关心响应是 `SUCCESS` 还是 `OK` |

三层之间传递的东西，就是一个 `connection_item`：

```c
typedef struct connection_item {
    int fd;
    char rbuffer[BUFFER_LENGTH]; /* 网络层读进来的请求 */
    int rlen;                    /* rbuffer 中有效字节数 */
    char wbuffer[BUFFER_LENGTH]; /* 协议层写好的响应 */
    int wlen;                    /* wbuffer 中待发送字节数 */
    int woffset;                 /* 已经写出去多少字节（处理部分写） */
} connection_item;
```

这个结构看着朴素，但字段各有分工：

- `rbuffer` / `rlen` 是网络层给协议层的**输入**；
- `wbuffer` / `wlen` 是协议层给网络层的**输出**；
- `woffset` 是网络层自己用的游标，处理 `write` 只写出去一部分的情况。

业务入口只有一个函数：

```c
int kvstore_request(connection_item *item);
```

网络层收到数据后填 `rbuffer/rlen`，调一次 `kvstore_request`，再把 `wbuffer` 里的 `wlen` 字节发回去。至于这中间发生了什么，网络层不需要知道。

**所以三层的耦合点被压缩成了一个结构体加一个函数。** 这也是后面能一键切换网络框架的根本原因。

---

## 二、网络层：先用 Reactor 把连接跑起来

### 2.1 复用之前写过的单线程单 Reactor

服务器上的 `netWorking-Tutorial/netWorking-Programming/Reactor/single_thread-single_reactor.c` 已经是一个能扛住压测的 Reactor 骨架：一个线程、一个 epoll，每个连接对应一个 `connection_t`，带 `read_cb / write_cb / accept_cb` 三个回调。我们把它直接接进 kvstore，只改一件事——**把 `read_callback` 里的回显换成 `kvstore_request`**：

```c
static void read_callback(int fd, connection_t *conn) {
    if (conn->is_listening) {
        conn->accept_cb(fd, conn);
        return;
    }

    /* 留一个字节给结尾的 '\0' */
    ssize_t n = read(fd, conn->item.rbuffer, BUFFER_LENGTH - 1);
    if (n < 0) {
        if (errno == EAGAIN || errno == EWOULDBLOCK) return;
        if (errno == EINTR) return;
        perror("read");
        connection_free(conn);
        return;
    }
    if (n == 0) {
        connection_free(conn);
        return;
    }

    conn->item.rlen = (int)n;
    conn->item.woffset = 0;
    if (kvstore_request(&conn->item) < 0 || conn->item.wlen <= 0) {
        return; /* 没有响应可发，继续等下一次请求 */
    }
    /* 把关注事件从 EPOLLIN 切到 EPOLLOUT，由 write_callback 负责发完 */
    if (epoll_mod(fd, EPOLLOUT, conn) == -1) {
        perror("epoll_mod");
        connection_free(conn);
    }
}
```

写回调沿用教程里的"续写"逻辑：

```c
static void write_callback(int fd, connection_t *conn) {
    /* write 可能只写出去一部分，从 woffset 继续 */
    ssize_t n = write(fd, conn->item.wbuffer + conn->item.woffset,
                      (size_t)(conn->item.wlen - conn->item.woffset));
    if (n < 0) {
        if (errno == EAGAIN || errno == EWOULDBLOCK) return;
        if (errno == EINTR) return;
        perror("write");
        connection_free(conn);
        return;
    }
    conn->item.woffset += (int)n;
    if (conn->item.woffset < conn->item.wlen) {
        return; /* 还没写完，继续等 EPOLLOUT */
    }

    conn->item.wlen = 0;
    conn->item.woffset = 0;
    if (epoll_mod(fd, EPOLLIN, conn) == -1) { /* 写完了，切回只关心可读 */
        perror("epoll_mod");
        connection_free(conn);
    }
}
```

一条命令在 Reactor 里的完整生命周期就是六个动作：

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261217174117385.png" alt="" width="620" data-align="center" />

### 2.2 三个容易写错的细节

**第一，监听 fd 必须非阻塞，accept 要循环到 EAGAIN。**

如果监听 fd 是阻塞的，`accept` 在队列空时会卡住整个事件循环；就算设了非阻塞，一次事件只 `accept` 一个连接也是浪费——内核会把同一时刻到达的多个连接合并成一次可读事件。所以：

```c
while (1) {
    int client_fd = accept(fd, (struct sockaddr *)&client_addr, &client_len);
    if (client_fd == -1) {
        if (errno == EAGAIN || errno == EWOULDBLOCK) break;
        if (errno == EINTR) continue;
        break;
    }
    set_nonblocking(client_fd);
    /* 为新连接建 connection_t 并 epoll_add(EPOLLIN) */
}
```

**第二，部分写不是罕见情况。**

`write` 返回的值可能小于你要写的字节数，内核发送缓冲区满了就会这样。如果直接丢掉剩余字节，客户端收到的响应就会被截断。`woffset` 这个字段就是为此存在的：没写完就保持 `EPOLLOUT`，下次事件从 `woffset` 接着写。同样，`wlen` 必须在每次生成响应时设对——**课程笔记里专门提过"需要正确设置 w_buffer 长度，否则会导致数据接收问题"**，指的就是这里：`wlen` 为 0 时 `write_callback` 一个字节也不会发。

**第三，事件分发用 `if / else if`，不要用三个独立 `if`。**

```c
if (ev & EPOLLIN) {
    conn->read_cb(conn->item.fd, conn);
} else if (ev & EPOLLOUT) {
    conn->write_cb(conn->item.fd, conn);
} else if (ev & (EPOLLERR | EPOLLHUP)) {
    connection_free(conn);
}
```

`read_cb` 遇到对端关闭会 `connection_free(conn)`。如果用独立 `if`，同一次事件里后面再访问 `conn->write_cb` 就是访问已释放内存（use-after-free）。`else if` 保证一次事件只走一个分支。

### 2.3 多端口监听

课程笔记里提过监听 2048–2057 一段端口，后面演示又用了 9095 / 9096。实现起来很简单：`main` 接受若干端口参数，每个端口建一个监听 socket，全部注册进同一个 epoll，`connection_t` 上打个 `is_listening` 标记，事件来了统一走 `accept_cb`。

```bash
./build/kvstore              # 默认 9096
./build/kvstore 9095 9096    # 同时监听两个端口
```

为什么值得支持多端口：一是方便做灰度或按端口区分实例，二是单进程多 listener 在端口迁移时不用停服务。代价是 `epoll_wait` 的事件数组要开得够大，这里 `MAX_EVENTS` 取 64，连接数上来之后要相应调大。

### 2.4 性能数字要带条件

课程笔记里给过一个数字：之前的 Reactor 版本 QPS 约 11–12 万/秒。这个数字要带着条件看。

我们这套代码在服务器上实测（单连接、同步请求-响应、每次 `get` 等一个响应、20 万次）：

```
ops=200000 elapsed=10.303s qps=19412     # epoll Reactor 版
ops=200000 elapsed=10.499s qps=19050     # 协程版
```

只有 1.9 万，差了一个数量级，原因不在 epoll 本身，而在**测试方式**：这里是"发一条、等一条"的同步往返，每个请求都要等一次完整的用户态→内核→对端→内核→用户态；而课程里的 12 万 QPS 用的是流水线客户端（一次发一批再收一批），且机器、内核、是否开启日志都不同。**引用性能数字必须说明测试条件，否则就是耍流氓。**

---

## 三、协议层：空格分隔的文本协议

### 3.1 先把协议钉死

协议长这样，一条请求一行，空格分隔：

```
set teacher.key king      -> SUCCESS
get teacher.key           -> king
mod teacher.key diary     -> SUCCESS
del teacher.key           -> SUCCESS
get teacher.key           -> NO EXIST
```

响应格式固定为四种之一，全部大写、以 `\n` 结尾：

| 请求 | 成功 | 键不存在 | 参数或内部错误 |
|---|---|---|---|
| `set key value` | `SUCCESS` | — | `FAILED` |
| `get key` | `value` 本身 | `NO EXIST` | `ERROR` |
| `del key` | `SUCCESS` | `NO EXIST` | `ERROR` |
| `mod key value` | `SUCCESS` | `NO EXIST` | `ERROR` |

为什么用文本协议而不是二进制：**能直接用 `telnet` 或网络助手调试**，跨语言客户端好写，课程阶段足够直观。代价是解析有成本、没有长度前缀（TCP 粘包问题，见边界一节）。

这里先纠正课程笔记里的几处不一致，工程上必须先定契约：

| 笔记里的写法 | 问题 | 本文统一为 |
|---|---|---|
| `delete` / `del` | 第一讲叫 delete，第二讲叫 del | 规范命令 `del`，`delete` 做别名 |
| `modified` / `mod` / `modify` | 三种写法混用 | 规范命令 `mod`，`modify`/`modified` 做别名 |
| `SUCCESS` / `SUCESS` / `success` | 拼写错误、大小写混用 | 一律 `SUCCESS` |
| `NO EXIST` / `no exist` | 大小写不一致 | 一律 `NO EXIST` |

笔记自己也强调了"返回值大小写必须统一、语义不可变更、跨版本保持兼容"，但示例代码里恰好没做到——这就是典型的"讲的是一套，写的是另一套"，定协议时要逐条对齐。

命令分派不用 `if-else` 链，用枚举加表：

```c
enum kvs_cmd {
    KVS_CMD_SET = 0,
    KVS_CMD_GET,
    KVS_CMD_DEL,
    KVS_CMD_MOD,
    KVS_CMD_COUNT
};

typedef struct kvs_cmd_desc {
    const char *name;
    int argc; /* 含命令本身：set key value 是 3 个 token */
} kvs_cmd_desc_t;

static const kvs_cmd_desc_t kvs_cmd_table[KVS_CMD_COUNT] = {
    [KVS_CMD_SET] = {"set", 3},
    [KVS_CMD_GET] = {"get", 2},
    [KVS_CMD_DEL] = {"del", 2},
    [KVS_CMD_MOD] = {"mod", 3},
};

/* 兼容别名：课程第一讲里出现过 delete / modified / modify 的写法 */
static const kvs_cmd_alias_t kvs_cmd_aliases[] = {
    {"delete", KVS_CMD_DEL},
    {"modify", KVS_CMD_MOD},
    {"modified", KVS_CMD_MOD},
};
```

新增命令只要在枚举、命令表、`switch` 里各加一处，不用改匹配逻辑。`argc` 精确校验是必须的：少了会读 `tokens[2]` 越界，多了说明客户端拼错，静默截断只会让 bug 更隐蔽。

### 3.2 切 token：为什么不用 strtok

笔记里说用 `strtok(buffer, " ")` 切分，并且提醒"该函数不是线程安全的，多线程环境下需要加锁"。这句话对，但只说了一半。`strtok` 有三个坑：

1. **静态状态不可重入**：它把"下次从哪继续"存在静态变量里，两个线程同时切字符串会互相踩，甚至嵌套调用都会乱；
2. **会原地改写输入串**：分隔符被替换成 `\0`，如果你想保留原始请求做日志，就没了；
3. **跳过连续分隔符**：`set  a  b` 和 `set a b` 切出来一样，有时是优点，但你想严格校验格式时就难受。

手写一个版本，只有二十行：

```c
int kvstore_split_token(char *message, char *tokens[], int max_tokens) {
    if (message == NULL || tokens == NULL || max_tokens <= 0) {
        return -1;
    }
    int count = 0;
    char *p = message;
    while (*p != '\0') {
        while (*p == ' ' || *p == '\t') p++;
        if (*p == '\0') break;
        if (count >= max_tokens) break;
        tokens[count++] = p;
        while (*p != '\0' && *p != ' ' && *p != '\t') p++;
        if (*p != '\0') *p++ = '\0';
    }
    return count;
}
```

`tokens[i]` 指向的是 `message` 内部的片段，不是新分配的字符串——**所以协议层必须在网络层下一次 `read` 之前用完这些 token**，我们的 `kvstore_request` 是同步处理完的，没问题。

边界也说清楚：这个协议不支持带空格的值。`set key hello world` 会被切成 4 个 token，`argc` 校验不通过返回 `ERROR`。真要做，要么加引号转义，要么换长度前缀协议。

### 3.3 一条请求的解析流水线

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261217174121072.png" alt="" width="940" data-align="center" />

```c
int kvstore_request(connection_item *item) {
    if (item == NULL) return -1;
    item->wlen = 0;

    if (item->rlen <= 0) return -1;
    if (item->rlen >= BUFFER_LENGTH) item->rlen = BUFFER_LENGTH - 1;
    item->rbuffer[item->rlen] = '\0';

    /* 去掉客户端可能带上的 \r\n */
    while (item->rlen > 0 &&
           (item->rbuffer[item->rlen - 1] == '\n' || item->rbuffer[item->rlen - 1] == '\r')) {
        item->rbuffer[--item->rlen] = '\0';
    }

    char *tokens[MAX_TOKENS];
    int count = kvstore_split_token(item->rbuffer, tokens, MAX_TOKENS);
    if (count <= 0) {
        return kvs_reply(item, "ERROR");
    }
    return kvs_handle_command(item, tokens, count);
}
```

响应格式只在 `kvs_reply` 一处生成：

```c
static int kvs_reply(connection_item *item, const char *text) {
    int n = snprintf(item->wbuffer, BUFFER_LENGTH, "%s\n", text);
    if (n < 0 || n >= BUFFER_LENGTH) {
        item->wlen = 0;
        return -1;
    }
    item->wlen = n;
    return 0;
}
```

**为什么强调"统一收口"**：响应字符串一旦散落在各个分支里，迟早出现 `success` 和 `SUCCESS` 并存；统一走 `kvs_reply`，大小写、换行、截断判断都只有一份逻辑。注意 `snprintf` 的返回值：`>= BUFFER_LENGTH` 表示被截断，此时宁可 `wlen = 0` 也不发半截响应。

`set` 的返回值只有 `SUCCESS` / `FAILED` 两种，因为对客户端来说"参数错"和"内存不足"都是没存进去；`get` 不存在返回 `NO EXIST`；`del`/`mod` 三态。这些映射规则下一篇会展开讲。

---

## 四、把网络层做成可插拔的

### 4.1 换框架不改业务

<img title="" src="https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261217174124478.png" alt="" width="820" data-align="center" />

因为业务层只认 `connection_item` 和 `kvstore_request`，换网络层就变成了"再写一个 entry 文件"的事。笔记里用 `NETWORK_EPOLL` / `NETWORK_NTYCO` / `NETWORK_IOURING` 三个宏来选网络模型，思路是一样的。

### 4.2 协程版：用 custom-Coroutine 写同步代码

服务器上 `netWorking-Tutorial/custom-Coroutine` 是一个基于 `ucontext` 的协程库，特点在 README 里写得很清楚：

- 每个协程独立栈，`swapcontext` 切换，不做栈拷贝；
- 调度器三容器：`ready` 链表、`sleep` 最小堆、`wait` 表 + `epoll`；
- **hook 层**通过 `dlsym(RTLD_NEXT)` 拦截 `socket/accept/recv/send/read/write/close`，在协程里写同步代码，遇到 `EAGAIN` 自动 `co_poll` 让出。

有了 hook，协程版的服务端代码比 Reactor 版还短：

```c
/* 每个连接一个协程：循环收请求 -> 交给协议层 -> 把响应全部写回 */
static void client_entry(void *arg) {
    int cfd = (int)(intptr_t)arg;
    connection_item item;
    memset(&item, 0, sizeof(item));
    item.fd = cfd;

    for (;;) {
        ssize_t n = recv(cfd, item.rbuffer, BUFFER_LENGTH - 1, 0);
        if (n <= 0) break;
        item.rlen = (int)n;
        if (kvstore_request(&item) < 0 || item.wlen <= 0) continue;

        int off = 0;
        while (off < item.wlen) {
            ssize_t w = send(cfd, item.wbuffer + off, (size_t)(item.wlen - off), 0);
            if (w <= 0) goto out;
            off += (int)w;
        }
    }
out:
    close(cfd);
}

static void acceptor_entry(void *arg) {
    int lfd = (int)(intptr_t)arg;
    for (;;) {
        int cfd = accept(lfd, NULL, NULL);
        if (cfd < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (!co_create(client_entry, (void *)(intptr_t)cfd)) {
            close(cfd);
        }
    }
}
```

`main` 里在创建 socket **之前**调 `co_hook_init()`，再 `co_schedule_create()`，为每个监听端口 `co_create(acceptor_entry, ...)`，最后 `co_schedule_run()`。

两个注意点：

- `co_hook_init()` 必须在 `socket()` 之前调用，否则拿到的还是系统原始调用；
- 协程函数返回后句柄自动释放，所以 `client_entry` 里的局部变量 `item` 放栈上没问题（默认 64KB 栈，2KB 的 `connection_item` 绰绰有余）。

### 4.3 切换方式：从宏到 CMake

笔记用宏定义 `NETWORK_EPOLL` / `NETWORK_NTYCO` / `NETWORK_IOURING` 选网络模型，还提到"用宏屏蔽代码而不是直接删除"。我们把它落到 CMake 上，切换时**只编译对应的 entry 文件**：

```cmake
set(NETWORK_BACKEND "epoll" CACHE STRING "网络层实现: epoll(Reactor) / coroutine(custom-Coroutine)")
set_property(CACHE NETWORK_BACKEND PROPERTY STRINGS epoll coroutine)
set(NETWORK_TUTORIAL_DIR "/root/study/netWorking-Tutorial" CACHE PATH "netWorking-Tutorial 目录")

if(NETWORK_BACKEND STREQUAL "epoll")
    list(APPEND KVSTORE_SOURCES src/epoll_entry.c)
    add_compile_definitions(NETWORK_EPOLL=1)
elseif(NETWORK_BACKEND STREQUAL "coroutine")
    list(APPEND KVSTORE_SOURCES src/coroutine_entry.c)
    add_compile_definitions(NETWORK_NTYCO=1)
    add_subdirectory("${NETWORK_TUTORIAL_DIR}/custom-Coroutine"
                     "${CMAKE_BINARY_DIR}/custom-Coroutine" EXCLUDE_FROM_ALL)
endif()
```

```bash
cmake -S . -B build           -DNETWORK_BACKEND=epoll
cmake -S . -B build-coroutine -DNETWORK_BACKEND=coroutine
```

为什么不运行时切换：三套网络循环的写法差异太大（回调状态机 vs 顺序协程），运行时切换得抽一层虚函数表，课程阶段纯属给自己加复杂度。编译期切换零开销，而且两个目录可以同时存在、互不干扰。`io_uring` 作为笔记里的第三种选型，这里只留了扩展位，按"先实现笔记要求的部分"的原则暂不落地。

三种模型的定位对比：

| 模型 | 代表实现 | 编程模型 | 切换成本 | 适用场景 |
|---|---|---|---|---|
| Reactor | epoll / kqueue / IOCP | 回调 + 非阻塞状态机 | 用户态，最便宜 | 连接多、每连接逻辑简单 |
| 协程 | custom-Coroutine（NtyCo 风格） | 同步顺序写法，阻塞即让出 | 用户态栈切换 | 逻辑复杂、想按同步写 |
| 异步 IO | io_uring | 提交队列 + 完成队列 | 内核态 | 高吞吐、批量提交 |

顺便纠正一个笔记里的说法：笔记把"协程模式"的代表产物写成 Netty，这是不准确的——**Netty 是 Java 的 NIO Reactor 框架**，并不是协程库；课程里实际用的是 NtyCo 风格的协程库，我们这里用的是服务器上的 `custom-Coroutine`。另外笔记里多处把"协程"写成"携程"（那是订票网站），是明显的同音错别字。

### 4.4 两种实现共用同一套测试

因为协议层和引擎层完全独立于网络层，同一份 `test_case` 直接跑两个版本：

```
== KV-Store test_case (127.0.0.1:9096) ==
[PASS] set name king                    -> SUCCESS
[PASS] get name                         -> king
[PASS] mod name diary                   -> SUCCESS
[PASS] get name (after mod)             -> diary
...
== result: 30 passed, 0 failed ==
```

协程版（监听 9097）同样是 `30 passed, 0 failed`。这就是解耦带来的直接好处：**换网络层，测试用例一条不用改。**

---

## 五、编译、运行、手测

```bash
# epoll 版
cmake -S . -B build -DNETWORK_BACKEND=epoll && cmake --build build -j
./build/kvstore 9096

# 另开一个终端：用 nc 或 telnet 手测
printf 'set teacher.key king\n' | nc -q1 127.0.0.1 9096
# SUCCESS
printf 'get teacher.key\n' | nc -q1 127.0.0.1 9096
# king
printf 'modified teacher.key diary\n' | nc -q1 127.0.0.1 9096
# SUCCESS
printf 'get teacher.key\n' | nc -q1 127.0.0.1 9096
# diary
printf 'delete teacher.key\n' | nc -q1 127.0.0.1 9096
# SUCCESS
printf 'get teacher.key\n' | nc -q1 127.0.0.1 9096
# NO EXIST
```

存储表是进程内全局的，所以不同连接之间共享数据——用 `nc` 一条一条发也能测出完整序列。

---

## 六、边界与下一步

这一版是"课程版本"，明确知道它不擅长什么：

- **单线程**：一个 Reactor 线程处理所有连接，存储表没有锁；多线程要么给表加锁，要么分片，是后面的话题；
- **数组引擎 O(n)**：1024 个槽位线性扫描，删除只留墓碑不回收槽位；下一篇展开它的 CRUD 细节和局限；
- **没有持久化**：进程一挂数据全没；所谓"事务序列化"（AOF / WAL）属于后续持久化阶段的内容，这一讲的笔记标题虽然写着"事务序列化"，正文实际没有展开；
- **没有内存池**：`kvstore_malloc/free` 目前就是 `malloc/free` 的封装，为将来换内存池留了口子；
- **TCP 粘包 / 半包没处理**：当前假设"一次 `read` 正好是一条请求"。如果客户端把两条命令一起发过来，`read` 会一次读到两行，`split_token` 切出的 token 数对不上，返回 `ERROR`。生产环境要么按 `\n` 在连接缓冲区里拆帧，要么加长度前缀；
- **缓冲区上限 1024**：请求和响应都不能超过 `BUFFER_LENGTH`；
- **io_uring 未实现**：只留了宏位。

---

## 七、小结

这篇搭起来的骨架就三句话：

1. **网络层只管字节**：Reactor 用 `read_cb / write_cb / accept_cb` 三个回调，协程用同步写法加 hook，两者都只做"收进来、发出去"；
2. **协议层只管语义**：`split_token` 切词、命令表分派、`argc` 校验、`kvs_reply` 统一收口，响应格式只有一处定义；
3. **引擎层只管存取**：数组、`set/get/del/mod`、返回值三态约定。

三层之间唯一的契约是 `connection_item` 加 `kvstore_request`，所以换网络框架、换存储引擎都不会波及对方。下一篇把存储引擎的四个操作、返回值约定、CMake 工程化和测试用例逐个拆开。
